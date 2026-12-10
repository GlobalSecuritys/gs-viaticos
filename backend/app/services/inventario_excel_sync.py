"""
Servicio de sincronización del Excel vivo para planillas app-managed (Comware y futuras).

Principio:
  La BD es la fuente de verdad. El Excel vivo es un espejo que se regenera
  automáticamente después de cada movimiento (entrada, salida, instalación,
  devolución, anulación, carga, reversión).

Formato soportado en Excel vivo:
  - Formato nuevo (1 sola hoja): "BASE DE DATOS PARA INVENTARIO F" / "...FINAL"
    Columnas A-O con colores preservados:
      * Salidas (pendiente/instalado): relleno verde (#ADEBB8 o etiqueta_color)
      * Préstamos (estado='prestamo'): relleno lila #9999FF
      * Bodega con etiqueta cyan: #E0F7FA
    Fórmula CONCATENADO: =CONCATENATE("GSBCOM","-",G<row>,"-","SN",F<row>)
  - Compatibilidad mientras exista plantilla previa de 31 hojas en disco:
    actualiza "INVENTARIO GENERAL" y "SALIDAS " usando la nueva fórmula CONCATENADO.
"""

import json
import os
import re
import shutil
import logging
import threading
import time
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

import openpyxl
from openpyxl.styles import Font, PatternFill
from sqlalchemy import text

from app.database import SessionLocal

logger = logging.getLogger("inventario.sync")

# ── Rutas ─────────────────────────────────────────────────────────────────────
BASE_DATA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data"))
PLANTILLA_COMWARE_PATH = os.path.join(
    BASE_DATA_DIR, "migracion_inventario", "INVENTARIO GSB_COMWARE  RTC 2026.xlsx"
)
DIR_VIVO_COMWARE = os.path.join(BASE_DATA_DIR, "inventario_vivo", "comware")
EXCEL_VIVO_COMWARE = os.path.join(DIR_VIVO_COMWARE, "INVENTARIO GSB_COMWARE RTC 2026 - ACTUAL.xlsx")
DIR_HISTORIAL_COMWARE = os.path.join(DIR_VIVO_COMWARE, "historial")

MAX_HISTORIAL_BACKUPS = 30
PLANILLA_COMWARE_ID = 2

HOJAS_SINGLE_COMWARE = {
    "BASE DE DATOS PARA INVENTARIO F",
    "BASE DE DATOS PARA INVENTARIO FINAL",
}

# ── Estilos para celdas reconstruidas ─────────────────────────────────────────
FONT_ARIAL_NARROW = Font(name="Arial Narrow", size=11)
FILL_SALIDAS_VERDE = PatternFill(fill_type="solid", start_color="D9EAD3", end_color="D9EAD3")
FILL_SALIDAS_NUEVO = PatternFill(fill_type="solid", start_color="ADEBB8", end_color="ADEBB8")
FILL_PRESTAMO_LILA = PatternFill(fill_type="solid", start_color="9999FF", end_color="9999FF")
FILL_BODEGA_CYAN = PatternFill(fill_type="solid", start_color="E0F7FA", end_color="E0F7FA")
FILL_BLANCO = PatternFill(fill_type="solid", start_color="FFFFFF", end_color="FFFFFF")
FILL_NONE = PatternFill(fill_type=None)

CORREOS_COMWARE = [
    "yuly.gonzalez@comware.com.co",
    "july.melendez@comware.com.co",
    "daniel.correa@comware.com.co",
]

# Estado en memoria por proceso (adicional al chequeo contra BD/disco para multi-worker)
_estado_en_proceso: Dict[int, Dict[str, Any]] = {}


def _normalizar_hoja(h: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (h or "")).strip().upper()


def _fill_desde_hex(hex_color: Optional[str], default_fill: PatternFill) -> PatternFill:
    if not hex_color:
        return default_fill
    clean = str(hex_color).strip().lstrip("#").upper()
    if len(clean) == 8:
        clean = clean[2:]
    if len(clean) == 6 and all(c in "0123456789ABCDEF" for c in clean):
        return PatternFill(fill_type="solid", start_color=clean, end_color=clean)
    return default_fill


def obtener_dir_vivo_planilla(planilla_id: int) -> str:
    if planilla_id == PLANILLA_COMWARE_ID:
        return DIR_VIVO_COMWARE
    return os.path.join(BASE_DATA_DIR, "inventario_vivo", f"planilla_{planilla_id}")


