"""
Servicio genérico por planilla para:
  1. Validación estricta y previsualización de archivos Excel (.xlsx, máx 20 MB).
  2. Persistencia de tokens de previsualización en PostgreSQL (TTL 15 min) con las
     filas ya parseadas.
  3. Aplicación en segundo plano, en UNA transacción con pg_advisory_xact_lock:
     DELETE de los registros de la planilla + INSERT ... SELECT masivo desde el JSONB
     de filas ya parseadas (sin releer el Excel ni mover las filas por la red).
     Sin respaldo ni copia del Excel subido (el administrador guarda su archivo);
     solo queda un registro liviano en inventario_cargas_excel.

Reglas clave:
  - Cero locks en memoria (usa pg_advisory_xact_lock).
  - Cero invención de datos: si una columna falta o celda está vacía se deja vacío.
  - Huecos en consecutivo de seriales GSB son NORMALES (nunca son alerta).
  - Excepciones de serial GSB: cable UTP, gabinetes y contactos magnéticos.
"""

from __future__ import annotations

import io
import logging
import os
import re
import shutil
import stat
import time
import unicodedata
import uuid
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import openpyxl
from fastapi import HTTPException, status
from sqlalchemy import select, text

from app.services.hora_bogota import ahora_utc
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.models.inventario import InventarioPlanilla
from app.models.inventario_registros import (
    InventarioCargaExcel,
    InventarioHistorialMovimiento,
    InventarioPrevisualizacionExcel,
    InventarioRegistro,
)
from app.services.inventario_excel import (
    DIRECTORIOS_DATOS,
    PLANILLA_COMWARE_ID,
    resolver_ruta_excel,
)
from app.services.inventario_excel_sync import (
    HOJAS_SINGLE_COMWARE,
    invalidar_meta_excel_vivo,
)
from app.services.inventario_locks import advisory_lock_planilla, invalidar_caches_planilla

MAX_EXCEL_BYTES = 20 * 1024 * 1024  # 20 MB
PREVIEW_TTL_MINUTOS = 15

logger = logging.getLogger("inventario.carga_excel")
if not logger.handlers:
    # La app no configura logging: sin esto los INFO no llegan a los logs de Render.
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(_h)
    logger.setLevel(logging.INFO)
    logger.propagate = False

BASE_DATA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data"))
DIR_CARGAS_EXCEL = os.path.join(BASE_DATA_DIR, "cargas_excel")

# Configuración Excel de Comware. Se guarda en inventario_planillas.config_excel
# (sembrada al arrancar si está vacía): para aceptar un color o cambiar columnas
# basta con editar ese JSON en la BD, sin tocar código.
#   colores: rellenos aceptados por categoría. 'theme:N' = color de tema N del
#   libro; el resto son RGB hex de 6 dígitos. Un relleno que no esté aquí se
#   reporta como "color no reconocido", se carga como bodega y suma en E12.
_COMWARE_COLORES_ANTERIOR: Dict[str, List[str]] = {
    "salida": ["theme:7", "theme:9", "ADEBB8", "D9EAD3", "C6EFCE", "E2EFDA", "A9D08E",
               "92D050", "B6D7A8", "93C47D", "6AA84F"],
    "prestamo": ["9999FF"],
    "bodega": ["FFFFFF"],
    "cyan": ["E0F7FA"],
}

CONFIG_EXCEL_COMWARE: Dict[str, Any] = {
    # Formato principal: tabla "Inventario" en la hoja INVENTARIO. El estado se
    # lee de la columna ESTADO (no del color) y la fila de referencia para
    # errores y saltos es FILA EXCEL ORIGINAL.
    "formato_principal": {
        "nombre": "Tabla INVENTARIO con columna ESTADO",
        "hojas": ["INVENTARIO"],
        "columnas": [
            "FILA EXCEL ORIGINAL", "FECHA", "DOCUMENTO", "CODIGO DE BARRAS", "DESCRIPCIÓN", "CANTIDAD",
            "ID. EQUIPO", "SERIALES GSB", "CONCATENADO", "OFICINA", "TECNICO", "FECHA DE SALIDA",
            "OBSERVACION", "NUMERO DE ORDEN DESPACHO", "OFICINA INSTALADA", "FECHA DE INSTALACION",
            "ESTADO", "COLOR ORIGINAL",
        ],
        "estados": {
            "Bodega": "stock",
            "Salida": "salida",
            "Salida - pendiente": "pendiente",
            "Salida - instalada": "instalado",
            "Préstamo": "prestamo",
        },
        # COLOR ORIGINAL -> etiqueta de color guardada. "sin_color" = marca E12.
        "colores_original": {
            "Blanco": None, "Verde": "#ADEBB8", "Cyan": "#E0F7FA", "Lila": "#9999FF", "Sin color": "sin_color",
        },
    },
    # Formato anterior (alternativo): hoja BASE DE DATOS..., estado por color de fila.
    #   colores: 'theme:N' = color de tema N; el resto RGB hex de 6 dígitos.
    "formato_alternativo": {
        "nombre": "Hoja BASE DE DATOS PARA INVENTARIO F con colores",
        "hojas": ["BASE DE DATOS PARA INVENTARIO F", "BASE DE DATOS PARA INVENTARIO FINAL"],
        "columnas": [
            "FECHA", "DOCUMENTO", "CODIGO DE BARRAS", "DESCRIPCIÓN", "CANTIDAD", "ID. EQUIPO",
            "SERIALES GSB", "CONCATENADO", "OFICINA", "TECNICO", "FECHA DE SALIDA",
        ],
        "colores": _COMWARE_COLORES_ANTERIOR,
    },
}

# Excepciones permitidas sin serial GSB
EXCEPCIONES_SIN_SERIAL = (
    "CABLE UTP",
    "CARRETA DE CABLE",
    "GABINETE",
    "CONTACTO MAGNETICO",
    "CONTACTO MAGNÉTICO",
)

