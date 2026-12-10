"""
Servicio genérico para el Dashboard independiente por planilla de inventario.

Reglas estrictas:
  - Totalmente aislado por planilla_id (nada se mezcla entre planillas).
  - Funciona para planillas fuente='app' (desde inventario_registros) y
    fuente='excel' (desde su archivo Excel configurado).
  - No inventa datos: si una columna o fecha no existe, se reporta vacía.
  - Los huecos consecutivos en seriales GSB son NORMALES (no son alerta).
  - Excepciones sin serial GSB: cable UTP, gabinetes y contactos magnéticos.
  - Caché en memoria con invalidación inmediata tras movimientos/cargas/reversiones.
"""

from __future__ import annotations

import os
import re
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

import openpyxl
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.inventario import InventarioPlanilla
from app.services.inventario_excel import (
    _limpiar_valor,
    _normalizar_header,
    _normalizar_nombre_hoja,
    resolver_ruta_excel,
)
from app.services.inventario_excel_carga import (
    _es_excepcion_serial,
    parsear_archivo_planilla,
)
from app.services.inventario_locks import registrar_invalidador_cache

DASHBOARD_CACHE_TTL_SEGUNDOS = 60.0
_dashboard_cache: Dict[Tuple[Any, ...], Dict[str, Any]] = {}

_MESES_ES = [
    "", "Ene", "Feb", "Mar", "Abr", "May", "Jun",
    "Jul", "Ago", "Sep", "Oct", "Nov", "Dic",
]


def invalidar_cache_dashboard(planilla_id: int) -> None:
    keys_borrar = [k for k in list(_dashboard_cache.keys()) if k[0] == planilla_id]
    for k in keys_borrar:
        _dashboard_cache.pop(k, None)


registrar_invalidador_cache(invalidar_cache_dashboard)