def obtener_ruta_excel_vivo_objetivo(planilla_id: int) -> str:
    if planilla_id == PLANILLA_COMWARE_ID:
        return EXCEL_VIVO_COMWARE
    return os.path.join(obtener_dir_vivo_planilla(planilla_id), f"planilla_{planilla_id}_ACTUAL.xlsx")


def obtener_ruta_excel_vivo(planilla_id: int) -> Optional[str]:
    """Retorna la ruta del Excel vivo si existe en disco para la planilla."""
    ruta = obtener_ruta_excel_vivo_objetivo(planilla_id)
    if os.path.exists(ruta):
        return ruta
    return None


def _ruta_meta_excel_vivo(planilla_id: int) -> str:
    return os.path.join(obtener_dir_vivo_planilla(planilla_id), "excel_vivo.meta.json")


def obtener_huella_bd_planilla(db: Any, planilla_id: int) -> Tuple[int, int, int]:
    """Retorna (max_mov_id, max_carga_id, total_activos) para saber si hubo cambios en BD."""
    row = db.execute(
        text(
            "SELECT "
            "COALESCE((SELECT MAX(id) FROM inventario_historial_movimientos WHERE planilla_id = :pid), 0), "
            "COALESCE((SELECT MAX(id) FROM inventario_cargas_excel WHERE planilla_id = :pid AND estado = 'aplicada'), 0), "
            "COALESCE((SELECT COUNT(*) FROM inventario_registros WHERE planilla_id = :pid AND anulado_en IS NULL), 0)"
        ),
        {"pid": planilla_id},
    ).fetchone()
    if not row:
        return (0, 0, 0)
    return (int(row[0] or 0), int(row[1] or 0), int(row[2] or 0))


def guardar_meta_excel_vivo(planilla_id: int, huella: Tuple[int, int, int]) -> None:
    """Persiste la huella BD correspondiente al Excel vivo actual en disco."""
    meta_path = _ruta_meta_excel_vivo(planilla_id)
    os.makedirs(os.path.dirname(meta_path), exist_ok=True)
    payload = {
        "max_mov_id": huella[0],
        "max_carga_id": huella[1],
        "total_activos": huella[2],
        "generado_en": datetime.now().isoformat(),
    }
    tmp = f"{meta_path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    os.replace(tmp, meta_path)


def invalidar_meta_excel_vivo(planilla_id: int) -> None:
    meta_path = _ruta_meta_excel_vivo(planilla_id)
    if os.path.exists(meta_path):
        try:
            os.remove(meta_path)
        except OSError:
            pass


def _leer_meta_excel_vivo(planilla_id: int) -> Optional[Tuple[int, int, int]]:
    meta_path = _ruta_meta_excel_vivo(planilla_id)
    if not os.path.exists(meta_path):
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return (
            int(data.get("max_mov_id", -1)),
            int(data.get("max_carga_id", -1)),
            int(data.get("total_activos", -1)),
        )
    except Exception:
        return None


def obtener_o_generar_excel_vivo_bajo_demanda(db: Any, planilla_id: int) -> Tuple[str, bool]:
    """Entrega el Excel vivo actual; solo lo regenera si faltan datos o hubo cambios en BD."""
    ruta = obtener_ruta_excel_vivo_objetivo(planilla_id)
    huella_bd = obtener_huella_bd_planilla(db, planilla_id)
    meta_disco = _leer_meta_excel_vivo(planilla_id)

    if os.path.exists(ruta) and meta_disco is not None and meta_disco == huella_bd:
        return (ruta, False)

    _ejecutar_generacion_comware(planilla_id, "descarga_bajo_demanda")
    return (ruta, True)


def _planilla_es_sync(planilla_id: int) -> bool:
    if planilla_id == PLANILLA_COMWARE_ID:
        return True
    db = SessionLocal()
    try:
        row = db.execute(
            text("SELECT fuente, COALESCE(excel_sync, FALSE) FROM inventario_planillas WHERE id = :pid"),
            {"pid": planilla_id},
        ).fetchone()
        if not row:
            return False
        return row[0] == "app" or bool(row[1])
    except Exception:
        return False
    finally:
        db.close()