def _sin_tildes(txt: str) -> str:
    nfkd = unicodedata.normalize("NFKD", txt or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def _norm_header(h: Any) -> str:
    if h is None:
        return ""
    s = str(h).replace("\n", " ").replace("\r", " ")
    return re.sub(r"\s+", " ", s).strip().upper()


def _norm_sheet(h: Any) -> str:
    if h is None:
        return ""
    return re.sub(r"\s+", " ", str(h)).strip().upper()


def _limpiar_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    s = str(val).strip()
    if s.upper() in ("N/A", "NA", "-", ""):
        return ""
    return s


def _limpiar_upper(val: Any) -> str:
    return _limpiar_str(val).upper()


_ESTADO_VISIBLE = {"stock": "Bodega", "pendiente": "Salida", "instalado": "Salida", "prestamo": "Préstamo"}


def _estado_visible(estado: Optional[str]) -> str:
    """Texto que ve el usuario. Regla fija: toda salida es solo "Salida"."""
    return _ESTADO_VISIBLE.get(estado or "stock", "Bodega")


def _es_excepcion_serial(descripcion: str) -> bool:
    u = _sin_tildes(descripcion).upper()
    return any(ex in u for ex in ("CABLE UTP", "CARRETA DE CABLE", "GABINETE", "CONTACTO MAGNETICO"))


def _parsear_fecha(val: Any) -> Tuple[Optional[date], Optional[str], bool]:
    """Retorna (date_obj | None, str_raw_si_invalida, es_invalida)."""
    if val is None:
        return None, None, False
    if isinstance(val, datetime):
        d = val.date()
        if 2018 <= d.year <= 2030:
            return d, None, False
        return None, d.isoformat(), True
    if isinstance(val, date):
        if 2018 <= val.year <= 2030:
            return val, None, False
        return None, val.isoformat(), True

    s = str(val).strip()
    if not s or s.upper() in ("N/A", "NA", "-", "NONE", "NULL"):
        return None, None, False

    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S"):
        try:
            d = datetime.strptime(s, fmt).date()
            if 2018 <= d.year <= 2030:
                return d, None, False
            return None, s, True
        except ValueError:
            continue

    return None, s, True


def _celda_a_texto(val: Any) -> Tuple[str, bool]:
    """Texto tal cual de una celda de ID/serial. Retorna (texto, era_numerica).

    Si Excel guardó la celda como número no se reconstruyen dígitos: un entero se
    escribe con sus dígitos exactos y un decimal con las 15 cifras significativas
    que Excel conserva (p. ej. '1.23456789012346E+19'), nunca rellenando con ceros.
    """
    if val is None:
        return "", False
    if isinstance(val, bool):
        return str(val), True
    if isinstance(val, int):
        return str(val), True
    if isinstance(val, float):
        if val.is_integer() and abs(val) < 1e15:
            return str(int(val)), True
        return f"{val:.15G}", True
    if isinstance(val, (datetime, date)):
        return val.isoformat()[:10], False
    s = str(val).strip()
    if s.upper() in ("N/A", "NA", "-"):
        return "", False
    return s, False


def _token_relleno(cell: Any) -> Optional[str]:
    """'theme:N' o el RGB hex de 6 dígitos del relleno sólido de una celda (None si no tiene)."""
    fill = getattr(cell, "fill", None)
    if not fill or fill.fill_type != "solid":
        return None
    sc = fill.start_color
    if sc.type == "theme":
        return f"theme:{sc.theme}"
    if sc.type == "rgb":
        hex6 = (sc.rgb or "").upper()[-6:]
        return hex6 or None
    if sc.type == "indexed":
        return f"indexed:{sc.indexed}"
    return None


def _clasificar_color(row_cells: Tuple[Any, ...], colores: Dict[str, List[str]]) -> Tuple[str, Optional[str], Optional[str]]:
    """Clasifica la fila por los rellenos de A..K según la configuración de la planilla.

    Retorna (categoria, etiqueta_color, color_no_reconocido):
      categoria: 'prestamo' | 'salida' | 'cyan' | 'bodega' | 'no_reconocido'
    """
    acept = {cat: {str(c).upper() for c in lst} for cat, lst in colores.items()}
    tokens = [t for t in (_token_relleno(c) for c in row_cells[:11]) if t]
    tok_up = [t.upper() for t in tokens]
    for cat in ("prestamo", "salida"):
        hit = next((t for t in tok_up if t in acept.get(cat, set())), None)
        if hit:
            return cat, (f"#{hit}" if not hit.startswith(("THEME", "INDEXED")) else None), None
    desconocidos = [t for t in tok_up if not any(t in v for v in acept.values())]
    if desconocidos:
        return "no_reconocido", None, desconocidos[0]
    if any(t in acept.get("cyan", set()) for t in tok_up):
        hit = next(t for t in tok_up if t in acept.get("cyan", set()))
        return "cyan", f"#{hit}", None
    if tok_up:
        return "bodega", None, None
    return "no_reconocido", None, "sin relleno"


# ═════════════════════════════════════════════════════════════════════════════
# CONFIGURACIÓN DECLARATIVA POR PLANILLA
# ═════════════════════════════════════════════════════════════════════════════

def obtener_config_planilla(planilla: InventarioPlanilla) -> Dict[str, Any]:
    """Retorna la configuración de lectura/escritura Excel específica de cada planilla."""
    nombre_u = _sin_tildes(planilla.nombre).upper()

    if planilla.id == PLANILLA_COMWARE_ID or "COMWARE" in nombre_u:
        cfg_bd = getattr(planilla, "config_excel", None) or {}
        principal = cfg_bd.get("formato_principal") or CONFIG_EXCEL_COMWARE["formato_principal"]
        # Config antigua (plana) = formato alternativo
        alt = cfg_bd.get("formato_alternativo") or (cfg_bd if cfg_bd.get("hojas") else None) \
            or CONFIG_EXCEL_COMWARE["formato_alternativo"]
        return {
            "clave": "comware",
            "tipo": "app_single_sheet",
            "formato_principal": principal,
            "hojas_validas": [_norm_sheet(h) for h in alt["hojas"]],
            "columnas_orden": list(alt["columnas"]),
            "colores": {**_COMWARE_COLORES_ANTERIOR, **(alt.get("colores") or {})},
            "descripcion_hoja_requerida": "BASE DE DATOS PARA INVENTARIO FINAL (o BASE DE DATOS PARA INVENTARIO F)",
            "fila_encabezado": 1,
            "columnas_obligatorias": [
                ("FECHA", ("FECHA",)),
                ("DESCRIPCIÓN", ("DESCRIPCIÓN", "DESCRIPCION")),
                ("CANTIDAD", ("CANTIDAD",)),
                ("SERIALES GSB", ("SERIALES GSB", "SERIAL")),
            ],
        }

    if planilla.id == 1 or "MANTENIMIENTO" in nombre_u:
        return {
            "clave": "mantenimiento",
            "tipo": "excel_multi_sheet",
            "hojas_obligatorias": ["INVENTARIO GENERAL", "SALIDAS"],
            "columnas_obligatorias_ig": [
                ("DESCRIPCIÓN", ("DESCRIPCIÓN", "DESCRIPCION")),
                ("SERIALES GSB", ("SERIALES GSB", "SERIAL")),
            ],
        }

    if planilla.id == 3 or "AMERICAN" in nombre_u:
        return {
            "clave": "american_global",
            "tipo": "excel_multi_sheet",
            "hojas_obligatorias": ["INVENTARIO GENERAL", "SALIDAS"],
            "columnas_obligatorias_ig": [
                ("DESCRIPCIÓN", ("DESCRIPCIÓN", "DESCRIPCION")),
                ("SERIALES GSB", ("SERIALES GSB", "SERIAL")),
            ],
        }

    if planilla.id == 4 or "ZEUS" in nombre_u:
        return {
            "clave": "zeus",
            "tipo": "excel_zeus",
            "hojas_obligatorias": [],
            "columnas_obligatorias": [
                ("DESCRIPCIÓN DEL ARTÍCULO", ("DESCRIPCIÓN DEL ARTÍCULO", "DESCRIPCION DEL ARTICULO", "DESCRIPCIÓN", "DESCRIPCION")),
                ("CANTIDAD", ("CANTIDAD",)),
            ],
        }

    if planilla.id == 5 or "GENERAL" in nombre_u or "GLOBAL SECURITY" in nombre_u:
        return {
            "clave": "general",
            "tipo": "excel_multi_sheet",
            "hojas_obligatorias": ["INVENTARIO GENERAL", "SALIDAS"],
            "columnas_obligatorias_ig": [
                ("DESCRIPCIÓN", ("DESCRIPCIÓN", "DESCRIPCION")),
            ],
        }

    # Fallback genérico para futuras planillas
    return {
        "clave": f"planilla_{planilla.id}",
        "tipo": "app_single_sheet" if planilla.fuente == "app" else "excel_multi_sheet",
        "hojas_validas": list(HOJAS_SINGLE_COMWARE) if planilla.fuente == "app" else ["INVENTARIO GENERAL"],
        "hojas_obligatorias": [] if planilla.fuente == "app" else ["INVENTARIO GENERAL"],
        "columnas_obligatorias": [
            ("DESCRIPCIÓN", ("DESCRIPCIÓN", "DESCRIPCION")),
            ("CANTIDAD", ("CANTIDAD",)),
        ],
        "columnas_obligatorias_ig": [
            ("DESCRIPCIÓN", ("DESCRIPCIÓN", "DESCRIPCION")),
        ],
    }


def _encontrar_indice_columna(headers_norm: List[str], alias_list: Tuple[str, ...]) -> Optional[int]:
    for alias in alias_list:
        a_norm = _norm_header(alias)
        for idx, h in enumerate(headers_norm):
            if h == a_norm:
                return idx
    for alias in alias_list:
        a_norm = _norm_header(alias)
        for idx, h in enumerate(headers_norm):
            if a_norm in h:
                return idx
    return None


# ═════════════════════════════════════════════════════════════════════════════
# PARSEO Y VALIDACIÓN DE EXCEL
# ═════════════════════════════════════════════════════════════════════════════

def _parsear_comware_single_sheet(wb: openpyxl.Workbook, cfg: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]], Dict[str, Any]]:
    hoja_match = next(
        (s for s in wb.sheetnames if _norm_sheet(s) in set(cfg["hojas_validas"])),
        None,
    )
    if not hoja_match:
        hojas_disp = ", ".join(wb.sheetnames[:10]) or "(ninguna)"
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"El archivo no tiene la hoja '{cfg['descripcion_hoja_requerida']}'. "
                f"Hojas encontradas: {hojas_disp}. Si se renombró, devuélvele su nombre original. "
                f"No se modificó el inventario."
            ),
        )

    ws = wb[hoja_match]
    header_raw: Optional[List[Any]] = None
    data_rows_raw: List[Tuple[int, Tuple[Any, ...]]] = []

    empty_streak = 0
    seen_any = False
    for row_idx, row_cells in enumerate(ws.iter_rows(max_col=16, values_only=False), start=1):
        vals = [c.value for c in row_cells]
        if not any(v is not None and str(v).strip() != "" for v in vals[:15]):
            if seen_any:
                empty_streak += 1
                if empty_streak > 200:
                    break
            continue
        empty_streak = 0
        seen_any = True
        if header_raw is None:
            header_raw = vals
        else:
            data_rows_raw.append((row_idx, row_cells))

    if not header_raw:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"La hoja '{hoja_match}' está vacía: falta la fila de encabezados.",
        )

    h_norm = [_norm_header(v) for v in header_raw]

    # Estructura exacta: mismas columnas, mismo orden (A, B, C...). Si algo cambió
    # se rechaza la carga sin escribir nada, explicando qué está distinto.
    esperadas = cfg.get("columnas_orden") or []
    if esperadas:
        def _cmp(x: str) -> str:
            return re.sub(r"[^A-Z0-9]", "", _sin_tildes(_norm_header(x)).upper())

        distintas = []
        for pos, esperado in enumerate(esperadas):
            llego = h_norm[pos] if pos < len(h_norm) else ""
            if _cmp(llego) != _cmp(esperado):
                letra = openpyxl.utils.get_column_letter(pos + 1)
                distintas.append(f"columna {letra}: se esperaba '{esperado}' y llegó '{llego or 'vacía'}'")
        if distintas:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"La estructura de la hoja '{hoja_match}' no coincide con la de la planilla "
                    f"({len(distintas)} diferencia(s)): " + "; ".join(distintas[:8])
                    + ("; ..." if len(distintas) > 8 else "")
                    + ". No se modificó el inventario."
                ),
            )

    faltantes: List[str] = []
    idx_map: Dict[str, Optional[int]] = {}
    for nombre_col, aliases in cfg["columnas_obligatorias"]:
        i = _encontrar_indice_columna(h_norm, aliases)
        if i is None:
            faltantes.append(nombre_col)
        else:
            idx_map[nombre_col] = i

    if faltantes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Faltan columnas obligatorias en la hoja '{hoja_match}': {', '.join(faltantes)}. "
                f"Columnas detectadas: {', '.join([h for h in h_norm if h])}."
            ),
        )

    # Columnas opcionales A-K por nombre
    idx_fecha = idx_map["FECHA"]
    idx_desc = idx_map["DESCRIPCIÓN"]
    idx_cant = idx_map["CANTIDAD"]
    idx_serial = idx_map["SERIALES GSB"]
    idx_doc = _encontrar_indice_columna(h_norm, ("DOCUMENTO", "NUMERO DE ORDEN", "FACTURA"))
    idx_cod = _encontrar_indice_columna(h_norm, ("CODIGO DE BARRAS", "CODIGO BARRAS"))
    idx_id_eq = _encontrar_indice_columna(h_norm, ("ID. EQUIPO", "ID EQUIPO"))
    idx_conc = _encontrar_indice_columna(h_norm, ("CONCATENADO",))
    idx_ofic = _encontrar_indice_columna(h_norm, ("OFICINA",))
    idx_tec = _encontrar_indice_columna(h_norm, ("TECNICO",))
    idx_f_sal = _encontrar_indice_columna(h_norm, ("FECHA DE SALIDA", "FECHA DE DESPACHO"))

    # Columnas L-O (por nombre si están, o fallback posicional aprobado cols 12-15 -> idx 11-14)
    idx_obs = _encontrar_indice_columna(h_norm, ("OBSERVACION",))
    if idx_obs is None and len(h_norm) > 11:
        idx_obs = 11
    idx_ord_desp = _encontrar_indice_columna(h_norm, ("NUMERO DE ORDEN", "ORDEN DESPACHO"))
    # Evitar colisionar si NUMERO DE ORDEN ya está antes de col 11
    if idx_ord_desp is not None and idx_ord_desp < 11:
        idx_ord_desp = None
    if idx_ord_desp is None and len(h_norm) > 12:
        idx_ord_desp = 12
    idx_ofic_inst = _encontrar_indice_columna(h_norm, ("OFICINA INSTALADA", "OFICINA INSTALDA"))
    if idx_ofic_inst is None and len(h_norm) > 13:
        idx_ofic_inst = 13
    idx_f_inst = _encontrar_indice_columna(h_norm, ("FECHA DE INSTALACION",))
    if idx_f_inst is None and len(h_norm) > 14:
        idx_f_inst = 14

    columnas_faltantes_opcionales: List[str] = []
    if idx_doc is None:
        columnas_faltantes_opcionales.append("DOCUMENTO")
    if idx_cod is None:
        columnas_faltantes_opcionales.append("CODIGO DE BARRAS")
    if idx_id_eq is None:
        columnas_faltantes_opcionales.append("ID. EQUIPO")
    if idx_ofic is None:
        columnas_faltantes_opcionales.append("OFICINA")
    if idx_tec is None:
        columnas_faltantes_opcionales.append("TECNICO")
    if idx_f_sal is None:
        columnas_faltantes_opcionales.append("FECHA DE SALIDA")

    def cell_val(cells: Tuple[Any, ...], idx: Optional[int]) -> Any:
        if idx is None or idx >= len(cells):
            return None
        return cells[idx].value

    filas: List[Dict[str, Any]] = []
    adv_sin_serial: List[Dict[str, Any]] = []
    adv_fechas_inv: List[Dict[str, Any]] = []
    adv_sin_desc: List[Dict[str, Any]] = []
    adv_salidas_sin_despacho: List[Dict[str, Any]] = []
    adv_colores: List[Dict[str, Any]] = []
    serial_counter: Counter = Counter()
    serial_filas: Dict[str, List[int]] = defaultdict(list)

    for row_num, cells in data_rows_raw:
        desc_raw = _limpiar_str(cell_val(cells, idx_desc))
        if "@" in desc_raw and not _limpiar_str(cell_val(cells, idx_serial)):
            # Fila residual de correo electrónico al final de tabla
            continue

        fecha_dt, fecha_bad, fecha_inv = _parsear_fecha(cell_val(cells, idx_fecha))
        f_sal_dt, f_sal_bad, f_sal_inv = _parsear_fecha(cell_val(cells, idx_f_sal))
        f_inst_dt, f_inst_bad, f_inst_inv = _parsear_fecha(cell_val(cells, idx_f_inst))

        if fecha_inv:
            adv_fechas_inv.append({"fila": row_num, "campo": "FECHA", "valor": fecha_bad, "descripcion": desc_raw})
        if f_sal_inv:
            adv_fechas_inv.append({"fila": row_num, "campo": "FECHA DE SALIDA", "valor": f_sal_bad, "descripcion": desc_raw})
        if f_inst_inv:
            adv_fechas_inv.append({"fila": row_num, "campo": "FECHA DE INSTALACION", "valor": f_inst_bad, "descripcion": desc_raw})

        if not desc_raw:
            adv_sin_desc.append({"fila": row_num, "detalle": "Fila con datos pero sin DESCRIPCIÓN"})
            continue

        cant_val = cell_val(cells, idx_cant)
        try:
            cant = int(float(cant_val)) if cant_val is not None and str(cant_val).strip() != "" else 1
            if cant <= 0:
                cant = 1
        except (ValueError, TypeError):
            cant = 1

        # ID. EQUIPO y SERIALES GSB se leen como TEXTO, tal cual vienen
        marcas: List[str] = []
        serial_raw, _ = _celda_a_texto(cell_val(cells, idx_serial))
        serial_raw = serial_raw.upper()
        id_eq_raw, id_eq_numerico = _celda_a_texto(cell_val(cells, idx_id_eq))
        if id_eq_numerico:
            marcas.append("id_numerico")
        doc_raw = _limpiar_str(cell_val(cells, idx_doc))
        cod_raw = _limpiar_str(cell_val(cells, idx_cod))
        ofic_raw = _limpiar_upper(cell_val(cells, idx_ofic))
        tec_raw = _limpiar_upper(cell_val(cells, idx_tec))
        obs_raw = _limpiar_str(cell_val(cells, idx_obs))
        ord_desp_raw = _limpiar_str(cell_val(cells, idx_ord_desp))
        ofic_inst_raw = _limpiar_upper(cell_val(cells, idx_ofic_inst))

        if serial_raw:
            serial_counter[serial_raw] += 1
            serial_filas[serial_raw].append(row_num)
        elif not _es_excepcion_serial(desc_raw):
            adv_sin_serial.append({"fila": row_num, "descripcion": desc_raw, "oficina": ofic_raw})

        color_cat, color_hex, color_desconocido = _clasificar_color(cells, cfg.get("colores") or _COMWARE_COLORES_ANTERIOR)
        if color_cat == "no_reconocido":
            # No se manda a bodega en silencio: se carga como bodega, con marca y advertencia
            marcas.append("sin_color")
            adv_colores.append({
                "fila": row_num, "descripcion": desc_raw, "campo": "COLOR", "valor": color_desconocido,
            })

        # REGLA FIJA DE COMWARE: toda fila VERDE = SALIÓ DE BODEGA, aunque le falten
        # técnico, oficina, fecha de salida o instalación, o la oficina diga
        # "DEVOLUCIÓN". Nunca se cuenta como bodega (los datos faltantes los
        # reporta E05 y la devolución E13). Pendiente/instalada es solo detalle:
        # instalada = tiene OFICINA INSTALADA o FECHA DE INSTALACION registrada.
        # Lila #9999FF (o, en filas no verdes, OFICINA que empiece por PRESTAMO) -> préstamo.
        es_prestamo = color_cat == "prestamo" or (
            color_cat != "salida" and _sin_tildes(ofic_raw).startswith("PRESTAMO")
        )
        if color_cat == "salida":
            tiene_inst = bool(ofic_inst_raw or f_inst_dt)
            estado = "instalado" if tiene_inst else "pendiente"
            etiqueta_color = color_hex or "#ADEBB8"
            if not _es_excepcion_serial(desc_raw) and not ofic_raw and not tec_raw and not f_sal_dt:
                adv_salidas_sin_despacho.append({
                    "fila": row_num,
                    "descripcion": desc_raw,
                    "serial": serial_raw or "N/A",
                })
        elif es_prestamo:
            estado = "prestamo"
            etiqueta_color = "#9999FF"
        else:
            estado = "stock"
            etiqueta_color = color_hex if color_cat == "cyan" else None

        concat_val = f"GSBCOM-{serial_raw or 'N/A'}-SN{id_eq_raw or 'N/A'}"

        filas.append({
            "fila_excel": row_num,
            "hoja": hoja_match,
            "estado": estado,
            "etiqueta_color": etiqueta_color,
            "fecha": fecha_dt.isoformat() if fecha_dt else None,
            "numero_orden": doc_raw or None,
            "codigo_barras": cod_raw or None,
            "descripcion": desc_raw[:255],
            "cantidad": cant,
            "id_equipo": id_eq_raw or None,
            "serial": serial_raw or None,
            "concatenado": concat_val[:200],
            "oficina": ofic_raw or None,
            "tecnico": tec_raw or None,
            "fecha_despacho": f_sal_dt.isoformat() if f_sal_dt else None,
            "observacion": obs_raw[:255] if obs_raw else None,
            "numero_orden_despacho": ord_desp_raw[:100] if ord_desp_raw else None,
            "oficina_instalada": ofic_inst_raw[:120] if ofic_inst_raw else None,
            "fecha_instalacion": f_inst_dt.isoformat() if f_inst_dt else None,
            "marcas": marcas or None,
            "color_no_reconocido": color_desconocido if color_cat == "no_reconocido" else None,
        })

    adv_duplicados = [
        {"serial": s, "cantidad": cnt, "filas": serial_filas[s]}
        for s, cnt in serial_counter.items()
        if cnt > 1
    ]
    adv_duplicados.sort(key=lambda x: (-x["cantidad"], x["serial"]))

    bodega = sum(1 for f in filas if f["estado"] == "stock")
    instaladas = sum(1 for f in filas if f["estado"] == "instalado")
    pendientes = sum(1 for f in filas if f["estado"] == "pendiente")
    prestamos = sum(1 for f in filas if f["estado"] == "prestamo")
    bodega_cyan = sum(1 for f in filas if f["estado"] == "stock" and f.get("etiqueta_color") == "#E0F7FA")

    resumen = {
        "hoja_leida": hoja_match,
        "total_equipos": len(filas),
        "bodega": bodega,
        "bodega_cyan": bodega_cyan,
        "salidas": instaladas + pendientes,
        "instaladas": instaladas,
        "pendientes": pendientes,
        "prestamos": prestamos,
        "columnas_faltantes_opcionales": columnas_faltantes_opcionales,
    }
    advertencias = {
        "sin_serial_gsb": adv_sin_serial,
        "seriales_duplicados": adv_duplicados,
        "fechas_invalidas": adv_fechas_inv,
        "sin_descripcion": adv_sin_desc,
        "salidas_sin_despacho": adv_salidas_sin_despacho,
        "colores_no_reconocidos": adv_colores,
    }
    return filas, advertencias, resumen


