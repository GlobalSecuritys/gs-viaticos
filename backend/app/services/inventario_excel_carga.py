"""
Servicio genérico por planilla para:
  1. Validación estricta y previsualización de archivos Excel (.xlsx, máx 20 MB).
  2. Persistencia de tokens de previsualización en PostgreSQL (TTL 15 min).
  3. Aplicación atómica con pg_advisory_xact_lock, respaldo automático (últimos 10)
     y reemplazo total del inventario de la planilla.
  4. Reversión de la última carga aplicada.

Reglas clave:
  - Cero locks en memoria (usa pg_advisory_xact_lock).
  - Cero invención de datos: si una columna falta o celda está vacía se deja vacío.
  - Huecos en consecutivo de seriales GSB son NORMALES (nunca son alerta).
  - Excepciones de serial GSB: cable UTP, gabinetes y contactos magnéticos.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import unicodedata
import uuid
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import openpyxl
from fastapi import HTTPException, status
from sqlalchemy import delete, select, text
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
    DIR_HISTORIAL_COMWARE,
    EXCEL_VIVO_COMWARE,
    HOJAS_SINGLE_COMWARE,
    guardar_meta_excel_vivo,
    invalidar_meta_excel_vivo,
    obtener_dir_vivo_planilla,
    obtener_ruta_excel_vivo_objetivo,
)
from app.services.inventario_locks import advisory_lock_planilla, invalidar_caches_planilla

MAX_EXCEL_BYTES = 20 * 1024 * 1024  # 20 MB
PREVIEW_TTL_MINUTOS = 15
MAX_RESPALDOS_POR_PLANILLA = 10

BASE_DATA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data"))
DIR_CARGAS_EXCEL = os.path.join(BASE_DATA_DIR, "cargas_excel")

# Excepciones permitidas sin serial GSB
EXCEPCIONES_SIN_SERIAL = (
    "CABLE UTP",
    "CARRETA DE CABLE",
    "GABINETE",
    "CONTACTO MAGNETICO",
    "CONTACTO MAGNÉTICO",
)

# Colores sólidos conocidos como verde (Salidas en Comware)
_GREENS_RGB = {
    "ADEBB8", "D9EAD3", "C6EFCE", "E2EFDA", "A9D08E", "92D050",
    "B6D7A8", "93C47D", "6AA84F", "CFE2F3",  # nota: CFE2F3 no es verde, no incluir abajo
}
_GREENS_RGB.discard("CFE2F3")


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


def _detectar_color_comware(row_cells: Tuple[Any, ...]) -> Tuple[Optional[str], Optional[str]]:
    """Analiza celdas A..K buscando lila (#9999FF), verde (tema/sólido) o cyan (#E0F7FA).

    Retorna (categoria, hex_normalizado):
      categoria: 'prestamo' | 'salida' | 'cyan' | None
    """
    encontrado_cyan = False
    for c in row_cells[:11]:
        fill = getattr(c, "fill", None)
        if not fill or fill.fill_type != "solid":
            continue
        sc = fill.start_color
        if sc.type == "rgb":
            raw = (sc.rgb or "").upper()
            hex6 = raw[-6:] if len(raw) >= 6 else ""
            if not hex6 or hex6 in ("000000", "FFFFFF"):
                continue
            if hex6 == "9999FF":
                return "prestamo", "#9999FF"
            if hex6 == "E0F7FA":
                encontrado_cyan = True
                continue
            if hex6 in _GREENS_RGB:
                return "salida", f"#{hex6}"
            try:
                r, g, b = int(hex6[0:2], 16), int(hex6[2:4], 16), int(hex6[4:6], 16)
                if g >= 150 and g > r + 15 and g > b + 10:
                    return "salida", f"#{hex6}"
            except ValueError:
                pass
        elif sc.type == "theme":
            # Theme 7 en este libro corresponde al verde accent de salidas (#ADEBB8 con tint ~0.6)
            if sc.theme in (7, 9):
                return "salida", "#ADEBB8"

    if encontrado_cyan:
        return "cyan", "#E0F7FA"
    return None, None


# ═════════════════════════════════════════════════════════════════════════════
# CONFIGURACIÓN DECLARATIVA POR PLANILLA
# ═════════════════════════════════════════════════════════════════════════════

def obtener_config_planilla(planilla: InventarioPlanilla) -> Dict[str, Any]:
    """Retorna la configuración de lectura/escritura Excel específica de cada planilla."""
    nombre_u = _sin_tildes(planilla.nombre).upper()

    if planilla.id == PLANILLA_COMWARE_ID or "COMWARE" in nombre_u:
        return {
            "clave": "comware",
            "tipo": "app_single_sheet",
            "hojas_validas": list(HOJAS_SINGLE_COMWARE),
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
                f"Estructura inválida: falta la hoja obligatoria "
                f"'{cfg['descripcion_hoja_requerida']}'. "
                f"Hojas encontradas en el archivo: {hojas_disp}. "
                f"El formato antiguo de múltiples hojas ya no está permitido para esta planilla."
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

        serial_raw = _limpiar_upper(cell_val(cells, idx_serial))
        id_eq_raw = _limpiar_str(cell_val(cells, idx_id_eq))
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

        color_cat, color_hex = _detectar_color_comware(cells)

        # Clasificación de estado según regla aprobada:
        # 1. Lila #9999FF o OFICINA que empiece por PRESTAMO -> prestamo
        es_prestamo = (
            color_cat == "prestamo"
            or _sin_tildes(ofic_raw).startswith("PRESTAMO")
        )
        if es_prestamo:
            estado = "prestamo"
            etiqueta_color = "#9999FF"
        elif color_cat == "salida":
            tiene_inst = bool(ofic_inst_raw or f_inst_dt)
            estado = "instalado" if tiene_inst else "pendiente"
            etiqueta_color = color_hex or "#ADEBB8"
            if not ofic_raw and not tec_raw and not f_sal_dt:
                adv_salidas_sin_despacho.append({
                    "fila": row_num,
                    "descripcion": desc_raw,
                    "serial": serial_raw or "N/A",
                })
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
    }
    return filas, advertencias, resumen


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
                if not ofic_raw and not tec_raw and not fs_dt:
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


def parsear_archivo_planilla(ruta_archivo: str, planilla: InventarioPlanilla) -> Tuple[List[Dict[str, Any]], Dict[str, Any], Dict[str, Any]]:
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
        if rn.get("estado") != ra.get("estado"):
            cambios_estado.append({
                "serial": rn.get("serial") or "Sin serial",
                "descripcion": rn.get("descripcion"),
                "estado_anterior": ra.get("estado"),
                "estado_nuevo": rn.get("estado"),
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
            "estado": r.get("estado"),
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
# ENDPOINTS DE SERVICIO: PREVISUALIZAR / APLICAR / REVERTIR / HISTORIAL
# ═════════════════════════════════════════════════════════════════════════════

def _limpiar_previews_expiradas(db: Session) -> None:
    corte = datetime.now() - timedelta(hours=1)
    viejas = db.scalars(
        select(InventarioPrevisualizacionExcel).where(InventarioPrevisualizacionExcel.expira_en < corte)
    ).all()
    for p in viejas:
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
    """Valida, parsea y guarda previsualización en BD (TTL 15 min) sin alterar inventario real."""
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

    dir_tmp = os.path.join(DIR_CARGAS_EXCEL, f"planilla_{planilla_id}", "tmp")
    os.makedirs(dir_tmp, exist_ok=True)
    token = uuid.uuid4().hex
    ruta_tmp = os.path.join(dir_tmp, f"{token}_{nombre_limpio}")
    with open(ruta_tmp, "wb") as f:
        f.write(contenido_bytes)

    try:
        filas, advertencias, resumen = parsear_archivo_planilla(ruta_tmp, planilla)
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
            filas_parseadas=filas,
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
            },
            "movimientos_app": movimientos_app,
        }
    except Exception:
        if os.path.exists(ruta_tmp):
            try:
                os.remove(ruta_tmp)
            except OSError:
                pass
        db.rollback()
        raise


def _serializar_registros_backup(db: Session, planilla_id: int) -> List[Dict[str, Any]]:
    regs = db.scalars(
        select(InventarioRegistro).where(InventarioRegistro.planilla_id == planilla_id).order_by(InventarioRegistro.id.asc())
    ).all()
    res = []
    for r in regs:
        res.append({
            "planilla_id": r.planilla_id,
            "hoja": r.hoja,
            "estado": r.estado,
            "fecha": r.fecha.isoformat() if r.fecha else None,
            "numero_orden": r.numero_orden,
            "codigo_barras": r.codigo_barras,
            "descripcion": r.descripcion,
            "cantidad": r.cantidad,
            "id_equipo": r.id_equipo,
            "serial": r.serial,
            "concatenado": r.concatenado,
            "oficina": r.oficina,
            "tecnico": r.tecnico,
            "fecha_despacho": r.fecha_despacho.isoformat() if r.fecha_despacho else None,
            "observacion": r.observacion,
            "numero_orden_despacho": r.numero_orden_despacho,
            "oficina_instalada": r.oficina_instalada,
            "fecha_instalacion": r.fecha_instalacion.isoformat() if r.fecha_instalacion else None,
            "etiqueta_color": r.etiqueta_color,
            "datos_extra": r.datos_extra,
            "creado_en": r.creado_en.isoformat() if r.creado_en else None,
            "actualizado_en": r.actualizado_en.isoformat() if r.actualizado_en else None,
            "creado_por_id": r.creado_por_id,
            "motivo_devolucion": r.motivo_devolucion,
            "motivo_anulacion": r.motivo_anulacion,
            "anulado_en": r.anulado_en.isoformat() if r.anulado_en else None,
            "anulado_por_id": r.anulado_por_id,
        })
    return res


def _parse_iso_date(val: Any) -> Optional[date]:
    if not val:
        return None
    if isinstance(val, date) and not isinstance(val, datetime):
        return val
    try:
        return date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


def _parse_iso_dt(val: Any) -> Optional[datetime]:
    if not val:
        return None
    if isinstance(val, datetime):
        return val
    try:
        return datetime.fromisoformat(str(val))
    except ValueError:
        return None


def _obtener_ruta_destino_excel_planilla(planilla: InventarioPlanilla) -> str:
    if planilla.fuente == "app":
        return obtener_ruta_excel_vivo_objetivo(planilla.id)
    ruta_actual, _ = resolver_ruta_excel(planilla_id=planilla.id, planilla_nombre=planilla.nombre)
    if ruta_actual and os.path.exists(ruta_actual):
        return ruta_actual
    os.makedirs(DIRECTORIOS_DATOS[0], exist_ok=True)
    safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", planilla.nombre).strip("_")
    return os.path.join(DIRECTORIOS_DATOS[0], f"{safe_name}.xlsx")


def _purgar_respaldos_antiguos(db: Session, planilla_id: int, mantener: int = MAX_RESPALDOS_POR_PLANILLA) -> None:
    cargas = db.scalars(
        select(InventarioCargaExcel)
        .where(InventarioCargaExcel.planilla_id == planilla_id)
        .order_by(InventarioCargaExcel.fecha.desc(), InventarioCargaExcel.id.desc())
    ).all()

    for old in cargas[mantener:]:
        for path_attr in (old.ruta_respaldo_excel, old.ruta_archivo_original):
            if path_attr and os.path.exists(path_attr):
                try:
                    os.chmod(path_attr, stat.S_IWRITE | stat.S_IREAD)
                    os.remove(path_attr)
                except OSError:
                    pass
        db.delete(old)


def aplicar_excel_planilla(
    db: Session,
    planilla_id: int,
    token: str,
    usuario_id: int,
    usuario_nombre: str,
) -> Dict[str, Any]:
    """Aplica la vista previa en UNA sola transacción con pg_advisory_xact_lock y respaldo automático."""
    advisory_lock_planilla(db, planilla_id)

    planilla = db.get(InventarioPlanilla, planilla_id)
    if not planilla or not planilla.activa:
        raise HTTPException(status_code=404, detail="Planilla no encontrada o inactiva.")

    prev = db.scalar(
        select(InventarioPrevisualizacionExcel)
        .where(InventarioPrevisualizacionExcel.token == token)
        .with_for_update()
    )
    if not prev or prev.planilla_id != planilla_id:
        raise HTTPException(status_code=404, detail="Token de previsualización no válido para esta planilla.")
    if prev.usado:
        raise HTTPException(status_code=409, detail="Esta vista previa ya fue aplicada anteriormente.")
    if prev.expira_en < datetime.now():
        raise HTTPException(status_code=410, detail="La vista previa expiró (15 minutos). Sube el archivo nuevamente.")
    if not os.path.exists(prev.ruta_archivo_tmp):
        raise HTTPException(status_code=404, detail="El archivo temporal de previsualización ya no está disponible.")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dir_planilla = os.path.join(DIR_CARGAS_EXCEL, f"planilla_{planilla_id}")
    dir_subidos = os.path.join(dir_planilla, "subidos")
    dir_respaldos = os.path.join(dir_planilla, "respaldos")
    os.makedirs(dir_subidos, exist_ok=True)
    os.makedirs(dir_respaldos, exist_ok=True)

    ruta_destino = _obtener_ruta_destino_excel_planilla(planilla)
    os.makedirs(os.path.dirname(ruta_destino), exist_ok=True)

    # 1. Respaldo del estado actual antes de sobrescribir
    ruta_respaldo_excel: Optional[str] = None
    if os.path.exists(ruta_destino):
        ruta_respaldo_excel = os.path.join(dir_respaldos, f"backup_{ts}_{os.path.basename(ruta_destino)}")
        shutil.copy2(ruta_destino, ruta_respaldo_excel)

    respaldo_registros = _serializar_registros_backup(db, planilla_id) if planilla.fuente == "app" else None

    # 2. Guardar copia de solo lectura del archivo subido en historial
    ruta_original_hist = os.path.join(dir_subidos, f"{ts}_{prev.nombre_archivo}")
    shutil.copy2(prev.ruta_archivo_tmp, ruta_original_hist)
    try:
        os.chmod(ruta_original_hist, stat.S_IREAD)
    except OSError:
        pass

    # 3. Reemplazar inventario según el tipo de planilla
    filas = prev.filas_parseadas or []
    resumen = prev.resumen or {}

    if planilla.fuente == "app":
        db.execute(delete(InventarioRegistro).where(InventarioRegistro.planilla_id == planilla_id))
        ahora = datetime.now()
        mappings = []
        for f in filas:
            mappings.append({
                "planilla_id": planilla_id,
                "hoja": f.get("hoja") or "BASE DE DATOS PARA INVENTARIO F",
                "estado": f.get("estado") or "stock",
                "fecha": _parse_iso_date(f.get("fecha")),
                "numero_orden": f.get("numero_orden"),
                "codigo_barras": f.get("codigo_barras"),
                "descripcion": (f.get("descripcion") or "SIN DESCRIPCION")[:255],
                "cantidad": int(f.get("cantidad") or 1),
                "id_equipo": f.get("id_equipo"),
                "serial": f.get("serial"),
                "concatenado": f.get("concatenado"),
                "oficina": f.get("oficina"),
                "tecnico": f.get("tecnico"),
                "fecha_despacho": _parse_iso_date(f.get("fecha_despacho")),
                "observacion": f.get("observacion"),
                "numero_orden_despacho": f.get("numero_orden_despacho"),
                "oficina_instalada": f.get("oficina_instalada"),
                "fecha_instalacion": _parse_iso_date(f.get("fecha_instalacion")),
                "etiqueta_color": f.get("etiqueta_color"),
                "datos_extra": {"fila_excel": f.get("fila_excel")},
                "creado_en": ahora,
                "actualizado_en": ahora,
                "creado_por_id": usuario_id,
            })
        if mappings:
            db.bulk_insert_mappings(InventarioRegistro, mappings)

    # 4. Reemplazar el archivo Excel activo/vivo atómicamente
    tmp_dest = f"{ruta_destino}.tmp.{os.getpid()}"
    shutil.copy2(prev.ruta_archivo_tmp, tmp_dest)
    os.replace(tmp_dest, ruta_destino)

    # 5. Registrar carga en historial + purgar respaldos antiguos (> 10)
    carga = InventarioCargaExcel(
        planilla_id=planilla_id,
        usuario_id=usuario_id,
        usuario_nombre=usuario_nombre,
        fecha=datetime.now(),
        nombre_archivo=prev.nombre_archivo,
        ruta_archivo_original=ruta_original_hist,
        ruta_respaldo_excel=ruta_respaldo_excel,
        respaldo_registros=respaldo_registros,
        resumen_diff=prev.diff,
        advertencias=prev.advertencias,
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

    _purgar_respaldos_antiguos(db, planilla_id, MAX_RESPALDOS_POR_PLANILLA)

    hist = InventarioHistorialMovimiento(
        planilla_id=planilla_id,
        tipo="carga_excel",
        usuario_id=usuario_id,
        fecha=datetime.now(),
        detalle_items={
            "carga_id": carga.id,
            "nombre_archivo": prev.nombre_archivo,
            "resumen": resumen,
            "diff": {
                k: prev.diff.get(k)
                for k in ("nuevos", "eliminados", "cambios_estado", "cambios_datos", "sin_cambios")
                if prev.diff
            },
        },
        resumen_texto=(
            f"Carga Excel '{prev.nombre_archivo}': {resumen.get('total_equipos', 0)} equipos · "
            f"{resumen.get('bodega', 0)} bodega · {resumen.get('salidas', 0)} salidas"
        ),
    )
    db.add(hist)
    db.flush()

    prev.usado = True
    try:
        os.remove(prev.ruta_archivo_tmp)
    except OSError:
        pass

    if planilla.fuente == "app":
        guardar_meta_excel_vivo(planilla_id, (int(hist.id), int(carga.id), len(filas)))

    db.commit()
    invalidar_caches_planilla(planilla_id)

    return {
        "ok": True,
        "carga_id": carga.id,
        "planilla_id": planilla_id,
        "nombre_archivo": prev.nombre_archivo,
        "resumen": resumen,
        "mensaje": (
            f"Excel cargado: {resumen.get('total_equipos', 0)} equipos · "
            f"{resumen.get('bodega', 0)} en bodega · {resumen.get('salidas', 0)} salidas"
        ),
    }


def revertir_ultima_carga(
    db: Session,
    planilla_id: int,
    usuario_id: int,
) -> Dict[str, Any]:
    """Revierte la última carga aplicada de la planilla restaurando su respaldo BD y Excel."""
    advisory_lock_planilla(db, planilla_id)

    planilla = db.get(InventarioPlanilla, planilla_id)
    if not planilla:
        raise HTTPException(status_code=404, detail="Planilla no encontrada.")

    carga = db.scalar(
        select(InventarioCargaExcel)
        .where(
            InventarioCargaExcel.planilla_id == planilla_id,
            InventarioCargaExcel.estado == "aplicada",
        )
        .order_by(InventarioCargaExcel.fecha.desc(), InventarioCargaExcel.id.desc())
        .limit(1)
        .with_for_update()
    )
    if not carga:
        raise HTTPException(
            status_code=404,
            detail="No hay ninguna carga de Excel activa para revertir en esta planilla.",
        )

    if planilla.fuente == "app":
        if carga.respaldo_registros is None:
            raise HTTPException(
                status_code=409,
                detail="Esta carga no conserva respaldo de registros en BD para revertir.",
            )
        db.execute(delete(InventarioRegistro).where(InventarioRegistro.planilla_id == planilla_id))
        mappings = []
        for r in carga.respaldo_registros:
            mappings.append({
                "planilla_id": planilla_id,
                "hoja": r.get("hoja") or "INVENTARIO GENERAL",
                "estado": r.get("estado") or "stock",
                "fecha": _parse_iso_date(r.get("fecha")),
                "numero_orden": r.get("numero_orden"),
                "codigo_barras": r.get("codigo_barras"),
                "descripcion": r.get("descripcion") or "SIN DESCRIPCION",
                "cantidad": int(r.get("cantidad") or 1),
                "id_equipo": r.get("id_equipo"),
                "serial": r.get("serial"),
                "concatenado": r.get("concatenado"),
                "oficina": r.get("oficina"),
                "tecnico": r.get("tecnico"),
                "fecha_despacho": _parse_iso_date(r.get("fecha_despacho")),
                "observacion": r.get("observacion"),
                "numero_orden_despacho": r.get("numero_orden_despacho"),
                "oficina_instalada": r.get("oficina_instalada"),
                "fecha_instalacion": _parse_iso_date(r.get("fecha_instalacion")),
                "etiqueta_color": r.get("etiqueta_color"),
                "datos_extra": r.get("datos_extra") or {},
                "creado_en": _parse_iso_dt(r.get("creado_en")) or datetime.now(),
                "actualizado_en": _parse_iso_dt(r.get("actualizado_en")) or datetime.now(),
                "creado_por_id": r.get("creado_por_id"),
                "motivo_devolucion": r.get("motivo_devolucion"),
                "motivo_anulacion": r.get("motivo_anulacion"),
                "anulado_en": _parse_iso_dt(r.get("anulado_en")),
                "anulado_por_id": r.get("anulado_por_id"),
            })
        if mappings:
            db.bulk_insert_mappings(InventarioRegistro, mappings)

    if carga.ruta_respaldo_excel and os.path.exists(carga.ruta_respaldo_excel):
        ruta_destino = _obtener_ruta_destino_excel_planilla(planilla)
        os.makedirs(os.path.dirname(ruta_destino), exist_ok=True)
        tmp_dest = f"{ruta_destino}.rev.{os.getpid()}"
        shutil.copy2(carga.ruta_respaldo_excel, tmp_dest)
        os.replace(tmp_dest, ruta_destino)

    carga.estado = "revertida"
    carga.revertida_por_id = usuario_id
    carga.revertida_en = datetime.now()

    hist = InventarioHistorialMovimiento(
        planilla_id=planilla_id,
        tipo="reversion_carga",
        usuario_id=usuario_id,
        fecha=datetime.now(),
        detalle_items={"carga_id": carga.id, "nombre_archivo": carga.nombre_archivo},
        resumen_texto=f"Reversión de carga Excel '{carga.nombre_archivo}' (carga #{carga.id})",
    )
    db.add(hist)
    db.commit()
    invalidar_meta_excel_vivo(planilla_id)
    invalidar_caches_planilla(planilla_id)

    return {
        "ok": True,
        "carga_revertida_id": carga.id,
        "nombre_archivo": carga.nombre_archivo,
        "mensaje": f"Se revirtió la carga '{carga.nombre_archivo}' y se restauró el estado anterior.",
    }


def listar_cargas_planilla(db: Session, planilla_id: int) -> Dict[str, Any]:
    cargas = db.scalars(
        select(InventarioCargaExcel)
        .where(InventarioCargaExcel.planilla_id == planilla_id)
        .order_by(InventarioCargaExcel.fecha.desc(), InventarioCargaExcel.id.desc())
        .limit(20)
    ).all()
    tiene_revertible = any(c.estado == "aplicada" for c in cargas)
    return {
        "planilla_id": planilla_id,
        "tiene_revertible": tiene_revertible,
        "cargas": [
            {
                "id": c.id,
                "fecha": c.fecha.isoformat() if c.fecha else None,
                "nombre_archivo": c.nombre_archivo,
                "usuario_id": c.usuario_id,
                "usuario_nombre": c.usuario_nombre,
                "total_equipos": c.total_equipos,
                "bodega": c.bodega,
                "salidas": c.salidas,
                "pendientes": c.pendientes,
                "instaladas": c.instaladas,
                "prestamos": c.prestamos,
                "estado": c.estado,
                "revertida_en": c.revertida_en.isoformat() if c.revertida_en else None,
            }
            for c in cargas
        ],
    }