def obtener_estado_sincronizacion(planilla_id: int) -> Dict[str, Any]:
    """Retorna el estado de sincronización comparando BD y archivo vivo (multi-worker safe)."""
    if not _planilla_es_sync(planilla_id):
        return {
            "planilla_id": planilla_id,
            "estado": "no_aplica",
            "mensaje": "Esta planilla se gestiona desde su archivo Excel.",
        }

    ruta = obtener_ruta_excel_vivo_objetivo(planilla_id)
    existe = os.path.exists(ruta)
    mtime_dt: Optional[datetime] = None
    if existe:
        try:
            mtime_dt = datetime.fromtimestamp(os.path.getmtime(ruta))
        except Exception:
            mtime_dt = None

    total_stock = 0
    total_salidas = 0
    total_prestamos = 0
    ult_bd_dt: Optional[datetime] = None
    ult_tipo = "inicio"

    db = SessionLocal()
    try:
        rows = db.execute(
            text(
                "SELECT estado, COUNT(*) FROM inventario_registros "
                "WHERE planilla_id = :pid AND anulado_en IS NULL GROUP BY estado"
            ),
            {"pid": planilla_id},
        ).fetchall()
        cnts = {r[0]: int(r[1]) for r in rows}
        total_stock = cnts.get("stock", 0)
        total_salidas = cnts.get("pendiente", 0) + cnts.get("instalado", 0)
        total_prestamos = cnts.get("prestamo", 0)

        mov = db.execute(
            text(
                "SELECT fecha, tipo FROM inventario_historial_movimientos "
                "WHERE planilla_id = :pid ORDER BY fecha DESC, id DESC LIMIT 1"
            ),
            {"pid": planilla_id},
        ).fetchone()
        if mov:
            ult_bd_dt = mov[0]
            ult_tipo = mov[1]
    finally:
        db.close()

    local_info = _estado_en_proceso.get(planilla_id, {})
    estado = local_info.get("estado")
    error = local_info.get("error")

    if estado != "sincronizando":
        if not existe:
            estado = "desactualizado"
            error = error or "Archivo Excel vivo aún no generado."
        elif ult_bd_dt and mtime_dt and (ult_bd_dt - mtime_dt).total_seconds() > 3:
            estado = "desactualizado"
        else:
            estado = "sincronizado"

    return {
        "planilla_id": planilla_id,
        "estado": estado,
        "sincronizado_en": mtime_dt.isoformat() if mtime_dt else local_info.get("sincronizado_en"),
        "ultimo_movimiento": ult_tipo or local_info.get("ultimo_movimiento"),
        "error": error,
        "archivo_vivo": os.path.basename(ruta),
        "total_stock": total_stock,
        "total_salidas": total_salidas,
        "total_prestamos": total_prestamos,
    }


def disparar_sincronizacion_excel(planilla_id: int, tipo_movimiento: str = "movimiento") -> None:
    """No-op: el Excel vivo ahora se genera exclusivamente bajo demanda al descargar."""
    return


def regenerar_excel_planilla(planilla_id: int, tipo_movimiento: str = "regeneracion") -> Dict[str, Any]:
    """Ejecuta la regeneración del Excel vivo de forma síncrona (para botón Reintentar / endpoint regenerar)."""
    if not _planilla_es_sync(planilla_id):
        return obtener_estado_sincronizacion(planilla_id)
    return _ejecutar_generacion_comware(planilla_id, tipo_movimiento)


def _worker_sincronizacion(planilla_id: int, tipo_movimiento: str) -> None:
    _estado_en_proceso[planilla_id] = {
        "estado": "sincronizando",
        "error": None,
        "ultimo_movimiento": tipo_movimiento,
    }
    try:
        res = _ejecutar_generacion_comware(planilla_id, tipo_movimiento)
        _estado_en_proceso[planilla_id] = {
            "estado": "sincronizado",
            "error": None,
            "ultimo_movimiento": tipo_movimiento,
            "sincronizado_en": res.get("sincronizado_en"),
        }
    except Exception as e:
        logger.exception(f"[ExcelSync] Error al generar Excel vivo planilla {planilla_id}: {e}")
        _estado_en_proceso[planilla_id] = {
            "estado": "desactualizado",
            "error": str(e),
            "ultimo_movimiento": tipo_movimiento,
        }