def _parsear_comware_tabla_estado(ws: Any, fmt: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]], Dict[str, Any]]:
    """Formato principal de Comware: estado desde la columna ESTADO; fila = FILA EXCEL ORIGINAL.

    REGLA FIJA DE COMWARE: ESTADO "Salida - pendiente" o "Salida - instalada" (fila
    verde) = SALIÓ DE BODEGA, aunque le falten técnico, oficina, fecha de salida o
    instalación, o la oficina diga "DEVOLUCIÓN". Nunca se cuenta como bodega; los
    datos faltantes los reporta E05 y la devolución E13. Pendiente/instalada es
    solo el detalle de si tiene instalación registrada.

    Las columnas deben venir con el nombre y en el orden de la configuración. Un
    ESTADO fuera de los permitidos rechaza la carga completa (un reemplazo que
    omitiera la fila borraría ese equipo del inventario).
    """
    hoja = ws.title
    esperadas = list(fmt["columnas"])

    def _cmp(x: Any) -> str:
        return re.sub(r"[^A-Z0-9]", "", _sin_tildes(_norm_header(x)).upper())

    filas_it = ws.iter_rows(values_only=True)
    header = next(filas_it, None) or ()
    h = [_norm_header(v) for v in header]
    distintas = []
    for pos, esperado in enumerate(esperadas):
        llego = h[pos] if pos < len(h) else ""
        if _cmp(llego) != _cmp(esperado):
            distintas.append(
                f"columna {openpyxl.utils.get_column_letter(pos + 1)}: se esperaba '{esperado}' y llegó '{llego or 'vacía'}'"
            )
    if distintas:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"La estructura de la hoja '{hoja}' no coincide con la de la planilla ({len(distintas)} diferencia(s)): "
                + "; ".join(distintas[:8]) + ("; ..." if len(distintas) > 8 else "")
                + ". No se modificó el inventario."
            ),
        )
    ix = {_cmp(c): i for i, c in enumerate(esperadas)}

    def v(row: Tuple[Any, ...], col: str) -> Any:
        i = ix[_cmp(col)]
        return row[i] if i < len(row) else None

    estados = {_cmp(k): val for k, val in fmt["estados"].items()}
    # ESTADO "Salida" (el que escribe la app al exportar) = salió de bodega. Se acepta
    # siempre, además de los textos del Excel original ("Salida - ...").
    estados.setdefault(_cmp("Salida"), "salida")
    colores = {_cmp(k): val for k, val in fmt.get("colores_original", {}).items()}

    filas: List[Dict[str, Any]] = []
    adv_sin_serial: List[Dict[str, Any]] = []
    adv_fechas_inv: List[Dict[str, Any]] = []
    adv_sin_desc: List[Dict[str, Any]] = []
    adv_salidas_sin_despacho: List[Dict[str, Any]] = []
    adv_colores: List[Dict[str, Any]] = []
    estados_malos: List[str] = []
    serial_counter: Counter = Counter()
    serial_filas: Dict[str, List[int]] = defaultdict(list)

    for n_hoja, row in enumerate(filas_it, start=2):
        if not any(x is not None and str(x).strip() != "" for x in row[: len(esperadas)]):
            continue
        fila_orig = v(row, "FILA EXCEL ORIGINAL")
        try:
            fila_ref = int(fila_orig)
        except (TypeError, ValueError):
            fila_ref = n_hoja
        desc_raw = _limpiar_str(v(row, "DESCRIPCIÓN"))
        estado_txt = _limpiar_str(v(row, "ESTADO"))
        estado = estados.get(_cmp(estado_txt))
        if estado is None:
            estados_malos.append(f"fila {n_hoja} (original {fila_orig}): '{estado_txt or 'vacío'}'")
            continue

        fecha_dt, fecha_bad, fecha_inv = _parsear_fecha(v(row, "FECHA"))
        f_sal_dt, f_sal_bad, f_sal_inv = _parsear_fecha(v(row, "FECHA DE SALIDA"))
        f_inst_dt, f_inst_bad, f_inst_inv = _parsear_fecha(v(row, "FECHA DE INSTALACION"))
        for inv, bad, campo in ((fecha_inv, fecha_bad, "FECHA"), (f_sal_inv, f_sal_bad, "FECHA DE SALIDA"),
                                (f_inst_inv, f_inst_bad, "FECHA DE INSTALACION")):
            if inv:
                adv_fechas_inv.append({"fila": fila_ref, "campo": campo, "valor": bad, "descripcion": desc_raw})
        if not desc_raw:
            adv_sin_desc.append({"fila": fila_ref, "detalle": "Fila con datos pero sin DESCRIPCIÓN"})
            continue

        cant_val = v(row, "CANTIDAD")
        try:
            cant = int(float(cant_val)) if cant_val is not None and str(cant_val).strip() != "" else 1
            cant = cant if cant > 0 else 1
        except (ValueError, TypeError):
            cant = 1

        marcas: List[str] = []
        serial_raw = _celda_a_texto(v(row, "SERIALES GSB"))[0].upper()
        id_eq_raw, id_num = _celda_a_texto(v(row, "ID. EQUIPO"))
        if id_num:
            marcas.append("id_numerico")
        ofic_raw = _limpiar_upper(v(row, "OFICINA"))
        tec_raw = _limpiar_upper(v(row, "TECNICO"))
        ofic_inst_raw = _limpiar_upper(v(row, "OFICINA INSTALADA"))
        if estado == "salida":
            # Valor interno según OFICINA INSTALADA / FECHA DE INSTALACION (no se muestra:
            # en todas las vistas es solo "Salida")
            estado = "instalado" if (ofic_inst_raw or f_inst_dt) else "pendiente"
        obs_raw = _limpiar_str(v(row, "OBSERVACION"))
        ord_desp_raw = _limpiar_str(v(row, "NUMERO DE ORDEN DESPACHO"))
        concat_raw = _limpiar_str(v(row, "CONCATENADO"))

        color_txt = _limpiar_str(v(row, "COLOR ORIGINAL"))
        color_no_rec = None
        etiqueta_color = None
        if _cmp(color_txt) in colores:
            val_color = colores[_cmp(color_txt)]
            if val_color == "sin_color":
                marcas.append("sin_color")
                color_no_rec = color_txt or "sin relleno"
            else:
                etiqueta_color = val_color
        else:
            marcas.append("sin_color")
            color_no_rec = color_txt or "vacío"
        if color_no_rec:
            adv_colores.append({"fila": fila_ref, "descripcion": desc_raw, "campo": "COLOR ORIGINAL", "valor": color_no_rec})
        # La etiqueta se guarda igual que en el formato anterior (cyan solo en bodega)
        if estado == "stock" and etiqueta_color != "#E0F7FA":
            etiqueta_color = None
        elif estado in ("pendiente", "instalado"):
            etiqueta_color = "#ADEBB8"
        elif estado == "prestamo":
            etiqueta_color = "#9999FF"

        if serial_raw:
            serial_counter[serial_raw] += 1
            serial_filas[serial_raw].append(fila_ref)
        elif not _es_excepcion_serial(desc_raw):
            adv_sin_serial.append({"fila": fila_ref, "descripcion": desc_raw, "oficina": ofic_raw})
        if estado in ("pendiente", "instalado") and not _es_excepcion_serial(desc_raw) and not ofic_raw and not tec_raw and not f_sal_dt:
            adv_salidas_sin_despacho.append({"fila": fila_ref, "descripcion": desc_raw, "serial": serial_raw or "N/A"})

        filas.append({
            "fila_excel": fila_ref,
            "hoja": hoja,
            "estado": estado,
            "etiqueta_color": etiqueta_color,
            "fecha": fecha_dt.isoformat() if fecha_dt else None,
            "numero_orden": _limpiar_str(v(row, "DOCUMENTO")) or None,
            "codigo_barras": _limpiar_str(v(row, "CODIGO DE BARRAS")) or None,
            "descripcion": desc_raw[:255],
            "cantidad": cant,
            "id_equipo": id_eq_raw or None,
            "serial": serial_raw or None,
            "concatenado": (concat_raw or f"GSBCOM-{serial_raw or 'N/A'}-SN{id_eq_raw or 'N/A'}")[:200],
            "oficina": ofic_raw or None,
            "tecnico": tec_raw or None,
            "fecha_despacho": f_sal_dt.isoformat() if f_sal_dt else None,
            "observacion": obs_raw[:255] if obs_raw else None,
            "numero_orden_despacho": ord_desp_raw[:100] if ord_desp_raw else None,
            "oficina_instalada": ofic_inst_raw[:120] if ofic_inst_raw else None,
            "fecha_instalacion": f_inst_dt.isoformat() if f_inst_dt else None,
            "marcas": marcas or None,
            "color_no_reconocido": color_no_rec,
        })

    if estados_malos:
        permitidos = ", ".join(fmt["estados"].keys())
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"{len(estados_malos)} fila(s) de la hoja '{hoja}' tienen un ESTADO no permitido "
                f"(permitidos: {permitidos}): " + "; ".join(estados_malos[:10])
                + ("; ..." if len(estados_malos) > 10 else "")
                + ". Corrige esas filas y vuelve a subir el archivo. No se modificó el inventario."
            ),
        )

    adv_duplicados = sorted(
        ({"serial": sr, "cantidad": c, "filas": serial_filas[sr]} for sr, c in serial_counter.items() if c > 1),
        key=lambda x: (-x["cantidad"], x["serial"]),
    )
    cuenta = Counter(f["estado"] for f in filas)
    resumen = {
        "hoja_leida": hoja,
        "formato": fmt.get("nombre", "principal"),
        "total_equipos": len(filas),
        "bodega": cuenta["stock"],
        "bodega_cyan": sum(1 for f in filas if f["estado"] == "stock" and f.get("etiqueta_color") == "#E0F7FA"),
        "salidas": cuenta["instalado"] + cuenta["pendiente"],
        "instaladas": cuenta["instalado"],
        "pendientes": cuenta["pendiente"],
        "prestamos": cuenta["prestamo"],
        "columnas_faltantes_opcionales": [],
    }
    advertencias = {
        "sin_serial_gsb": adv_sin_serial,
        "seriales_duplicados": adv_duplicados,
        "fechas_invalidas": adv_fechas_inv,
        "sin_descripcion": adv_sin_desc,
        "salidas_sin_despacho": adv_salidas_sin_despacho,
        "colores_no_reconocidos": adv_colores,
    }
    return filas, advertencias, resumen