def _sin_tildes(txt: str) -> str:
    nfkd = unicodedata.normalize("NFKD", txt or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def _norm_upper(txt: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (txt or "")).strip().upper()


def _parse_iso(val: Optional[str]) -> Optional[date]:
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


def _color_por_defecto_planilla(planilla: InventarioPlanilla) -> str:
    if planilla.color_hex:
        return planilla.color_hex
    return {
        1: "#dc2626",
        2: "#2563eb",
        3: "#16a34a",
        4: "#d97706",
        5: "#4f46e5",
    }.get(planilla.orden or 1, "#2563eb")


def _cargar_prestamos_hoja_excel(ruta: str) -> List[Dict[str, Any]]:
    """Lee hoja PRESTAMOS (cantidad agrupada por producto) para planillas que la tienen."""
    if not ruta or not os.path.exists(ruta):
        return []
    wb = openpyxl.load_workbook(ruta, read_only=True, data_only=True)
    try:
        sname = next((s for s in wb.sheetnames if _normalizar_nombre_hoja(s) == "PRESTAMOS"), None)
        if not sname:
            return []
        ws = wb[sname]
        items = []
        for idx, r in enumerate(ws.iter_rows(max_col=6, values_only=True), start=1):
            if idx == 1:
                continue
            desc = _limpiar_valor(r[0] if len(r) > 0 else None)
            cant = _limpiar_valor(r[1] if len(r) > 1 else None)
            if desc and cant:
                try:
                    qty = int(float(cant))
                    if qty > 0:
                        items.append({
                            "id": f"prestamo-{idx}",
                            "fila_excel": idx,
                            "hoja": sname,
                            "descripcion": _norm_upper(desc),
                            "cantidad": qty,
                            "serial": None,
                            "oficina": _limpiar_valor(r[2] if len(r) > 2 else None) or None,
                            "tecnico": None,
                            "fecha_despacho": None,
                            "observacion": None,
                        })
                except ValueError:
                    pass
        return items
    finally:
        wb.close()


def _cargar_filas_canonicas_planilla(db: Session, planilla: InventarioPlanilla) -> Tuple[List[Dict[str, Any]], Dict[str, Any], Optional[str]]:
    """Retorna (filas_normalizadas, metadata_archivo_o_bd, ruta_excel)."""
    if planilla.fuente == "app":
        rows = db.execute(
            text(
                "SELECT id, hoja, estado, fecha, numero_orden, codigo_barras, descripcion, "
                "cantidad, id_equipo, serial, oficina, tecnico, fecha_despacho, "
                "observacion, numero_orden_despacho, oficina_instalada, fecha_instalacion, "
                "etiqueta_color, datos_extra "
                "FROM inventario_registros "
                "WHERE planilla_id = :pid AND anulado_en IS NULL "
                "ORDER BY id ASC"
            ),
            {"pid": planilla.id},
        ).fetchall()
        filas = []
        for r in rows:
            extra = r[18] if isinstance(r[18], dict) else {}
            filas.append({
                "registro_id": r[0],
                "fila_excel": extra.get("fila_excel"),
                "hoja": r[1],
                "estado": r[2],
                "fecha": r[3].isoformat() if r[3] else None,
                "numero_orden": r[4],
                "codigo_barras": r[5],
                "descripcion": r[6],
                "cantidad": int(r[7] or 1),
                "id_equipo": r[8],
                "serial": r[9],
                "oficina": r[10],
                "tecnico": r[11],
                "fecha_despacho": r[12].isoformat() if r[12] else None,
                "observacion": r[13],
                "numero_orden_despacho": r[14],
                "oficina_instalada": r[15],
                "fecha_instalacion": r[16].isoformat() if r[16] else None,
                "etiqueta_color": r[17],
            })
        return filas, {}, None

    ruta, nombre_arch = resolver_ruta_excel(planilla_id=planilla.id, planilla_nombre=planilla.nombre)
    if not ruta or not os.path.exists(ruta):
        return [], {"archivo": None, "mtime": None}, None

    filas, adv_parse, _ = parsear_archivo_planilla(ruta, planilla)
    prest_hoja = _cargar_prestamos_hoja_excel(ruta)
    for ph in prest_hoja:
        filas.append({
            "registro_id": None,
            "fila_excel": ph["fila_excel"],
            "hoja": ph["hoja"],
            "estado": "prestamo",
            "fecha": None,
            "numero_orden": None,
            "codigo_barras": None,
            "descripcion": ph["descripcion"],
            "cantidad": ph["cantidad"],
            "id_equipo": None,
            "serial": None,
            "oficina": ph["oficina"],
            "tecnico": None,
            "fecha_despacho": None,
            "observacion": None,
            "numero_orden_despacho": None,
            "oficina_instalada": None,
            "fecha_instalacion": None,
            "etiqueta_color": None,
        })

    mtime_dt = datetime.fromtimestamp(os.path.getmtime(ruta))
    return filas, {"archivo": nombre_arch, "mtime": mtime_dt, "adv_parse": adv_parse}, ruta


def _obtener_ultima_actualizacion(db: Session, planilla_id: int, meta_archivo: Dict[str, Any]) -> Dict[str, Any]:
    row = db.execute(
        text(
            "SELECT m.fecha, m.tipo, m.resumen_texto, u.nombre "
            "FROM inventario_historial_movimientos m "
            "LEFT JOIN usuarios u ON u.id = m.usuario_id "
            "WHERE m.planilla_id = :pid "
            "ORDER BY m.fecha DESC, m.id DESC LIMIT 1"
        ),
        {"pid": planilla_id},
    ).fetchone()
    if row:
        return {
            "fecha": row[0].isoformat() if row[0] else None,
            "tipo": row[1],
            "resumen": row[2],
            "usuario": row[3] or "Sistema",
        }

    carga = db.execute(
        text(
            "SELECT c.fecha, c.nombre_archivo, COALESCE(c.usuario_nombre, u.nombre) "
            "FROM inventario_cargas_excel c "
            "LEFT JOIN usuarios u ON u.id = c.usuario_id "
            "WHERE c.planilla_id = :pid AND c.estado = 'aplicada' "
            "ORDER BY c.fecha DESC, c.id DESC LIMIT 1"
        ),
        {"pid": planilla_id},
    ).fetchone()
    if carga:
        return {
            "fecha": carga[0].isoformat() if carga[0] else None,
            "tipo": "carga_excel",
            "resumen": f"Carga Excel: {carga[1]}",
            "usuario": carga[2] or "Administrador",
        }

    if meta_archivo.get("mtime"):
        return {
            "fecha": meta_archivo["mtime"].isoformat(),
            "tipo": "archivo_excel",
            "resumen": f"Archivo en servidor: {meta_archivo.get('archivo')}",
            "usuario": "Servidor",
        }

    return {"fecha": None, "tipo": None, "resumen": None, "usuario": None}


def obtener_dashboard_planilla(
    db: Session,
    planilla_id: int,
    desde: Optional[date] = None,
    hasta: Optional[date] = None,
    producto: Optional[str] = None,
    tecnico: Optional[str] = None,
    oficina: Optional[str] = None,
    forzar: bool = False,
) -> Dict[str, Any]:
    """Calcula y retorna todas las métricas, series y alertas del Dashboard de una planilla."""
    planilla = db.get(InventarioPlanilla, planilla_id)
    if not planilla or not planilla.activa:
        raise HTTPException(status_code=404, detail="Planilla no encontrada o inactiva.")

    f_desde = desde.isoformat() if desde else None
    f_hasta = hasta.isoformat() if hasta else None
    f_prod = _sin_tildes(producto).upper().strip() if producto and producto.strip() else None
    f_tec = _sin_tildes(tecnico).upper().strip() if tecnico and tecnico.strip() else None
    f_ofic = _sin_tildes(oficina).upper().strip() if oficina and oficina.strip() else None

    cache_key = (planilla_id, f_desde, f_hasta, f_prod, f_tec, f_ofic)
    now_ts = time.monotonic()
    if not forzar:
        cached = _dashboard_cache.get(cache_key)
        if cached and (now_ts - cached["ts"]) < DASHBOARD_CACHE_TTL_SEGUNDOS:
            return cached["data"]

    filas_todas, meta_arch, _ = _cargar_filas_canonicas_planilla(db, planilla)
    ultima_act = _obtener_ultima_actualizacion(db, planilla_id, meta_arch)

    # Opciones de filtro calculadas sobre todas las filas de la planilla
    set_productos = set()
    set_tecnicos = set()
    set_oficinas = set()
    for r in filas_todas:
        d = _norm_upper(r.get("descripcion"))
        if d:
            set_productos.add(d)
        t = _norm_upper(r.get("tecnico"))
        if t:
            set_tecnicos.add(t)
        o1 = _norm_upper(r.get("oficina"))
        o2 = _norm_upper(r.get("oficina_instalada"))
        if o1 and not _sin_tildes(o1).startswith("PRESTAMO"):
            set_oficinas.add(o1)
        if o2:
            set_oficinas.add(o2)

    # Aplicar filtros uniformemente a TODAS las filas
    filas_filtradas: List[Dict[str, Any]] = []
    for r in filas_todas:
        desc_u = _norm_upper(r.get("descripcion"))
        tec_u = _norm_upper(r.get("tecnico"))
        ofic1_u = _norm_upper(r.get("oficina"))
        ofic2_u = _norm_upper(r.get("oficina_instalada"))

        if f_prod and f_prod not in _sin_tildes(desc_u):
            continue
        if f_tec and f_tec not in _sin_tildes(tec_u):
            continue
        if f_ofic and (f_ofic not in _sin_tildes(ofic1_u) and f_ofic not in _sin_tildes(ofic2_u)):
            continue

        if desde or hasta:
            estado = r.get("estado")
            if estado in ("pendiente", "instalado", "prestamo"):
                ev_dt = _parse_iso(r.get("fecha_despacho")) or _parse_iso(r.get("fecha"))
            else:
                ev_dt = _parse_iso(r.get("fecha"))
            if not ev_dt:
                continue
            if desde and ev_dt < desde:
                continue
            if hasta and ev_dt > hasta:
                continue

        filas_filtradas.append(r)

    # ── Cálculos del Dashboard sobre filas_filtradas ──────────────────────────
    bodega_uds = 0
    salidas_uds = 0
    pendientes_uds = 0
    instaladas_uds = 0
    prestamos_uds = 0

    stock_prod_map: Dict[str, Dict[str, Any]] = {}
    salidas_mes_map: Dict[str, Dict[str, int]] = defaultdict(lambda: {"salidas": 0, "instaladas": 0, "pendientes": 0})
    salidas_sem_map: Dict[str, Dict[str, int]] = defaultdict(lambda: {"salidas": 0, "instaladas": 0, "pendientes": 0})
    tecnicos_map: Dict[str, Dict[str, Any]] = {}
    oficinas_map: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"oficina": "", "total": 0, "instaladas": 0, "pendientes": 0})
    ordenes_map: Dict[str, Dict[str, Any]] = {}
    prestamos_items: List[Dict[str, Any]] = []

    serial_counter: Counter = Counter()
    serial_filas_map: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    alertas_items: List[Dict[str, Any]] = []
    conteo_alertas = {
        "sin_serial_gsb": 0,
        "seriales_duplicados": 0,
        "fechas_invalidas": 0,
        "salidas_sin_despacho": 0,
    }

    hoy = date.today()
    tiene_col_serial = any(r.get("serial") for r in filas_todas)

    for r in filas_filtradas:
        est = r.get("estado") or "stock"
        qty = int(r.get("cantidad") or 1)
        desc = _norm_upper(r.get("descripcion")) or "SIN DESCRIPCIÓN"
        serial = _norm_upper(r.get("serial"))
        tec = _norm_upper(r.get("tecnico"))
        ofic = _norm_upper(r.get("oficina"))
        ofic_inst = _norm_upper(r.get("oficina_instalada"))
        f_compra = _parse_iso(r.get("fecha"))
        f_desp = _parse_iso(r.get("fecha_despacho"))
        orden = (r.get("numero_orden") or "").strip()

        if serial:
            serial_counter[serial] += 1
            serial_filas_map[serial].append(r)

        # Alerta sin serial GSB (solo planillas que manejan serial GSB, excluyendo excepciones)
        if tiene_col_serial and est != "prestamo" and not serial and not _es_excepcion_serial(desc):
            conteo_alertas["sin_serial_gsb"] += 1
            alertas_items.append({
                "tipo": "sin_serial_gsb",
                "severidad": "media",
                "mensaje": f"Equipo sin serial GSB: {desc}",
                "descripcion": desc,
                "serial": None,
                "registro_id": r.get("registro_id"),
                "fila_excel": r.get("fila_excel"),
                "hoja": r.get("hoja"),
            })

        # Alerta salida sin datos de despacho
        if est in ("pendiente", "instalado") and not ofic and not tec and not f_desp:
            conteo_alertas["salidas_sin_despacho"] += 1
            alertas_items.append({
                "tipo": "salidas_sin_despacho",
                "severidad": "media",
                "mensaje": f"Salida marcada sin oficina, técnico ni fecha de despacho ({desc})",
                "descripcion": desc,
                "serial": serial or None,
                "registro_id": r.get("registro_id"),
                "fila_excel": r.get("fila_excel"),
                "hoja": r.get("hoja"),
            })

        # Entradas por orden de compra / factura (todos los ítems con fecha u orden, excl. préstamos hoja aparte)
        if r.get("hoja") != "PRESTAMOS":
            orden_key = orden or "SIN ORDEN / FACTURA"
            if orden_key not in ordenes_map:
                ordenes_map[orden_key] = {
                    "orden": orden_key,
                    "fecha": r.get("fecha"),
                    "unidades": 0,
                    "productos": set(),
                }
            ordenes_map[orden_key]["unidades"] += qty
            ordenes_map[orden_key]["productos"].add(desc)
            if r.get("fecha") and (not ordenes_map[orden_key]["fecha"] or r.get("fecha") > ordenes_map[orden_key]["fecha"]):
                ordenes_map[orden_key]["fecha"] = r.get("fecha")

        # Conteos por estado
        if est == "stock":
            bodega_uds += qty
            if desc not in stock_prod_map:
                stock_prod_map[desc] = {
                    "descripcion": desc,
                    "cantidad": 0,
                    "con_serial": 0,
                    "sin_serial": 0,
                    "pendientes": 0,
                    "instaladas": 0,
                }
            stock_prod_map[desc]["cantidad"] += qty
            if serial:
                stock_prod_map[desc]["con_serial"] += qty
            else:
                stock_prod_map[desc]["sin_serial"] += qty

        elif est in ("pendiente", "instalado"):
            salidas_uds += qty
            if est == "instalado":
                instaladas_uds += qty
            else:
                pendientes_uds += qty

            if desc in stock_prod_map:
                if est == "instalado":
                    stock_prod_map[desc]["instaladas"] += qty
                else:
                    stock_prod_map[desc]["pendientes"] += qty

            # Series temporales por fecha de despacho
            if f_desp:
                mes_key = f_desp.strftime("%Y-%m")
                salidas_mes_map[mes_key]["salidas"] += qty
                if est == "instalado":
                    salidas_mes_map[mes_key]["instaladas"] += qty
                else:
                    salidas_mes_map[mes_key]["pendientes"] += qty

                iso_y, iso_w, _ = f_desp.isocalendar()
                sem_key = f"{iso_y}-W{iso_w:02d}"
                salidas_sem_map[sem_key]["salidas"] += qty
                if est == "instalado":
                    salidas_sem_map[sem_key]["instaladas"] += qty
                else:
                    salidas_sem_map[sem_key]["pendientes"] += qty

            # Top oficinas / sedes
            sede = ofic_inst or ofic or "SIN OFICINA REGISTRADA"
            if _sin_tildes(sede).startswith("PRESTAMO"):
                sede = "PRÉSTAMO"
            om = oficinas_map[sede]
            om["oficina"] = sede
            om["total"] += qty
            if est == "instalado":
                om["instaladas"] += qty
            else:
                om["pendientes"] += qty

            # Equipos en técnicos (solo pendientes)
            if est == "pendiente":
                tec_key = tec or "SIN TÉCNICO ASIGNADO"
                if tec_key not in tecnicos_map:
                    tecnicos_map[tec_key] = {
                        "tecnico": tec_key,
                        "unidades_pendientes": 0,
                        "oficinas": set(),
                        "fecha_mas_antigua": None,
                        "dias_mas_antiguo": 0,
                        "equipos": [],
                    }
                td = tecnicos_map[tec_key]
                td["unidades_pendientes"] += qty
                if ofic:
                    td["oficinas"].add(ofic)
                if f_desp:
                    if not td["fecha_mas_antigua"] or f_desp < td["fecha_mas_antigua"]:
                        td["fecha_mas_antigua"] = f_desp
                td["equipos"].append({
                    "registro_id": r.get("registro_id"),
                    "descripcion": desc,
                    "serial": serial or None,
                    "oficina": ofic or None,
                    "fecha_despacho": r.get("fecha_despacho"),
                })

        elif est == "prestamo":
            prestamos_uds += qty
            prestamos_items.append({
                "id": r.get("registro_id") or r.get("fila_excel"),
                "descripcion": desc,
                "serial": serial or None,
                "oficina": ofic or None,
                "tecnico": tec or None,
                "fecha_despacho": r.get("fecha_despacho"),
                "observacion": r.get("observacion"),
                "cantidad": qty,
            })

    # Alertas por seriales duplicados
    for s, cnt in serial_counter.items():
        if cnt > 1:
            conteo_alertas["seriales_duplicados"] += 1
            regs_dup = serial_filas_map[s]
            primero = regs_dup[0]
            filas_num = [x.get("fila_excel") for x in regs_dup if x.get("fila_excel")]
            alertas_items.append({
                "tipo": "serial_duplicado",
                "severidad": "alta",
                "mensaje": f"Serial GSB '{s}' repetido {cnt} veces ({primero.get('descripcion')})",
                "descripcion": primero.get("descripcion"),
                "serial": s,
                "cantidad_repeticiones": cnt,
                "filas_excel": filas_num,
                "registro_id": primero.get("registro_id"),
                "fila_excel": primero.get("fila_excel"),
                "hoja": primero.get("hoja"),
            })

    # Alertas por fechas inválidas (en parseo de archivos Excel)
    adv_parse = meta_arch.get("adv_parse") or {}
    for fi in adv_parse.get("fechas_invalidas", []):
        conteo_alertas["fechas_invalidas"] += 1
        alertas_items.append({
            "tipo": "fecha_invalida",
            "severidad": "baja",
            "mensaje": f"Fecha inválida '{fi.get('valor')}' en {fi.get('campo')} ({fi.get('descripcion')})",
            "descripcion": fi.get("descripcion"),
            "serial": None,
            "registro_id": None,
            "fila_excel": fi.get("fila"),
            "hoja": fi.get("hoja"),
        })

    # Formatear stock_por_producto (orden descendente)
    stock_por_producto = sorted(
        stock_prod_map.values(),
        key=lambda x: (-x["cantidad"], x["descripcion"]),
    )

    # Formatear series temporales
    por_mes = []
    for k in sorted(salidas_mes_map.keys()):
        y, m = int(k[:4]), int(k[5:7])
        d_m = salidas_mes_map[k]
        por_mes.append({
            "periodo": k,
            "etiqueta": f"{_MESES_ES[m]} {y}",
            "salidas": d_m["salidas"],
            "instaladas": d_m["instaladas"],
            "pendientes": d_m["pendientes"],
        })

    por_semana = []
    for k in sorted(salidas_sem_map.keys()):
        d_s = salidas_sem_map[k]
        por_semana.append({
            "periodo": k,
            "etiqueta": k.replace("-W", " · Sem "),
            "salidas": d_s["salidas"],
            "instaladas": d_s["instaladas"],
            "pendientes": d_s["pendientes"],
        })

    # Equipos en técnicos con indicador > 15 días sin instalar
    equipos_tecnicos = []
    for td in tecnicos_map.values():
        f_ant = td["fecha_mas_antigua"]
        dias = (hoy - f_ant).days if f_ant else 0
        equipos_tecnicos.append({
            "tecnico": td["tecnico"],
            "unidades_pendientes": td["unidades_pendientes"],
            "oficinas": sorted(list(td["oficinas"])),
            "fecha_mas_antigua": f_ant.isoformat() if f_ant else None,
            "dias_sin_instalar": dias,
            "alerta_retraso": bool(f_ant and dias > 15),
            "equipos": td["equipos"][:50],
        })
    equipos_tecnicos.sort(key=lambda x: (-x["unidades_pendientes"], -x["dias_sin_instalar"]))

    # Top 10 oficinas
    salidas_por_oficina = sorted(
        oficinas_map.values(),
        key=lambda x: (-x["total"], x["oficina"]),
    )[:10]

    # Entradas por orden / factura
    entradas_por_orden = []
    for om in ordenes_map.values():
        entradas_por_orden.append({
            "orden": om["orden"],
            "fecha": om["fecha"],
            "unidades": om["unidades"],
            "productos_distintos": len(om["productos"]),
        })
    entradas_por_orden.sort(key=lambda x: ((x["fecha"] or ""), x["unidades"]), reverse=True)

    pct_inst = round((instaladas_uds / salidas_uds) * 100, 1) if salidas_uds > 0 else 0.0
    pct_pend = round((pendientes_uds / salidas_uds) * 100, 1) if salidas_uds > 0 else 0.0

    # Priorizar alertas altas primero
    orden_sev = {"alta": 0, "media": 1, "baja": 2}
    alertas_items.sort(key=lambda a: (orden_sev.get(a.get("severidad"), 9), str(a.get("serial") or "")))

    resultado = {
        "planilla": {
            "id": planilla.id,
            "nombre": planilla.nombre,
            "color_hex": _color_por_defecto_planilla(planilla),
            "fuente": planilla.fuente,
            "excel_sync": bool(getattr(planilla, "excel_sync", planilla.fuente == "app")),
        },
        "filtros_aplicados": {
            "desde": f_desde,
            "hasta": f_hasta,
            "producto": producto,
            "tecnico": tecnico,
            "oficina": oficina,
        },
        "opciones_filtro": {
            "productos": sorted(list(set_productos)),
            "tecnicos": sorted(list(set_tecnicos)),
            "oficinas": sorted(list(set_oficinas)),
        },
        "kpis": {
            "total_equipos": bodega_uds + salidas_uds + prestamos_uds,
            "bodega": bodega_uds,
            "salidas_totales": salidas_uds,
            "pendientes_instalar": pendientes_uds,
            "instaladas": instaladas_uds,
            "prestamos": prestamos_uds,
            "tecnicos_con_equipos": len(equipos_tecnicos),
            "ultima_actualizacion": ultima_act,
        },
        "stock_por_producto": stock_por_producto,
        "salidas_tiempo": {
            "por_mes": por_mes,
            "por_semana": por_semana,
        },
        "estado_salidas": [
            {"estado": "instalado", "label": "Instaladas", "cantidad": instaladas_uds, "porcentaje": pct_inst},
            {"estado": "pendiente", "label": "Pendientes", "cantidad": pendientes_uds, "porcentaje": pct_pend},
        ],
        "equipos_tecnicos": equipos_tecnicos,
        "salidas_por_oficina": salidas_por_oficina,
        "entradas_por_orden": entradas_por_orden[:30],
        "prestamos": {
            "mostrar": prestamos_uds > 0 or len(prestamos_items) > 0,
            "total_unidades": prestamos_uds,
            "items": prestamos_items,
        },
        "alertas": {
            "total": len(alertas_items),
            "resumen": conteo_alertas,
            "items": alertas_items[:200],
        },
        "calculado_en": datetime.now().isoformat(),
    }

    _dashboard_cache[cache_key] = {"ts": now_ts, "data": resultado}
    return resultado