def _rotar_historial(dir_historial: str, max_backups: int = MAX_HISTORIAL_BACKUPS) -> None:
    """Conserva solo los últimos N respaldos en la carpeta de historial."""
    try:
        archivos = []
        for f in os.listdir(dir_historial):
            if f.endswith(".xlsx"):
                ruta = os.path.join(dir_historial, f)
                archivos.append((os.path.getmtime(ruta), ruta))
        archivos.sort(key=lambda x: x[0], reverse=True)
        for _, ruta in archivos[max_backups:]:
            try:
                os.remove(ruta)
            except Exception:
                pass
    except Exception as e:
        logger.warning(f"[ExcelSync] Advertencia al rotar historial: {e}")


def _formatear_celda_fecha(cell, valor) -> None:
    if valor:
        cell.value = (
            datetime.combine(valor, datetime.min.time())
            if isinstance(valor, date) and not isinstance(valor, datetime)
            else valor
        )
        cell.number_format = "d/m/yyyy"
    else:
        cell.value = None


def _escribir_hoja_unica_comware(wb: openpyxl.Workbook, nombre_hoja: str, registros: List[Any]) -> None:
    """Reconstruye la hoja única 'BASE DE DATOS PARA INVENTARIO F' con columnas A-O y colores."""
    ws = wb[nombre_hoja]
    if ws.max_row > 1:
        ws.delete_rows(2, ws.max_row - 1)

    for idx, row in enumerate(registros, start=2):
        (
            estado, hoja, etiqueta_color, f_fecha, f_orden, f_cod, f_desc, f_cant,
            f_eq, f_sn, _, f_ofic, f_tec, f_desp, f_obs, f_ord_desp, f_ofic_inst, f_fecha_inst
        ) = row

        _formatear_celda_fecha(ws.cell(idx, 1), f_fecha)
        ws.cell(idx, 2, f_orden or "")
        ws.cell(idx, 3, f_cod or "N/A")
        ws.cell(idx, 4, f_desc or "")
        ws.cell(idx, 5, f_cant or 1)
        ws.cell(idx, 6, f_eq or "N/A")
        ws.cell(idx, 7, f_sn or "N/A")
        ws.cell(idx, 8, f'=CONCATENATE("GSBCOM","-",G{idx},"-","SN",F{idx})')
        ws.cell(idx, 9, f_ofic or "")
        ws.cell(idx, 10, f_tec or "")
        _formatear_celda_fecha(ws.cell(idx, 11), f_desp)
        ws.cell(idx, 12, f_obs or ("UT-GBSCOM" if estado in ("pendiente", "instalado") else ""))
        ws.cell(idx, 13, f_ord_desp or "")
        ws.cell(idx, 14, f_ofic_inst or "")
        _formatear_celda_fecha(ws.cell(idx, 15), f_fecha_inst)

        if estado == "prestamo":
            row_fill = _fill_desde_hex(etiqueta_color, FILL_PRESTAMO_LILA)
        elif estado in ("pendiente", "instalado"):
            row_fill = _fill_desde_hex(etiqueta_color, FILL_SALIDAS_NUEVO)
        elif etiqueta_color:
            row_fill = _fill_desde_hex(etiqueta_color, FILL_BODEGA_CYAN)
        else:
            row_fill = FILL_NONE

        for col_idx in range(1, 16):
            cell = ws.cell(idx, col_idx)
            cell.font = FONT_ARIAL_NARROW
            if col_idx <= 11:
                cell.fill = row_fill
            else:
                cell.fill = FILL_NONE