def _mismo_id(a: Optional[str], b: Optional[str]) -> bool:
    """Mismo ID de equipo aunque uno venga en notación científica (4.22E+16) y otro en dígitos."""
    if (a or "") == (b or ""):
        return True
    try:
        fa, fb = float(a), float(b)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return fa == fb or abs(fa - fb) <= abs(fa) * 1e-14


def heredar_marcas_bd(db: Session, planilla_id: int, filas: List[Dict[str, Any]]) -> int:
    """El formato principal trae los ID como texto: la marca 'id_numerico' (el ID estuvo
    guardado como número en el Excel original) se conserva desde la BD, por fila de
    referencia, si el ID es el mismo. Retorna cuántas filas la heredaron."""
    previas = {
        int(r[0]): r[1]
        for r in db.execute(
            text(
                "SELECT (datos_extra->>'fila_excel')::int, id_equipo FROM inventario_registros "
                "WHERE planilla_id = :pid AND anulado_en IS NULL AND datos_extra->'marcas' ? 'id_numerico' "
                "AND datos_extra ? 'fila_excel'"
            ),
            {"pid": planilla_id},
        ).all()
    }
    n = 0
    for f in filas:
        marcas = f.get("marcas") or []
        if "id_numerico" in marcas:
            continue
        id_prev = previas.get(f.get("fila_excel"))
        if id_prev is not None and f.get("id_equipo") and _mismo_id(id_prev, f["id_equipo"]):
            f["marcas"] = marcas + ["id_numerico"]
            n += 1
    return n


def _parsear_excel_multi_sheet(wb: openpyxl.Workbook, cfg: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]], Dict[str, Any]]:
    """Parser genérico para planillas multi-hoja (Mantenimiento, American Global, General, Zeus)."""
    sheets_map = {_norm_sheet(s): s for s in wb.sheetnames}

    if cfg["tipo"] == "excel_zeus":
        hojas_odc = [s for s in wb.sheetnames if _norm_sheet(s) not in ("FILTROS", "FILTRO ACTA")]
        if not hojas_odc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El archivo de Zeus no contiene ninguna hoja con datos.",
            )
        filas: List[Dict[str, Any]] = []
        adv_sin_desc: List[Dict[str, Any]] = []
        hoja_valida_encontrada = False
        for sname in hojas_odc:
            ws = wb[sname]
            header = None
            idx_desc = idx_cant = idx_art = idx_obs = None
            for row_num, row_vals in enumerate(ws.iter_rows(max_col=12, values_only=True), start=1):
                if not any(v is not None and str(v).strip() != "" for v in row_vals):
                    continue
                if header is None:
                    h_norm = [_norm_header(v) for v in row_vals]
                    idx_desc = _encontrar_indice_columna(h_norm, ("DESCRIPCIÓN DEL ARTÍCULO", "DESCRIPCION DEL ARTICULO", "DESCRIPCIÓN", "DESCRIPCION"))
                    idx_cant = _encontrar_indice_columna(h_norm, ("CANTIDAD",))
                    if idx_desc is not None and idx_cant is not None:
                        hoja_valida_encontrada = True
                        header = h_norm
                        idx_art = _encontrar_indice_columna(h_norm, ("NÚMERO DE ARTÍCULO", "NUMERO DE ARTICULO", "CODIGO"))
                        idx_obs = _encontrar_indice_columna(h_norm, ("OBSERBACIONES", "OBSERVACIONES", "TIEMPO DE ENTREGA"))
                    else:
                        break
                    continue

                desc_raw = _limpiar_str(row_vals[idx_desc] if idx_desc < len(row_vals) else None)
                if not desc_raw:
                    continue
                cant_raw = row_vals[idx_cant] if idx_cant < len(row_vals) else 1
                try:
                    cant = max(1, int(float(cant_raw or 1)))
                except (ValueError, TypeError):
                    cant = 1

                art_raw = _limpiar_str(row_vals[idx_art] if idx_art is not None and idx_art < len(row_vals) else None)
                obs_raw = _limpiar_str(row_vals[idx_obs] if idx_obs is not None and idx_obs < len(row_vals) else None)
                filas.append({
                    "fila_excel": row_num,
                    "hoja": sname,
                    "estado": "stock",
                    "etiqueta_color": None,
                    "fecha": None,
                    "numero_orden": sname.strip(),
                    "codigo_barras": art_raw or None,
                    "descripcion": desc_raw[:255],
                    "cantidad": cant,
                    "id_equipo": None,
                    "serial": None,
                    "concatenado": None,
                    "oficina": None,
                    "tecnico": None,
                    "fecha_despacho": None,
                    "observacion": obs_raw[:255] if obs_raw else None,
                    "numero_orden_despacho": None,
                    "oficina_instalada": None,
                    "fecha_instalacion": None,
                })

        if not hoja_valida_encontrada:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Ninguna hoja de Zeus contiene las columnas obligatorias: Descripción del artículo y Cantidad.",
            )
        total_uds = sum(f["cantidad"] for f in filas)
        resumen = {
            "hoja_leida": ", ".join(hojas_odc),
            "total_equipos": total_uds,
            "bodega": total_uds,
            "bodega_cyan": 0,
            "salidas": 0,
            "instaladas": 0,
            "pendientes": 0,
            "prestamos": 0,
            "columnas_faltantes_opcionales": [],
        }
        advertencias = {
            "sin_serial_gsb": [],
            "seriales_duplicados": [],
            "fechas_invalidas": [],
            "sin_descripcion": adv_sin_desc,
            "salidas_sin_despacho": [],
        }
        return filas, advertencias, resumen

    # Verificar hojas obligatorias
    faltan_hojas = [h for h in cfg.get("hojas_obligatorias", []) if _norm_sheet(h) not in sheets_map]
    if faltan_hojas:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Faltan hojas obligatorias en el Excel: {', '.join(faltan_hojas)}. "
                f"Hojas encontradas: {', '.join(wb.sheetnames[:12])}."
            ),
        )

    filas = []
    adv_sin_serial = []
    adv_fechas_inv = []
    adv_sin_desc = []
    adv_salidas_sin_despacho = []
    serial_counter: Counter = Counter()
    serial_filas: Dict[str, List[int]] = defaultdict(list)

    def leer_hoja_std(hoja_key_norm: str, es_salidas: bool) -> None:
        sname = sheets_map.get(hoja_key_norm)
        if not sname:
            return
        ws = wb[sname]
        header = None
        empty_streak = 0
        rows_raw: List[Tuple[int, Tuple[Any, ...]]] = []
        for idx, r in enumerate(ws.iter_rows(max_col=18, values_only=True), start=1):
            if not any(v is not None and str(v).strip() != "" for v in r):
                empty_streak += 1
                if empty_streak > 200 and header is not None:
                    break
                continue
            empty_streak = 0
            if header is None:
                header = [_norm_header(c) for c in r]
            else:
                rows_raw.append((idx, r))

        if not header:
            if not es_salidas:
                raise HTTPException(
                    status_code=400,
                    detail=f"La hoja obligatoria '{sname}' no tiene encabezados.",
                )
            return

        if not es_salidas:
            falt_cols = []
            for nom, aliases in cfg.get("columnas_obligatorias_ig", []):
                if _encontrar_indice_columna(header, aliases) is None:
                    falt_cols.append(nom)
            if falt_cols:
                raise HTTPException(
                    status_code=400,
                    detail=f"Faltan columnas obligatorias en '{sname}': {', '.join(falt_cols)}.",
                )

        i_fecha = _encontrar_indice_columna(header, ("FECHA", "FECHA COMPRA EQUIPO"))
        i_doc = _encontrar_indice_columna(header, ("FACTURA", "DOCUMENTO", "NUMERO DE ORDEN"))
        i_cod = _encontrar_indice_columna(header, ("CODIGO DE BARRAS", "CODIGO BARRAS"))
        i_desc = _encontrar_indice_columna(header, ("DESCRIPCIÓN", "DESCRIPCION"))
        i_eq = _encontrar_indice_columna(header, ("ID. EQUIPO", "ID EQUIPO"))
        i_ser = _encontrar_indice_columna(header, ("SERIALES GSB", "SERIAL"))
        i_ofic = _encontrar_indice_columna(header, ("OFICINA",))
        i_tec = _encontrar_indice_columna(header, ("TECNICO",))
        i_f_sal = _encontrar_indice_columna(header, ("FECHA DE SALIDA", "FECHA DE DESPACHO"))
        i_obs = _encontrar_indice_columna(header, ("OBSERVACION",))
        i_ord_d = _encontrar_indice_columna(header, ("NUMERO DE ORDEN",))
        i_ofic_inst = _encontrar_indice_columna(header, ("OFICINA INSTALADA", "OFICINA INSTALDA"))
        i_f_inst = _encontrar_indice_columna(header, ("FECHA DE INSTALACION",))

        if i_desc is None:
            raise HTTPException(status_code=400, detail=f"Falta la columna DESCRIPCIÓN en '{sname}'.")

        for rnum, r in rows_raw:
            desc_raw = _limpiar_str(r[i_desc] if i_desc < len(r) else None)
            if "@" in desc_raw:
                continue
            if not desc_raw:
                adv_sin_desc.append({"fila": rnum, "hoja": sname, "detalle": "Sin DESCRIPCIÓN"})
                continue

            f_dt, f_bad, f_inv = _parsear_fecha(r[i_fecha] if i_fecha is not None and i_fecha < len(r) else None)
            fs_dt, fs_bad, fs_inv = _parsear_fecha(r[i_f_sal] if i_f_sal is not None and i_f_sal < len(r) else None)
            fi_dt, fi_bad, fi_inv = _parsear_fecha(r[i_f_inst] if i_f_inst is not None and i_f_inst < len(r) else None)
            if f_inv:
                adv_fechas_inv.append({"fila": rnum, "hoja": sname, "campo": "FECHA", "valor": f_bad, "descripcion": desc_raw})
            if fs_inv:
                adv_fechas_inv.append({"fila": rnum, "hoja": sname, "campo": "FECHA DE DESPACHO", "valor": fs_bad, "descripcion": desc_raw})
            if fi_inv:
                adv_fechas_inv.append({"fila": rnum, "hoja": sname, "campo": "FECHA DE INSTALACION", "valor": fi_bad, "descripcion": desc_raw})

            serial_raw = _limpiar_upper(r[i_ser] if i_ser is not None and i_ser < len(r) else None)
            ofic_raw = _limpiar_upper(r[i_ofic] if i_ofic is not None and i_ofic < len(r) else None)
            tec_raw = _limpiar_upper(r[i_tec] if i_tec is not None and i_tec < len(r) else None)
            ofic_inst_raw = _limpiar_upper(r[i_ofic_inst] if i_ofic_inst is not None and i_ofic_inst < len(r) else None)

            if serial_raw:
                serial_counter[serial_raw] += 1
                serial_filas[serial_raw].append(rnum)
            elif not _es_excepcion_serial(desc_raw):
                adv_sin_serial.append({"fila": rnum, "hoja": sname, "descripcion": desc_raw})

            if not es_salidas:
                estado = "stock"
            else:
                if "DANAD" in _sin_tildes(ofic_inst_raw) or "DEVUELT" in _sin_tildes(ofic_inst_raw) or "BODEGA" in _sin_tildes(ofic_inst_raw):
                    estado = "instalado"
                elif ofic_inst_raw or fi_dt:
                    estado = "instalado"
                else:
                    estado = "pendiente"
                if not _es_excepcion_serial(desc_raw) and not ofic_raw and not tec_raw and not fs_dt:
                    adv_salidas_sin_despacho.append({"fila": rnum, "hoja": sname, "descripcion": desc_raw, "serial": serial_raw or "N/A"})

            filas.append({
                "fila_excel": rnum,
                "hoja": sname,
                "estado": estado,
                "etiqueta_color": None,
                "fecha": f_dt.isoformat() if f_dt else None,
                "numero_orden": _limpiar_str(r[i_doc] if i_doc is not None and i_doc < len(r) else None) or None,
                "codigo_barras": _limpiar_str(r[i_cod] if i_cod is not None and i_cod < len(r) else None) or None,
                "descripcion": desc_raw[:255],
                "cantidad": 1,
                "id_equipo": _limpiar_str(r[i_eq] if i_eq is not None and i_eq < len(r) else None) or None,
                "serial": serial_raw or None,
                "concatenado": None,
                "oficina": ofic_raw or None,
                "tecnico": tec_raw or None,
                "fecha_despacho": fs_dt.isoformat() if fs_dt else None,
                "observacion": _limpiar_str(r[i_obs] if i_obs is not None and i_obs < len(r) else None) or None,
                "numero_orden_despacho": _limpiar_str(r[i_ord_d] if i_ord_d is not None and i_ord_d < len(r) else None) or None,
                "oficina_instalada": ofic_inst_raw or None,
                "fecha_instalacion": fi_dt.isoformat() if fi_dt else None,
            })

    leer_hoja_std("INVENTARIO GENERAL", es_salidas=False)
    if "SALIDAS" in sheets_map:
        leer_hoja_std("SALIDAS", es_salidas=True)

    # Préstamos si existe hoja PRESTAMOS
    prestamos_total = 0
    if "PRESTAMOS" in sheets_map:
        ws_p = wb[sheets_map["PRESTAMOS"]]
        for rnum, r in enumerate(ws_p.iter_rows(max_col=5, values_only=True), start=1):
            if rnum == 1:
                continue
            d_p = _limpiar_str(r[0] if len(r) > 0 else None)
            c_p = _limpiar_str(r[1] if len(r) > 1 else None)
            if d_p and c_p:
                try:
                    qty = int(float(c_p))
                    prestamos_total += max(0, qty)
                except ValueError:
                    pass

    adv_duplicados = [
        {"serial": s, "cantidad": cnt, "filas": serial_filas[s]}
        for s, cnt in serial_counter.items()
        if cnt > 1
    ]
    bodega = sum(1 for f in filas if f["estado"] == "stock")
    instaladas = sum(1 for f in filas if f["estado"] == "instalado")
    pendientes = sum(1 for f in filas if f["estado"] == "pendiente")

    resumen = {
        "hoja_leida": ", ".join([s for s in (sheets_map.get("INVENTARIO GENERAL"), sheets_map.get("SALIDAS")) if s]),
        "total_equipos": bodega + instaladas + pendientes + prestamos_total,
        "bodega": bodega,
        "bodega_cyan": 0,
        "salidas": instaladas + pendientes,
        "instaladas": instaladas,
        "pendientes": pendientes,
        "prestamos": prestamos_total,
        "columnas_faltantes_opcionales": [],
    }
    advertencias = {
        "sin_serial_gsb": adv_sin_serial,
        "seriales_duplicados": adv_duplicados,
        "fechas_invalidas": adv_fechas_inv,
        "sin_descripcion": adv_sin_desc,
        "salidas_sin_despacho": adv_salidas_sin_despacho,
    }
    return filas, advertencias, resumen


def parsear_archivo_planilla(ruta_archivo: Any, planilla: InventarioPlanilla) -> Tuple[List[Dict[str, Any]], Dict[str, Any], Dict[str, Any]]:
    cfg = obtener_config_planilla(planilla)
    try:
        wb = openpyxl.load_workbook(ruta_archivo, read_only=True, data_only=True)
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"No se pudo abrir el archivo Excel (.xlsx). Asegúrate de que no esté corrupto ni protegido con contraseña. ({exc})",
        ) from exc

    try:
        if cfg["tipo"] == "app_single_sheet":
            principal = cfg.get("formato_principal")
            hojas_p = {_norm_sheet(h) for h in (principal or {}).get("hojas", [])}
            hoja_p = next((h for h in wb.sheetnames if _norm_sheet(h) in hojas_p), None)
            hoja_alt = next((h for h in wb.sheetnames if _norm_sheet(h) in set(cfg["hojas_validas"])), None)
            if principal and hoja_p:
                return _parsear_comware_tabla_estado(wb[hoja_p], principal)
            if principal and not hoja_alt:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"El archivo no tiene la hoja '{principal['hojas'][0]}' (formato principal) ni la hoja "
                        f"'BASE DE DATOS PARA INVENTARIO F' (formato anterior). Hojas encontradas: "
                        f"{', '.join(wb.sheetnames[:10]) or '(ninguna)'}. Si se renombró, devuélvele su nombre original. "
                        f"No se modificó el inventario."
                    ),
                )
            return _parsear_comware_single_sheet(wb, cfg)
        return _parsear_excel_multi_sheet(wb, cfg)
    finally:
        wb.close()