def _escribir_hojas_clasicas_comware(wb: openpyxl.Workbook, registros: List[Any]) -> None:
    """Compatibilidad con plantilla clásica de múltiples hojas antes de la primera carga única."""
    filas_general = [r for r in registros if r[0] == "stock"]
    filas_salidas = [r for r in registros if r[0] in ("pendiente", "instalado", "prestamo")]

    if "INVENTARIO GENERAL" in wb.sheetnames:
        ws_gen = wb["INVENTARIO GENERAL"]
        if ws_gen.max_row > 1:
            ws_gen.delete_rows(2, ws_gen.max_row - 1)

        for idx, row in enumerate(filas_general, start=2):
            (_, _, _, f_fecha, f_orden, f_cod, f_desc, f_cant, f_eq, f_sn, _, f_ofic, f_tec, f_desp, *_) = row
            _formatear_celda_fecha(ws_gen.cell(idx, 1), f_fecha)
            ws_gen.cell(idx, 2, f_orden or "")
            ws_gen.cell(idx, 3, f_cod or "N/A")
            ws_gen.cell(idx, 4, f_desc or "")
            ws_gen.cell(idx, 5, f_cant or 1)
            ws_gen.cell(idx, 6, f_eq or "N/A")
            ws_gen.cell(idx, 7, f_sn or "N/A")
            ws_gen.cell(idx, 8, f'=CONCATENATE("GSBCOM","-",G{idx},"-","SN",F{idx})')
            ws_gen.cell(idx, 9, f_ofic or "")
            ws_gen.cell(idx, 10, f_tec or "")
            _formatear_celda_fecha(ws_gen.cell(idx, 11), f_desp)
            for col_idx in range(1, 12):
                ws_gen.cell(idx, col_idx).font = FONT_ARIAL_NARROW

    salidas_sheet_name = next((s for s in wb.sheetnames if _normalizar_hoja(s) == "SALIDAS"), None)
    if salidas_sheet_name:
        ws_sal = wb[salidas_sheet_name]
        if ws_sal.max_row > 1:
            ws_sal.delete_rows(2, ws_sal.max_row - 1)

        fila_actual = 2
        for row in filas_salidas:
            (
                estado, _, etiqueta_color, f_fecha_c, f_fact, f_cod, f_desc, f_cant,
                f_eq, f_sn, _, f_ofic, f_tec, f_desp, f_obs, f_num_orden, f_ofic_inst, f_fecha_inst
            ) = row
            _formatear_celda_fecha(ws_sal.cell(fila_actual, 1), f_fecha_c)
            ws_sal.cell(fila_actual, 2, f_fact or "")
            ws_sal.cell(fila_actual, 3, f_cod or "N/A")
            ws_sal.cell(fila_actual, 4, f_desc or "")
            ws_sal.cell(fila_actual, 5, f_cant or 1)
            ws_sal.cell(fila_actual, 6, f_eq or "N/A")
            ws_sal.cell(fila_actual, 7, f_sn or "N/A")
            ws_sal.cell(fila_actual, 8, f'=CONCATENATE("GSBCOM","-",G{fila_actual},"-","SN",F{fila_actual})')
            ws_sal.cell(fila_actual, 9, f_ofic or "")
            ws_sal.cell(fila_actual, 10, f_tec or "")
            _formatear_celda_fecha(ws_sal.cell(fila_actual, 11), f_desp)
            ws_sal.cell(fila_actual, 12, f_obs or "UT-GBSCOM")
            ws_sal.cell(fila_actual, 13, f_num_orden or "")
            ws_sal.cell(fila_actual, 14, f_ofic_inst or "")
            _formatear_celda_fecha(ws_sal.cell(fila_actual, 15), f_fecha_inst)

            fill_use = FILL_PRESTAMO_LILA if estado == "prestamo" else FILL_SALIDAS_VERDE
            for col_idx in range(1, 16):
                cell = ws_sal.cell(fila_actual, col_idx)
                cell.font = FONT_ARIAL_NARROW
                cell.fill = fill_use if col_idx <= 11 else FILL_BLANCO
            fila_actual += 1

        fila_actual += 1
        for correo in CORREOS_COMWARE:
            c = ws_sal.cell(fila_actual, 4, correo)
            c.font = FONT_ARIAL_NARROW
            fila_actual += 1


def _crear_workbook_single_desde_cero() -> openpyxl.Workbook:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "BASE DE DATOS PARA INVENTARIO F"
    headers = [
        "FECHA", "DOCUMENTO", "CODIGO DE \nBARRAS", "DESCRIPCIÓN", "CANTIDAD ",
        "ID. EQUIPO", "SERIALES GSB", "CONCATENADO", "OFICINA", "TECNICO",
        "FECHA DE SALIDA", "OBSERVACION", "NUMERO DE ORDEN",
        "OFICINA INSTALADA", "FECHA DE INSTALACION",
    ]
    for col_idx, h in enumerate(headers, start=1):
        c = ws.cell(1, col_idx, h)
        c.font = Font(name="Arial Narrow", size=11, bold=True)
    return wb


def _ejecutar_generacion_comware(planilla_id: int, tipo_movimiento: str) -> Dict[str, Any]:
    """Genera atómicamente el Excel vivo usando advisory lock en PostgreSQL (multi-worker safe)."""
    dir_vivo = obtener_dir_vivo_planilla(planilla_id)
    dir_hist = os.path.join(dir_vivo, "historial")
    ruta_vivo = obtener_ruta_excel_vivo_objetivo(planilla_id)
    os.makedirs(dir_vivo, exist_ok=True)
    os.makedirs(dir_hist, exist_ok=True)

    db = SessionLocal()
    try:
        # Lock dedicado al Excel vivo de esta planilla (distinto del offset de BD para no bloquear lecturas)
        db.execute(text("SELECT pg_advisory_lock(:key)"), {"key": 820_000 + int(planilla_id)})

        registros = db.execute(
            text(
                "SELECT estado, hoja, etiqueta_color, fecha, numero_orden, codigo_barras, "
                "descripcion, cantidad, id_equipo, serial, concatenado, oficina, tecnico, "
                "fecha_despacho, observacion, numero_orden_despacho, oficina_instalada, fecha_instalacion "
                "FROM inventario_registros "
                "WHERE planilla_id = :pid AND anulado_en IS NULL "
                "ORDER BY id ASC"
            ),
            {"pid": planilla_id},
        ).fetchall()

        base_path = None
        if os.path.exists(ruta_vivo):
            base_path = ruta_vivo
        elif planilla_id == PLANILLA_COMWARE_ID and os.path.exists(PLANTILLA_COMWARE_PATH):
            base_path = PLANTILLA_COMWARE_PATH

        usa_single_sheet = any(_normalizar_hoja(r[1]) in HOJAS_SINGLE_COMWARE for r in registros)
        if base_path:
            wb = openpyxl.load_workbook(base_path, data_only=False)
            single_name = next((s for s in wb.sheetnames if _normalizar_hoja(s) in HOJAS_SINGLE_COMWARE), None)
            if single_name:
                _escribir_hoja_unica_comware(wb, single_name, registros)
            elif usa_single_sheet:
                wb.close()
                wb = _crear_workbook_single_desde_cero()
                _escribir_hoja_unica_comware(wb, "BASE DE DATOS PARA INVENTARIO F", registros)
            else:
                _escribir_hojas_clasicas_comware(wb, registros)
        else:
            wb = _crear_workbook_single_desde_cero()
            _escribir_hoja_unica_comware(wb, "BASE DE DATOS PARA INVENTARIO F", registros)

        pid = os.getpid()
        tid = threading.get_ident()
        tmp_path = os.path.join(dir_vivo, f"INVENTARIO_ACTUAL.tmp.{pid}.{tid}.xlsx")
        wb.save(tmp_path)
        wb.close()

        # Validación rápida con read_only=True
        wb_val = openpyxl.load_workbook(tmp_path, data_only=True, read_only=True)
        try:
            if not wb_val.sheetnames:
                raise ValueError("Archivo generado sin hojas.")
        finally:
            wb_val.close()

        # Respaldar archivo vivo previo en historial (conservar últimos 30)
        ahora_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        if os.path.exists(ruta_vivo):
            respaldo_path = os.path.join(dir_hist, f"{ahora_str}_{tipo_movimiento}.xlsx")
            try:
                shutil.copy2(ruta_vivo, respaldo_path)
                _rotar_historial(dir_hist, MAX_HISTORIAL_BACKUPS)
            except Exception as e:
                logger.warning(f"[ExcelSync] No se pudo crear respaldo en historial: {e}")

        reemplazado = False
        for intento in range(1, 4):
            try:
                os.replace(tmp_path, ruta_vivo)
                reemplazado = True
                break
            except PermissionError as pe:
                logger.warning(f"[ExcelSync] Intento {intento}/3 bloqueado ({pe})")
                time.sleep(0.4)

        if not reemplazado:
            raise PermissionError(
                "El archivo Excel vivo está bloqueado por otro proceso. Cierra Excel e intenta regenerar."
            )

        huella_actual = obtener_huella_bd_planilla(db, planilla_id)
        guardar_meta_excel_vivo(planilla_id, huella_actual)

        logger.info(
            f"[ExcelSync] Planilla {planilla_id} sincronizada: {len(registros)} filas ({tipo_movimiento})."
        )
        return obtener_estado_sincronizacion(planilla_id)
    finally:
        try:
            db.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": 820_000 + int(planilla_id)})
        except Exception:
            pass
        db.close()