# ═════════════════════════════════════════════════════════════════════════════
# DIFF Y MOVIMIENTOS DE LA APP
# ═════════════════════════════════════════════════════════════════════════════

def _build_match_key_counter(rows: List[Dict[str, Any]]) -> Dict[Tuple[Any, ...], Dict[str, Any]]:
    counts: Counter = Counter()
    mapped: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for r in rows:
        serial = (r.get("serial") or "").strip().upper()
        if serial and serial not in ("N/A", "NA", "-"):
            base: Tuple[Any, ...] = ("S", serial)
        else:
            base = (
                "NS",
                (r.get("descripcion") or "").strip().upper(),
                r.get("fecha") or "",
                (r.get("numero_orden") or "").strip().upper(),
            )
        occ = counts[base]
        counts[base] += 1
        mapped[base + (occ,)] = r
    return mapped


def _calcular_diff(filas_nuevas: List[Dict[str, Any]], filas_actuales: List[Dict[str, Any]]) -> Dict[str, Any]:
    map_nuevo = _build_match_key_counter(filas_nuevas)
    map_actual = _build_match_key_counter(filas_actuales)

    keys_nuevo = set(map_nuevo.keys())
    keys_actual = set(map_actual.keys())

    nuevos_keys = sorted(keys_nuevo - keys_actual, key=lambda k: str(k))
    elim_keys = sorted(keys_actual - keys_nuevo, key=lambda k: str(k))
    comunes = keys_nuevo & keys_actual

    cambios_estado: List[Dict[str, Any]] = []
    cambios_datos: List[Dict[str, Any]] = []
    sin_cambios = 0

    campos_comparar = ("tecnico", "oficina", "fecha_despacho", "oficina_instalada", "fecha_instalacion", "observacion", "numero_orden_despacho")

    for k in comunes:
        rn = map_nuevo[k]
        ra = map_actual[k]
        # Se compara el estado visible (Bodega / Salida / Préstamo): toda salida es "Salida"
        if _estado_visible(rn.get("estado")) != _estado_visible(ra.get("estado")):
            cambios_estado.append({
                "serial": rn.get("serial") or "Sin serial",
                "descripcion": rn.get("descripcion"),
                "estado_anterior": _estado_visible(ra.get("estado")),
                "estado_nuevo": _estado_visible(rn.get("estado")),
                "tecnico": rn.get("tecnico") or ra.get("tecnico"),
            })
        else:
            diffs_campos = []
            for camp in campos_comparar:
                vn = (rn.get(camp) or "").strip() if isinstance(rn.get(camp), str) else rn.get(camp)
                va = (ra.get(camp) or "").strip() if isinstance(ra.get(camp), str) else ra.get(camp)
                if (vn or "") != (va or ""):
                    diffs_campos.append({"campo": camp, "antes": va or "", "despues": vn or ""})
            if diffs_campos:
                cambios_datos.append({
                    "serial": rn.get("serial") or "Sin serial",
                    "descripcion": rn.get("descripcion"),
                    "campos": diffs_campos,
                })
            else:
                sin_cambios += 1

    def _item_resumen(r: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "serial": r.get("serial") or "Sin serial",
            "descripcion": r.get("descripcion"),
            "estado": _estado_visible(r.get("estado")),
            "tecnico": r.get("tecnico"),
            "oficina": r.get("oficina"),
        }

    return {
        "nuevos": len(nuevos_keys),
        "eliminados": len(elim_keys),
        "cambios_estado": len(cambios_estado),
        "cambios_datos": len(cambios_datos),
        "sin_cambios": sin_cambios,
        "detalles": {
            "nuevos": [_item_resumen(map_nuevo[k]) for k in nuevos_keys[:150]],
            "eliminados": [_item_resumen(map_actual[k]) for k in elim_keys[:150]],
            "cambios_estado": cambios_estado[:150],
            "cambios_datos": cambios_datos[:150],
        },
    }


def _obtener_filas_actuales_planilla(db: Session, planilla: InventarioPlanilla) -> List[Dict[str, Any]]:
    if planilla.fuente == "app":
        rows = db.execute(
            text(
                "SELECT estado, descripcion, serial, fecha, numero_orden, tecnico, oficina, "
                "fecha_despacho, oficina_instalada, fecha_instalacion, observacion, numero_orden_despacho "
                "FROM inventario_registros "
                "WHERE planilla_id = :pid AND anulado_en IS NULL "
                "ORDER BY id ASC"
            ),
            {"pid": planilla.id},
        ).fetchall()
        return [
            {
                "estado": r[0],
                "descripcion": r[1],
                "serial": r[2],
                "fecha": r[3].isoformat() if r[3] else None,
                "numero_orden": r[4],
                "tecnico": r[5],
                "oficina": r[6],
                "fecha_despacho": r[7].isoformat() if r[7] else None,
                "oficina_instalada": r[8],
                "fecha_instalacion": r[9].isoformat() if r[9] else None,
                "observacion": r[10],
                "numero_orden_despacho": r[11],
            }
            for r in rows
        ]

    ruta_actual, _ = resolver_ruta_excel(planilla_id=planilla.id, planilla_nombre=planilla.nombre)
    if not ruta_actual or not os.path.exists(ruta_actual):
        return []
    try:
        filas, _, _ = parsear_archivo_planilla(ruta_actual, planilla)
        return filas
    except HTTPException:
        return []


def _detectar_movimientos_app_post_carga(
    db: Session,
    planilla_id: int,
    filas_excel: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Detecta movimientos registrados en la app después de la última carga de Excel."""
    ultima_carga = db.scalar(
        select(InventarioCargaExcel)
        .where(
            InventarioCargaExcel.planilla_id == planilla_id,
            InventarioCargaExcel.estado == "aplicada",
        )
        .order_by(InventarioCargaExcel.fecha.desc(), InventarioCargaExcel.id.desc())
        .limit(1)
    )
    desde_dt = ultima_carga.fecha if ultima_carga else None

    sql = (
        "SELECT m.id, m.tipo, m.fecha, m.detalle_items, m.resumen_texto, m.motivo, u.nombre "
        "FROM inventario_historial_movimientos m "
        "LEFT JOIN usuarios u ON u.id = m.usuario_id "
        "WHERE m.planilla_id = :pid "
        "AND m.tipo IN ('entrada', 'salida', 'instalacion', 'devolucion', 'anulacion') "
    )
    params: Dict[str, Any] = {"pid": planilla_id}
    if desde_dt:
        sql += "AND m.fecha > :desde "
        params["desde"] = desde_dt
    sql += "ORDER BY m.fecha DESC, m.id DESC"

    movs = db.execute(text(sql), params).fetchall()
    if not movs:
        return {"total_en_app": 0, "no_reflejados": 0, "fecha_ultima_carga": desde_dt.isoformat() if desde_dt else None, "movimientos": []}

    estado_por_serial: Dict[str, str] = {}
    for f in filas_excel:
        s = (f.get("serial") or "").strip().upper()
        if s:
            estado_por_serial[s] = f["estado"]

    lista = []
    no_reflejados = 0
    for mid, mtipo, mfecha, detalle, res_txt, motivo, unombre in movs:
        seriales_mov = []
        if isinstance(detalle, list):
            for it in detalle:
                if isinstance(it, dict):
                    if it.get("serial"):
                        seriales_mov.append(str(it["serial"]).upper())
                    for s in (it.get("seriales") or []):
                        seriales_mov.append(str(s).upper())

        reflejado = True
        if not seriales_mov:
            reflejado = False
        else:
            for s in seriales_mov:
                est_ex = estado_por_serial.get(s)
                if mtipo == "entrada" and est_ex not in ("stock", "pendiente", "instalado"):
                    reflejado = False
                elif mtipo == "salida" and est_ex not in ("pendiente", "instalado"):
                    reflejado = False
                elif mtipo == "instalacion" and est_ex != "instalado":
                    reflejado = False
                elif mtipo == "devolucion" and est_ex != "stock":
                    reflejado = False
                elif mtipo == "anulacion" and est_ex is not None:
                    reflejado = False

        if not reflejado:
            no_reflejados += 1

        lista.append({
            "id": mid,
            "tipo": mtipo,
            "fecha": mfecha.isoformat() if mfecha else None,
            "usuario": unombre or "Sistema",
            "resumen": res_txt or mtipo,
            "motivo": motivo,
            "seriales": seriales_mov[:10],
            "en_excel": reflejado,
        })

    return {
        "total_en_app": len(lista),
        "no_reflejados": no_reflejados,
        "fecha_ultima_carga": desde_dt.isoformat() if desde_dt else None,
        "movimientos": lista,
    }


# ═════════════════════════════════════════════════════════════════════════════
# ESQUEMA (idempotente, se ejecuta al arrancar; espejo de la migración 0029)
# ═════════════════════════════════════════════════════════════════════════════

SQL_ESQUEMA_CARGAS_EXCEL = [
    "ALTER TABLE inventario_cargas_excel "
    "DROP COLUMN IF EXISTS respaldo_registros, "
    "DROP COLUMN IF EXISTS ruta_respaldo_excel, "
    "DROP COLUMN IF EXISTS ruta_archivo_original, "
    "DROP COLUMN IF EXISTS advertencias, "
    "DROP COLUMN IF EXISTS revertida_por_id, "
    "DROP COLUMN IF EXISTS revertida_en, "
    "ADD COLUMN IF NOT EXISTS duracion_ms INTEGER;",
    "UPDATE inventario_cargas_excel SET resumen_diff = ("
    "  SELECT COALESCE(jsonb_object_agg(k, v), '{}'::jsonb) FROM jsonb_each(resumen_diff) AS e(k, v) "
    "  WHERE k IN ('nuevos', 'eliminados', 'cambios_estado', 'cambios_datos', 'sin_cambios')"
    ") WHERE resumen_diff ? 'detalles';",
    "UPDATE inventario_cargas_excel SET estado = 'aplicada' WHERE estado <> 'aplicada';",
    "ALTER TABLE inventario_previsualizaciones_excel "
    "ALTER COLUMN ruta_archivo_tmp DROP NOT NULL, "
    "ADD COLUMN IF NOT EXISTS estado_aplicacion VARCHAR(20), "
    "ADD COLUMN IF NOT EXISTS aplicacion_iniciada_en TIMESTAMP WITHOUT TIME ZONE, "
    "ADD COLUMN IF NOT EXISTS mensaje_aplicacion TEXT, "
    "ADD COLUMN IF NOT EXISTS resultado_aplicacion JSONB;",
]


def asegurar_esquema_cargas_excel(engine: Any) -> None:
    """Deja las tablas de carga Excel sin columnas de respaldo y con estado de aplicación."""
    import json as _json

    with engine.begin() as conn:
        # Los ALTER toman bloqueo exclusivo aunque no cambien nada: solo se ejecutan si
        # el esquema todavía no está al día (evita chocar con una carga en curso).
        pendiente = conn.execute(text(
            "SELECT "
            " EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'inventario_cargas_excel' "
            "         AND column_name = 'respaldo_registros') "
            " OR NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'inventario_cargas_excel' "
            "         AND column_name = 'duracion_ms') "
            " OR NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'inventario_previsualizaciones_excel' "
            "         AND column_name = 'resultado_aplicacion') "
            " OR NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'inventario_planillas' "
            "         AND column_name = 'config_excel')"
        )).scalar()
        if pendiente:
            for sql in SQL_ESQUEMA_CARGAS_EXCEL:
                conn.execute(text(sql))
            conn.execute(text("ALTER TABLE inventario_planillas ADD COLUMN IF NOT EXISTS config_excel JSONB;"))
        conn.execute(
            text(
                "UPDATE inventario_planillas SET config_excel = CAST(:cfg AS jsonb) "
                "WHERE id = :id AND (config_excel IS NULL OR NOT config_excel ? 'formato_principal')"
            ),
            {"cfg": _json.dumps(CONFIG_EXCEL_COMWARE, ensure_ascii=False), "id": PLANILLA_COMWARE_ID},
        )
    # Restos de la versión anterior (copias de Excel subidos y respaldos en disco)
    if os.path.isdir(DIR_CARGAS_EXCEL):
        for nombre in os.listdir(DIR_CARGAS_EXCEL):
            dir_pl = os.path.join(DIR_CARGAS_EXCEL, nombre)
            for sub in ("subidos", "respaldos"):
                ruta = os.path.join(dir_pl, sub)
                if os.path.isdir(ruta):
                    shutil.rmtree(ruta, onerror=_forzar_borrado)


def _forzar_borrado(func: Any, path: str, _exc: Any) -> None:
    # Los Excel subidos se guardaban como solo lectura
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


# ═════════════════════════════════════════════════════════════════════════════
# PREVISUALIZAR / APLICAR / ESTADO / HISTORIAL
# ═════════════════════════════════════════════════════════════════════════════

CLAVES_CONTADORES_DIFF = ("nuevos", "eliminados", "cambios_estado", "cambios_datos", "sin_cambios")


def _limpiar_previews_expiradas(db: Session) -> None:
    corte = datetime.now() - timedelta(hours=1)
    viejas = db.scalars(
        select(InventarioPrevisualizacionExcel).where(InventarioPrevisualizacionExcel.expira_en < corte)
    ).all()
    for p in viejas:
        if p.estado_aplicacion == "aplicando":
            continue
        if p.ruta_archivo_tmp and os.path.exists(p.ruta_archivo_tmp):
            try:
                os.remove(p.ruta_archivo_tmp)
            except OSError:
                pass
        db.delete(p)


def previsualizar_excel_planilla(
    db: Session,
    planilla_id: int,
    contenido_bytes: bytes,
    nombre_archivo: str,
    usuario_id: int,
) -> Dict[str, Any]:
    """Valida, parsea y guarda previsualización en BD (TTL 15 min) sin alterar inventario real.

    En planillas app-managed el Excel se lee en memoria y no se escribe a disco:
    la aplicación usa las filas ya parseadas guardadas con el token.
    """
    planilla = db.get(InventarioPlanilla, planilla_id)
    if not planilla or not planilla.activa:
        raise HTTPException(status_code=404, detail="Planilla no encontrada o inactiva.")

    nombre_limpio = os.path.basename(nombre_archivo or "archivo.xlsx")
    if not nombre_limpio.lower().endswith(".xlsx"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Solo se permiten archivos Excel con extensión .xlsx.",
        )

    if len(contenido_bytes) > MAX_EXCEL_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El archivo supera el tamaño máximo permitido de 20 MB.",
        )

    if not contenido_bytes:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El archivo está vacío.")

    token = uuid.uuid4().hex
    ruta_tmp: Optional[str] = None
    if planilla.fuente != "app":
        # Planillas basadas en archivo: el Excel subido pasará a ser la fuente de datos.
        dir_tmp = os.path.join(DIR_CARGAS_EXCEL, f"planilla_{planilla_id}", "tmp")
        os.makedirs(dir_tmp, exist_ok=True)
        ruta_tmp = os.path.join(dir_tmp, f"{token}_{nombre_limpio}")
        with open(ruta_tmp, "wb") as f:
            f.write(contenido_bytes)

    try:
        filas, advertencias, resumen = parsear_archivo_planilla(io.BytesIO(contenido_bytes), planilla)
        if planilla.fuente == "app" and resumen.get("formato"):
            resumen["marcas_id_heredadas"] = heredar_marcas_bd(db, planilla_id, filas)
        filas_actuales = _obtener_filas_actuales_planilla(db, planilla)
        diff = _calcular_diff(filas, filas_actuales)
        movimientos_app = _detectar_movimientos_app_post_carga(db, planilla_id, filas)

        ahora_dt = datetime.now()
        expira_en = ahora_dt + timedelta(minutes=PREVIEW_TTL_MINUTOS)
        _limpiar_previews_expiradas(db)

        prev = InventarioPrevisualizacionExcel(
            token=token,
            planilla_id=planilla_id,
            usuario_id=usuario_id,
            creado_en=ahora_dt,
            expira_en=expira_en,
            nombre_archivo=nombre_limpio,
            ruta_archivo_tmp=ruta_tmp,
            resumen=resumen,
            diff=diff,
            advertencias=advertencias,
            movimientos_app=movimientos_app,
            # Sin claves vacías: reduce el JSONB (~5 MB) y el INSERT trata la clave ausente como NULL
            filas_parseadas=[{k: v for k, v in f.items() if v not in (None, "")} for f in filas],
            usado=False,
        )
        db.add(prev)
        db.commit()

        # Resumir conteos de advertencias para la UI sin perder detalle
        return {
            "token": token,
            "planilla_id": planilla_id,
            "planilla_nombre": planilla.nombre,
            "nombre_archivo": nombre_limpio,
            "expira_en": expira_en.isoformat(),
            "resumen": resumen,
            "diff": diff,
            "advertencias": {
                "sin_serial_gsb": advertencias["sin_serial_gsb"][:150],
                "sin_serial_gsb_total": len(advertencias["sin_serial_gsb"]),
                "seriales_duplicados": advertencias["seriales_duplicados"][:150],
                "seriales_duplicados_total": len(advertencias["seriales_duplicados"]),
                "fechas_invalidas": advertencias["fechas_invalidas"][:150],
                "fechas_invalidas_total": len(advertencias["fechas_invalidas"]),
                "sin_descripcion": advertencias["sin_descripcion"][:150],
                "sin_descripcion_total": len(advertencias["sin_descripcion"]),
                "salidas_sin_despacho": advertencias["salidas_sin_despacho"][:150],
                "salidas_sin_despacho_total": len(advertencias["salidas_sin_despacho"]),
                "colores_no_reconocidos": advertencias.get("colores_no_reconocidos", [])[:150],
                "colores_no_reconocidos_total": len(advertencias.get("colores_no_reconocidos", [])),
            },
            "movimientos_app": movimientos_app,
        }
    except Exception:
        if ruta_tmp and os.path.exists(ruta_tmp):
            try:
                os.remove(ruta_tmp)
            except OSError:
                pass
        db.rollback()
        raise


def _obtener_ruta_destino_excel_planilla(planilla: InventarioPlanilla) -> str:
    ruta_actual, _ = resolver_ruta_excel(planilla_id=planilla.id, planilla_nombre=planilla.nombre)
    if ruta_actual and os.path.exists(ruta_actual):
        return ruta_actual
    os.makedirs(DIRECTORIOS_DATOS[0], exist_ok=True)
    safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", planilla.nombre).strip("_")
    return os.path.join(DIRECTORIOS_DATOS[0], f"{safe_name}.xlsx")


# INSERT masivo 100 % en el servidor: las filas ya parseadas viven en el JSONB del
# token, así que se expanden con jsonb_array_elements sin pasar por Python ni por la
# red (~5 MB para ~10.000 filas). LEFT() respeta el largo de cada columna.
_SQL_INSERT_DESDE_PREVIEW = text("""
INSERT INTO inventario_registros (
    planilla_id, hoja, estado, fecha, numero_orden, codigo_barras, descripcion,
    cantidad, id_equipo, serial, concatenado, oficina, tecnico, fecha_despacho,
    observacion, numero_orden_despacho, oficina_instalada, fecha_instalacion,
    etiqueta_color, datos_extra, creado_en, actualizado_en, creado_por_id
)
SELECT
    :pid,
    LEFT(COALESCE(NULLIF(f->>'hoja', ''), 'BASE DE DATOS PARA INVENTARIO F'), 60),
    LEFT(COALESCE(NULLIF(f->>'estado', ''), 'stock'), 20),
    NULLIF(f->>'fecha', '')::date,
    LEFT(NULLIF(f->>'numero_orden', ''), 100),
    LEFT(NULLIF(f->>'codigo_barras', ''), 100),
    LEFT(COALESCE(NULLIF(f->>'descripcion', ''), 'SIN DESCRIPCION'), 255),
    GREATEST(COALESCE(NULLIF(f->>'cantidad', '')::numeric::int, 1), 1),
    LEFT(NULLIF(f->>'id_equipo', ''), 60),
    LEFT(NULLIF(f->>'serial', ''), 120),
    LEFT(NULLIF(f->>'concatenado', ''), 200),
    LEFT(NULLIF(f->>'oficina', ''), 120),
    LEFT(NULLIF(f->>'tecnico', ''), 120),
    NULLIF(f->>'fecha_despacho', '')::date,
    LEFT(NULLIF(f->>'observacion', ''), 255),
    LEFT(NULLIF(f->>'numero_orden_despacho', ''), 100),
    LEFT(NULLIF(f->>'oficina_instalada', ''), 120),
    NULLIF(f->>'fecha_instalacion', '')::date,
    LEFT(NULLIF(f->>'etiqueta_color', ''), 20),
    jsonb_strip_nulls(jsonb_build_object(
        'fila_excel', f->'fila_excel', 'marcas', f->'marcas', 'color_no_reconocido', f->'color_no_reconocido'
    )),
    :ahora, :ahora, :uid
FROM inventario_previsualizaciones_excel p
CROSS JOIN LATERAL jsonb_array_elements(p.filas_parseadas) WITH ORDINALITY AS e(f, n)
WHERE p.token = :tok
ORDER BY e.n
""")


def _aplicar_en_transaccion(
    db: Session,
    planilla_id: int,
    token: str,
    usuario_id: int,
    usuario_nombre: str,
) -> Dict[str, Any]:
    """Reemplazo completo del inventario de la planilla en UNA transacción.

    DELETE de los registros de la planilla + un INSERT ... SELECT masivo que expande
    en el servidor las filas ya parseadas de la vista previa. Sin respaldo previo: el administrador conserva
    su Excel descargado.
    """
    t0 = time.perf_counter()
    advisory_lock_planilla(db, planilla_id)

    planilla = db.get(InventarioPlanilla, planilla_id)
    if not planilla or not planilla.activa:
        raise HTTPException(status_code=404, detail="La planilla no existe o está inactiva.")

    prev = db.scalar(
        select(InventarioPrevisualizacionExcel)
        .where(InventarioPrevisualizacionExcel.token == token)
        .with_for_update()
    )
    if not prev or prev.planilla_id != planilla_id:
        raise HTTPException(status_code=410, detail="La vista previa expiró, vuelve a subir el archivo.")
    if prev.usado:
        raise HTTPException(status_code=409, detail="Esta vista previa ya fue aplicada.")

    resumen = prev.resumen or {}
    # Solo los contadores del diff (sin bajar las listas de detalle)
    fila_cont = db.execute(
        text(
            "SELECT " + ", ".join(f"COALESCE((diff->>'{k}')::int, 0)" for k in CLAVES_CONTADORES_DIFF)
            + " FROM inventario_previsualizaciones_excel WHERE token = :tok"
        ),
        {"tok": token},
    ).one()
    contadores = dict(zip(CLAVES_CONTADORES_DIFF, (int(v) for v in fila_cont)))
    tiempos: Dict[str, int] = {}

    if planilla.fuente == "app":
        t = time.perf_counter()
        db.execute(text("DELETE FROM inventario_registros WHERE planilla_id = :pid"), {"pid": planilla_id})
        tiempos["delete_ms"] = int((time.perf_counter() - t) * 1000)

        t = time.perf_counter()
        ins = db.execute(
            _SQL_INSERT_DESDE_PREVIEW,
            {"pid": planilla_id, "tok": token, "ahora": datetime.now(), "uid": usuario_id},
        )
        tiempos["insert_ms"] = int((time.perf_counter() - t) * 1000)
        tiempos["filas_insertadas"] = int(ins.rowcount or 0)
    else:
        # Planilla basada en archivo: el Excel subido pasa a ser la fuente de datos.
        if not prev.ruta_archivo_tmp or not os.path.exists(prev.ruta_archivo_tmp):
            raise HTTPException(
                status_code=410,
                detail="El archivo de la vista previa ya no está en el servidor (posible reinicio). Vuelve a subir el archivo.",
            )
        ruta_destino = _obtener_ruta_destino_excel_planilla(planilla)
        os.makedirs(os.path.dirname(ruta_destino), exist_ok=True)
        tmp_dest = f"{ruta_destino}.tmp.{os.getpid()}"
        shutil.move(prev.ruta_archivo_tmp, tmp_dest)
        os.replace(tmp_dest, ruta_destino)

    ahora_fin = ahora_utc()  # la BD guarda UTC (igual en Render y en local)
    carga = InventarioCargaExcel(
        planilla_id=planilla_id,
        usuario_id=usuario_id,
        usuario_nombre=usuario_nombre,
        fecha=ahora_fin,
        nombre_archivo=prev.nombre_archivo,
        resumen_diff=contadores,
        total_equipos=int(resumen.get("total_equipos", 0)),
        bodega=int(resumen.get("bodega", 0)),
        salidas=int(resumen.get("salidas", 0)),
        pendientes=int(resumen.get("pendientes", 0)),
        instaladas=int(resumen.get("instaladas", 0)),
        prestamos=int(resumen.get("prestamos", 0)),
        estado="aplicada",
    )
    db.add(carga)
    db.flush()

    db.add(InventarioHistorialMovimiento(
        planilla_id=planilla_id,
        tipo="carga_excel",
        usuario_id=usuario_id,
        fecha=ahora_fin,
        detalle_items={
            "carga_id": carga.id,
            "nombre_archivo": prev.nombre_archivo,
            "resumen": resumen,
            "diff": contadores,
        },
        resumen_texto=(
            f"Carga Excel '{prev.nombre_archivo}': {resumen.get('total_equipos', 0)} equipos · "
            f"{resumen.get('bodega', 0)} bodega · {resumen.get('salidas', 0)} salidas"
        ),
    ))

    duracion_ms = int((time.perf_counter() - t0) * 1000)
    carga.duracion_ms = duracion_ms

    resultado = {
        "ok": True,
        "carga_id": carga.id,
        "planilla_id": planilla_id,
        "nombre_archivo": prev.nombre_archivo,
        "resumen": resumen,
        "duracion_ms": duracion_ms,
        "tiempos": tiempos,
        "mensaje": (
            f"Excel cargado: {resumen.get('total_equipos', 0)} equipos · "
            f"{resumen.get('bodega', 0)} en bodega · {resumen.get('salidas', 0)} salidas"
        ),
    }
    prev.usado = True
    prev.estado_aplicacion = "aplicada"
    prev.mensaje_aplicacion = resultado["mensaje"]
    prev.resultado_aplicacion = resultado
    db.commit()
    return resultado


def _mensaje_error_usuario(exc: BaseException) -> str:
    """Traduce una excepción técnica a un motivo corto y entendible para el modal."""
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    txt = str(exc).lower()
    if isinstance(exc, OperationalError) or isinstance(exc, DBAPIError):
        if "statement timeout" in txt or "canceling statement" in txt:
            return "La carga tardó demasiado en la base de datos. Intenta de nuevo en unos minutos."
        if "lock timeout" in txt or "deadlock" in txt:
            return "Otra operación estaba modificando esta planilla. Intenta de nuevo."
        if "connection" in txt or "server closed" in txt or "ssl" in txt:
            return "Se perdió la conexión con la base de datos durante la carga. Intenta de nuevo."
    if isinstance(exc, IntegrityError):
        return "Algún dato del Excel no es válido para la base de datos. Revisa el archivo."
    if isinstance(exc, OSError):
        return "No se pudo escribir el archivo en el servidor."
    return "Error inesperado al aplicar la carga."


def iniciar_aplicacion_excel(db: Session, planilla_id: int, token: str) -> Dict[str, Any]:
    """Valida el token y lo marca como 'aplicando'. La aplicación real corre en segundo plano."""
    prev = db.scalar(
        select(InventarioPrevisualizacionExcel)
        .where(InventarioPrevisualizacionExcel.token == token)
        .with_for_update()
    )
    if not prev or prev.planilla_id != planilla_id:
        raise HTTPException(status_code=410, detail="La vista previa expiró, vuelve a subir el archivo.")
    if prev.usado:
        raise HTTPException(status_code=409, detail="Esta vista previa ya fue aplicada.")
    if prev.estado_aplicacion == "aplicando":
        db.rollback()
        return {"estado": "aplicando", "token": token}
    if prev.expira_en < datetime.now():
        raise HTTPException(status_code=410, detail="La vista previa expiró, vuelve a subir el archivo.")

    prev.estado_aplicacion = "aplicando"
    prev.aplicacion_iniciada_en = datetime.now()
    prev.mensaje_aplicacion = None
    prev.resultado_aplicacion = None
    db.commit()
    return {"estado": "aplicando", "token": token}


def ejecutar_aplicacion_excel(
    planilla_id: int,
    token: str,
    usuario_id: int,
    usuario_nombre: str,
) -> None:
    """Tarea en segundo plano: aplica la carga con su propia sesión y deja el estado en el token."""
    from app.database import SessionLocal
    from app.models.usuario import Usuario
    from app.services.auditoria import registrar_auditoria

    db = SessionLocal()
    t0 = time.perf_counter()
    try:
        try:
            res = _aplicar_en_transaccion(db, planilla_id, token, usuario_id, usuario_nombre)
        except Exception as exc:  # noqa: BLE001 — se reporta al usuario y al log
            db.rollback()
            mensaje = _mensaje_error_usuario(exc)
            if isinstance(exc, HTTPException):
                logger.warning("[CargaExcel] planilla=%s token=%s rechazada: %s", planilla_id, token, exc.detail)
            else:
                logger.exception(
                    "[CargaExcel] planilla=%s token=%s falló tras %.1fs",
                    planilla_id, token, time.perf_counter() - t0,
                )
            prev = db.get(InventarioPrevisualizacionExcel, token)
            if prev is not None:
                prev.estado_aplicacion = "error"
                prev.mensaje_aplicacion = mensaje
                db.commit()
            try:
                actor = db.get(Usuario, usuario_id)
                if actor:
                    registrar_auditoria(
                        db, actor=actor, usuario_objetivo=None, accion="INVENTARIO_CARGAR_EXCEL",
                        detalle=f"{mensaje} (Planilla id={planilla_id}) [{type(exc).__name__}: {str(exc)[:300]}]",
                        resultado="fallido",
                    )
            except Exception:
                db.rollback()
            return

        logger.info(
            "[CargaExcel] planilla=%s aplicada en %d ms (%s) · %s",
            planilla_id, res["duracion_ms"], res.get("tiempos"), res["mensaje"],
        )
        try:
            invalidar_meta_excel_vivo(planilla_id)  # el Excel vivo se regenera desde BD al descargar
            invalidar_caches_planilla(planilla_id)
        except Exception:
            logger.exception("[CargaExcel] No se pudieron invalidar cachés de planilla %s", planilla_id)
        try:
            actor = db.get(Usuario, usuario_id)
            if actor:
                registrar_auditoria(
                    db, actor=actor, usuario_objetivo=None, accion="INVENTARIO_CARGAR_EXCEL",
                    detalle=res["mensaje"] + f" (Planilla id={planilla_id}, archivo={res['nombre_archivo']}, {res['duracion_ms']} ms)",
                    resultado="exitoso",
                )
        except Exception:
            db.rollback()
            logger.exception("[CargaExcel] No se pudo registrar auditoría de carga %s", res.get("carga_id"))
    finally:
        db.close()


# Si la tarea quedó 'aplicando' más de este tiempo, el proceso murió (reinicio/deploy):
# la transacción no se confirmó y el inventario quedó intacto.
_MAX_MINUTOS_APLICANDO = 10


def obtener_estado_aplicacion(db: Session, planilla_id: int, token: str) -> Dict[str, Any]:
    prev = db.get(InventarioPrevisualizacionExcel, token)
    if not prev or prev.planilla_id != planilla_id:
        raise HTTPException(status_code=410, detail="La vista previa expiró, vuelve a subir el archivo.")

    estado = prev.estado_aplicacion or ("aplicada" if prev.usado else "pendiente")
    if (
        estado == "aplicando"
        and prev.aplicacion_iniciada_en
        and datetime.now() - prev.aplicacion_iniciada_en > timedelta(minutes=_MAX_MINUTOS_APLICANDO)
    ):
        return {
            "estado": "error",
            "mensaje": "La carga se interrumpió (el servidor se reinició). El inventario no cambió; vuelve a subir el archivo.",
        }
    out: Dict[str, Any] = {"estado": estado, "mensaje": prev.mensaje_aplicacion}
    if estado == "aplicada" and prev.resultado_aplicacion:
        out.update(prev.resultado_aplicacion)
        out["estado"] = "aplicada"
    return out


def listar_cargas_planilla(db: Session, planilla_id: int) -> Dict[str, Any]:
    cargas = db.scalars(
        select(InventarioCargaExcel)
        .where(InventarioCargaExcel.planilla_id == planilla_id)
        .order_by(InventarioCargaExcel.fecha.desc(), InventarioCargaExcel.id.desc())
        .limit(20)
    ).all()
    return {
        "planilla_id": planilla_id,
        "cargas": [
            {
                "id": c.id,
                "fecha": c.fecha.isoformat() if c.fecha else None,
                "nombre_archivo": c.nombre_archivo,
                "usuario_id": c.usuario_id,
                "usuario_nombre": c.usuario_nombre,
                "diferencias": c.resumen_diff or {},
                "total_equipos": c.total_equipos,
                "bodega": c.bodega,
                "salidas": c.salidas,
                "pendientes": c.pendientes,
                "instaladas": c.instaladas,
                "prestamos": c.prestamos,
                "duracion_ms": c.duracion_ms,
            }
            for c in cargas
        ],
    }
