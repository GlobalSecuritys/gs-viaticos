"""
Servicio genérico para el Dashboard independiente por planilla de inventario.

Cómo calcula:
  - Todo se agrega en PostgreSQL sobre una tabla temporal por petición (dash_all /
    dash), así viajan solo los resultados (~100 KB) y no las ~10.000 filas.
      · Planillas fuente='app' (Comware): la tabla temporal se llena con
        INSERT ... SELECT desde inventario_registros, sin pasar por Python ni
        leer archivos (ni el Excel vivo).
      · Planillas fuente='excel': su única fuente de datos es el archivo Excel
        configurado; se parsea y sus filas se suben una vez a la misma tabla
        temporal, para usar exactamente los mismos cálculos.
  - Cada bloque (filtros, KPIs, stock, salidas en el tiempo, técnicos, oficinas,
    entradas, préstamos, alertas) es UNA consulta independiente: si uno falla, el
    resto se entrega y ese bloque queda en `errores` (detalle en el log).
  - Nulos: fechas, textos y cantidades vacíos nunca rompen el cálculo; los
    registros sin fecha se excluyen de las series de tiempo y se cuentan aparte
    en la alerta "salidas_sin_fecha".
  - Totalmente aislado por planilla_id. No inventa datos.
  - Los huecos consecutivos en seriales GSB son NORMALES (no son alerta).
  - Excepciones sin serial GSB: cable UTP, gabinetes y contactos magnéticos.
  - Caché en memoria (60 s) invalidada tras movimientos y cargas de Excel.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import unicodedata
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

import openpyxl
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.inventario import InventarioPlanilla
from app.services.inventario_excel import (
    _limpiar_valor,
    _normalizar_nombre_hoja,
    resolver_ruta_excel,
)
from app.services.inventario_excel_carga import parsear_archivo_planilla
from app.services.inventario_locks import registrar_invalidador_cache
from app.services.hora_bogota import ahora_bogota, fmt_bogota

logger = logging.getLogger("inventario.dashboard")
if not logger.handlers:
    # La app no configura logging: sin esto los avisos no llegan a los logs de Render.
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(_h)
    logger.setLevel(logging.INFO)
    logger.propagate = False

DASHBOARD_CACHE_TTL_SEGUNDOS = 60.0
_dashboard_cache: Dict[Tuple[Any, ...], Dict[str, Any]] = {}

MENSAJE_BLOQUE_FALLIDO = "No se pudo calcular esta sección."

_MESES_ES = [
    "", "Ene", "Feb", "Mar", "Abr", "May", "Jun",
    "Jul", "Ago", "Sep", "Oct", "Nov", "Dic",
]

_SIN_DESC = "SIN DESCRIPCIÓN"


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


def info_planilla(planilla: InventarioPlanilla) -> Dict[str, Any]:
    """Datos básicos (nombre y color) para el encabezado, independientes del cálculo."""
    return {
        "id": planilla.id,
        "nombre": planilla.nombre,
        "color_hex": _color_por_defecto_planilla(planilla),
        "fuente": planilla.fuente,
        "excel_sync": bool(getattr(planilla, "excel_sync", planilla.fuente == "app")),
    }


def obtener_info_planilla(db: Session, planilla_id: int) -> Dict[str, Any]:
    planilla = db.get(InventarioPlanilla, planilla_id)
    if not planilla or not planilla.activa:
        raise HTTPException(status_code=404, detail="Planilla no encontrada o inactiva.")
    return info_planilla(planilla)


# ═════════════════════════════════════════════════════════════════════════════
# FUENTE DE FILAS PARA PLANILLAS BASADAS EN ARCHIVO EXCEL
# ═════════════════════════════════════════════════════════════════════════════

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
                except ValueError:
                    continue
                if qty > 0:
                    items.append({
                        "fila_excel": idx,
                        "hoja": sname,
                        "estado": "prestamo",
                        "descripcion": desc,
                        "cantidad": qty,
                        "oficina": _limpiar_valor(r[2] if len(r) > 2 else None) or None,
                    })
        return items
    finally:
        wb.close()


def _filas_desde_archivo(planilla: InventarioPlanilla) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    ruta, nombre_arch = resolver_ruta_excel(planilla_id=planilla.id, planilla_nombre=planilla.nombre)
    if not ruta or not os.path.exists(ruta):
        raise HTTPException(
            status_code=404,
            detail=f"No se encontró el archivo Excel de la planilla '{planilla.nombre}' en el servidor.",
        )
    filas, adv_parse, _ = parsear_archivo_planilla(ruta, planilla)
    filas = list(filas) + _cargar_prestamos_hoja_excel(ruta)
    mtime_dt = datetime.fromtimestamp(os.path.getmtime(ruta))
    return filas, {"archivo": nombre_arch, "mtime": mtime_dt, "adv_parse": adv_parse}


# ═════════════════════════════════════════════════════════════════════════════
# TABLA TEMPORAL BASE
# ═════════════════════════════════════════════════════════════════════════════

def _n(expr: str) -> str:
    """Texto normalizado en SQL: espacios colapsados, mayúsculas, vacío -> NULL."""
    return f"NULLIF(upper(regexp_replace(btrim({expr}), '\\s+', ' ', 'g')), '')"


def _u(expr: str) -> str:
    """Quita tildes (el texto ya viene en mayúsculas)."""
    return f"translate({expr}, 'ÁÉÍÓÚÜÑÀÈÌÒÙ', 'AEIOUUNAEIOU')"


def _fecha_txt(expr: str) -> str:
    return f"(CASE WHEN {expr} ~ '^\\d{{4}}-\\d{{2}}-\\d{{2}}' THEN left({expr}, 10)::date END)"


_SQL_CREAR_DASH_ALL = """
CREATE TEMP TABLE dash_all (
    ord bigint, registro_id bigint, fila_excel int, hoja text, est text, qty int,
    desc_u text, serial text, tec text, ofic text, ofic_inst text,
    fecha date, f_desp date, orden text, observacion text
) ON COMMIT DROP
"""

_SQL_LLENAR_DESDE_BD = f"""
INSERT INTO dash_all
SELECT r.id, r.id,
       CASE WHEN (r.datos_extra->>'fila_excel') ~ '^\\d+$' THEN (r.datos_extra->>'fila_excel')::int END,
       r.hoja,
       COALESCE(NULLIF(btrim(r.estado), ''), 'stock'),
       COALESCE(NULLIF(r.cantidad, 0), 1),
       {_n('r.descripcion')}, {_n('r.serial')}, {_n('r.tecnico')}, {_n('r.oficina')},
       {_n('r.oficina_instalada')},
       r.fecha, r.fecha_despacho, NULLIF(btrim(r.numero_orden), ''), r.observacion
FROM inventario_registros r
WHERE r.planilla_id = :pid AND r.anulado_en IS NULL
"""

_SQL_LLENAR_DESDE_JSON = f"""
INSERT INTO dash_all
SELECT x.n, NULL, x.fila_excel, x.hoja,
       COALESCE(NULLIF(btrim(x.estado), ''), 'stock'),
       COALESCE(NULLIF(x.cantidad, 0), 1),
       {_n('x.descripcion')}, {_n('x.serial')}, {_n('x.tecnico')}, {_n('x.oficina')},
       {_n('x.oficina_instalada')},
       {_fecha_txt('x.fecha')}, {_fecha_txt('x.fecha_despacho')},
       NULLIF(btrim(x.numero_orden), ''), x.observacion
FROM jsonb_to_recordset(CAST(:filas AS jsonb)) AS x(
    n bigint, fila_excel int, hoja text, estado text, cantidad int, descripcion text,
    serial text, tecnico text, oficina text, oficina_instalada text, fecha text,
    fecha_despacho text, numero_orden text, observacion text
)
"""

_CAMPOS_JSON = (
    "fila_excel", "hoja", "estado", "cantidad", "descripcion", "serial", "tecnico",
    "oficina", "oficina_instalada", "fecha", "fecha_despacho", "numero_orden", "observacion",
)


def _filas_a_json(filas: List[Dict[str, Any]]) -> str:
    compactas = []
    for i, f in enumerate(filas, start=1):
        fila: Dict[str, Any] = {"n": i}
        for k in _CAMPOS_JSON:
            v = f.get(k)
            if v is None or v == "":
                continue
            if k in ("fila_excel", "cantidad"):
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    continue
            elif isinstance(v, (date, datetime)):
                v = v.isoformat()
            else:
                v = str(v)
            fila[k] = v
        compactas.append(fila)
    return json.dumps(compactas, ensure_ascii=False)


def _sql_tabla_filtrada(
    f_prod: Optional[str],
    f_tec: Optional[str],
    f_ofic: Optional[str],
    desde: Optional[date],
    hasta: Optional[date],
) -> Tuple[str, Dict[str, Any]]:
    conds: List[str] = []
    params: Dict[str, Any] = {}
    desc_sin = _u("COALESCE(desc_u, '')")
    tec_sin = _u("COALESCE(tec, '')")
    ofic_sin = _u("COALESCE(ofic, '')")
    ofic_inst_sin = _u("COALESCE(ofic_inst, '')")
    if f_prod:
        conds.append(f"strpos({desc_sin}, :f_prod) > 0")
        params["f_prod"] = f_prod
    if f_tec:
        conds.append(f"strpos({tec_sin}, :f_tec) > 0")
        params["f_tec"] = f_tec
    if f_ofic:
        conds.append(f"(strpos({ofic_sin}, :f_ofic) > 0 OR strpos({ofic_inst_sin}, :f_ofic) > 0)")
        params["f_ofic"] = f_ofic
    if desde or hasta:
        ev = "(CASE WHEN est IN ('pendiente', 'instalado', 'prestamo') THEN COALESCE(f_desp, fecha) ELSE fecha END)"
        conds.append(f"{ev} IS NOT NULL")
        if desde:
            conds.append(f"{ev} >= :desde")
            params["desde"] = desde
        if hasta:
            conds.append(f"{ev} <= :hasta")
            params["hasta"] = hasta
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    return f"CREATE TEMP TABLE dash ON COMMIT DROP AS SELECT * FROM dash_all{where}", params


def _preparar_base(
    db: Session,
    planilla_id: int,
    es_app: bool,
    filas_json: Optional[str],
    sql_filtro: str,
    params_filtro: Dict[str, Any],
) -> None:
    """Crea dash_all (todas las filas) y dash (filtradas) en UN solo envío a la BD."""
    partes = [_SQL_CREAR_DASH_ALL]
    params: Dict[str, Any] = dict(params_filtro)
    if es_app:
        partes.append(_SQL_LLENAR_DESDE_BD)
        params["pid"] = planilla_id
    elif filas_json:
        partes.append(_SQL_LLENAR_DESDE_JSON)
        params["filas"] = filas_json
    partes.append(sql_filtro)
    db.execute(text(";\n".join(partes)), params)


# ═════════════════════════════════════════════════════════════════════════════
# BLOQUES (cada uno independiente)
# ═════════════════════════════════════════════════════════════════════════════

def _q(db: Session, sql: str, params: Optional[Dict[str, Any]] = None) -> List[Any]:
    return db.execute(text(sql), params or {}).fetchall()


def _bloque_filtros(db: Session) -> Dict[str, List[str]]:
    r = _q(
        db,
        "SELECT "
        "(SELECT COALESCE(array_agg(DISTINCT desc_u ORDER BY desc_u), '{}') FROM dash_all WHERE desc_u IS NOT NULL), "
        "(SELECT COALESCE(array_agg(DISTINCT tec ORDER BY tec), '{}') FROM dash_all WHERE tec IS NOT NULL), "
        "(SELECT COALESCE(array_agg(DISTINCT o ORDER BY o), '{}') FROM ("
        f"SELECT ofic AS o FROM dash_all WHERE ofic IS NOT NULL AND {_u('ofic')} NOT LIKE 'PRESTAMO%' "
        "UNION SELECT ofic_inst FROM dash_all WHERE ofic_inst IS NOT NULL) t)",
    )[0]
    return {"productos": list(r[0] or []), "tecnicos": list(r[1] or []), "oficinas": list(r[2] or [])}


def _bloque_kpis(db: Session) -> Dict[str, int]:
    r = _q(
        db,
        "SELECT "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'stock'), 0), "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'pendiente'), 0), "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'instalado'), 0), "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'prestamo'), 0), "
        "COUNT(DISTINCT COALESCE(tec, 'SIN TÉCNICO ASIGNADO')) FILTER (WHERE est = 'pendiente') "
        "FROM dash",
    )[0]
    bodega, pend, inst, prest, n_tec = (int(v or 0) for v in r)
    return {
        "total_equipos": bodega + pend + inst + prest,
        "bodega": bodega,
        "salidas_totales": pend + inst,
        "pendientes_instalar": pend,
        "instaladas": inst,
        "prestamos": prest,
        "tecnicos_con_equipos": n_tec,
    }


def _bloque_stock(db: Session) -> List[Dict[str, Any]]:
    rows = _q(
        db,
        f"SELECT COALESCE(desc_u, '{_SIN_DESC}') d, "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'stock'), 0), "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'stock' AND serial IS NOT NULL), 0), "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'stock' AND serial IS NULL), 0), "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'pendiente'), 0), "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'instalado'), 0) "
        "FROM dash GROUP BY 1 HAVING COALESCE(SUM(qty) FILTER (WHERE est = 'stock'), 0) > 0 "
        "ORDER BY 2 DESC, 1",
    )
    return [
        {"descripcion": d, "cantidad": int(c), "con_serial": int(cs), "sin_serial": int(ss),
         "pendientes": int(p), "instaladas": int(i)}
        for d, c, cs, ss, p, i in rows
    ]


def _bloque_salidas_tiempo(db: Session) -> Dict[str, Any]:
    rows = _q(
        db,
        "WITH s AS (SELECT * FROM dash WHERE est IN ('pendiente', 'instalado')) "
        "SELECT g, k, COALESCE(SUM(qty), 0), "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'instalado'), 0), "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'pendiente'), 0) FROM ("
        "  SELECT 'm' g, to_char(f_desp, 'YYYY-MM') k, est, qty FROM s WHERE f_desp IS NOT NULL "
        "  UNION ALL SELECT 'w', to_char(f_desp, 'IYYY-\"W\"IW'), est, qty FROM s WHERE f_desp IS NOT NULL "
        "  UNION ALL SELECT 'x', NULL, est, qty FROM s WHERE f_desp IS NULL"
        ") t GROUP BY g, k ORDER BY g, k",
    )
    por_mes: List[Dict[str, Any]] = []
    por_semana: List[Dict[str, Any]] = []
    sin_fecha = 0
    for g, k, sal, inst, pend in rows:
        if g == "x":
            sin_fecha = int(sal or 0)
        elif g == "m":
            y, m = int(k[:4]), int(k[5:7])
            por_mes.append({"periodo": k, "etiqueta": f"{_MESES_ES[m]} {y}",
                            "salidas": int(sal), "instaladas": int(inst), "pendientes": int(pend)})
        else:
            por_semana.append({"periodo": k, "etiqueta": k.replace("-W", " · Sem "),
                               "salidas": int(sal), "instaladas": int(inst), "pendientes": int(pend)})
    # Los registros sin fecha de salida no entran en las series: se informan aparte
    return {"por_mes": por_mes, "por_semana": por_semana, "salidas_sin_fecha": sin_fecha}


def _bloque_tecnicos(db: Session) -> List[Dict[str, Any]]:
    rows = _q(
        db,
        f"""
        WITH p AS (
            SELECT *, COALESCE(tec, 'SIN TÉCNICO ASIGNADO') tk,
                   row_number() OVER (PARTITION BY COALESCE(tec, 'SIN TÉCNICO ASIGNADO') ORDER BY ord) rn
            FROM dash WHERE est = 'pendiente'
        )
        SELECT tk, SUM(qty),
               COALESCE(array_agg(DISTINCT ofic) FILTER (WHERE ofic IS NOT NULL), '{{}}'),
               MIN(f_desp),
               COALESCE(SUM(qty) FILTER (WHERE f_desp IS NULL), 0),
               COALESCE(json_agg(json_build_object(
                   'registro_id', registro_id, 'descripcion', COALESCE(desc_u, '{_SIN_DESC}'),
                   'serial', serial, 'oficina', ofic, 'fecha_despacho', f_desp
               ) ORDER BY rn) FILTER (WHERE rn <= 50), '[]')
        FROM p GROUP BY tk
        """,
    )
    hoy = date.today()
    lista = []
    for tk, uds, oficinas, f_ant, sin_fecha, equipos in rows:
        dias = (hoy - f_ant).days if f_ant else 0
        lista.append({
            "tecnico": tk,
            "unidades_pendientes": int(uds or 0),
            "oficinas": sorted(oficinas or []),
            "fecha_mas_antigua": f_ant.isoformat() if f_ant else None,
            "dias_sin_instalar": dias,
            # Solo se marca retraso con fecha real; los sin fecha se cuentan aparte
            "alerta_retraso": bool(f_ant and dias > 15),
            "unidades_sin_fecha": int(sin_fecha or 0),
            "equipos": equipos if isinstance(equipos, list) else json.loads(equipos or "[]"),
        })
    lista.sort(key=lambda x: (-x["unidades_pendientes"], -x["dias_sin_instalar"]))
    return lista


def _clave_oficina(expr: str) -> str:
    """Clave para agrupar oficinas: solo quita tildes y unifica espacios y guiones
    ("PEREIRA- RISARALDA" = "PEREIRA RISARALDA"). No une nombres distintos
    ("PEREIRA" y "PEREIRA RISARALDA" siguen separados: eso lo reporta E10)."""
    return f"btrim(regexp_replace({_u(expr)}, '[\\s-]+', ' ', 'g'))"


def _bloque_oficinas(db: Session, limite: Optional[int] = 10) -> List[Dict[str, Any]]:
    """Salidas agrupadas por OFICINA de destino (no por oficina instalada)."""
    rows = _q(
        db,
        f"SELECT COALESCE({_clave_oficina('ofic')}, '') k, "
        "COALESCE(mode() WITHIN GROUP (ORDER BY ofic), 'SIN OFICINA REGISTRADA'), SUM(qty), "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'instalado'), 0), "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'pendiente'), 0), "
        "COALESCE(array_agg(DISTINCT ofic) FILTER (WHERE ofic IS NOT NULL), '{}') "
        "FROM dash WHERE est IN ('pendiente', 'instalado') GROUP BY 1 ORDER BY 3 DESC, 2"
        + (f" LIMIT {int(limite)}" if limite else ""),
    )
    return [
        {"oficina": nombre, "total": int(t), "instaladas": int(i), "pendientes": int(p),
         "escrituras": sorted(esc or [])}
        for _k, nombre, t, i, p, esc in rows
    ]


_DOC_CON_FECHA = "DOCUMENTO CON FECHA"


def _bloque_entradas(db: Session, limite: Optional[int] = 30) -> List[Dict[str, Any]]:
    rows = _q(
        db,
        # Filas de E15 (DOCUMENTO con fecha): se agrupan aparte, la fecha no es un documento
        "SELECT CASE WHEN orden ~ '^\\d{4}[-/]\\d{1,2}[-/]\\d{1,2}$' THEN '" + _DOC_CON_FECHA + "' "
        "ELSE COALESCE(orden, 'SIN ORDEN / FACTURA') END o, MAX(fecha), SUM(qty), "
        f"COUNT(DISTINCT COALESCE(desc_u, '{_SIN_DESC}')) "
        "FROM dash WHERE COALESCE(hoja, '') <> 'PRESTAMOS' "
        "GROUP BY 1 ORDER BY 2 DESC NULLS LAST, 3 DESC"
        + (f" LIMIT {int(limite)}" if limite else ""),
    )
    return [
        {"orden": o, "fecha": f.isoformat() if f else None, "unidades": int(u), "productos_distintos": int(pd)}
        for o, f, u, pd in rows
    ]


def _bloque_salidas_por_tecnico(db: Session) -> List[Dict[str, Any]]:
    """Para el informe: por técnico, unidades pendientes e instaladas y días del pendiente más antiguo."""
    rows = _q(
        db,
        "SELECT COALESCE(tec, 'SIN TÉCNICO ASIGNADO') tk, "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'pendiente'), 0), "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'instalado'), 0), "
        "MIN(f_desp) FILTER (WHERE est = 'pendiente'), "
        "COALESCE(SUM(qty) FILTER (WHERE est = 'pendiente' AND f_desp IS NULL), 0), "
        "COALESCE(array_agg(DISTINCT ofic) FILTER (WHERE ofic IS NOT NULL), '{}') "
        "FROM dash WHERE est IN ('pendiente', 'instalado') GROUP BY 1 ORDER BY 2 DESC, 3 DESC, 1",
    )
    hoy = date.today()
    return [
        {"tecnico": tk, "pendientes": int(p), "instaladas": int(i), "total": int(p) + int(i),
         "fecha_mas_antigua": f.isoformat() if f else None,
         "dias_sin_instalar": (hoy - f).days if f else None,
         "pendientes_sin_fecha": int(sf), "oficinas": sorted(of or [])}
        for tk, p, i, f, sf, of in rows
    ]


def _bloque_prestamos(db: Session) -> Dict[str, Any]:
    rows = _q(
        db,
        f"SELECT COALESCE(registro_id, fila_excel), COALESCE(desc_u, '{_SIN_DESC}'), serial, ofic, tec, "
        "f_desp, observacion, qty FROM dash WHERE est = 'prestamo' ORDER BY ord",
    )
    items = [
        {"id": i, "descripcion": d, "serial": s, "oficina": o, "tecnico": t,
         "fecha_despacho": f.isoformat() if f else None, "observacion": obs, "cantidad": int(q)}
        for i, d, s, o, t, f, obs, q in rows
    ]
    total = sum(it["cantidad"] for it in items)
    return {"mostrar": total > 0 or len(items) > 0, "total_unidades": total, "items": items}


def _bloque_alertas(db: Session, meta: Dict[str, Any]) -> Dict[str, Any]:
    LIM = 200
    desc = f"COALESCE(desc_u, '{_SIN_DESC}')"
    excep = (
        f"{_u(desc)} LIKE ANY "
        "(ARRAY['%CABLE UTP%', '%CARRETA DE CABLE%', '%GABINETE%', '%CONTACTO MAGNETICO%'])"
    )
    sql = f"""
    WITH dup AS (
        SELECT 'serial_duplicado'::text tipo, MIN(ord) ord, serial, COUNT(*)::int cnt,
               COALESCE(array_agg(fila_excel ORDER BY ord) FILTER (WHERE fila_excel IS NOT NULL), '{{}}') filas,
               (array_agg({desc} ORDER BY ord))[1] descr,
               (array_agg(registro_id ORDER BY ord))[1] rid,
               (array_agg(fila_excel ORDER BY ord))[1] fila,
               (array_agg(hoja ORDER BY ord))[1] hoja, NULL::text tec
        FROM dash WHERE serial IS NOT NULL GROUP BY serial HAVING COUNT(*) > 1
    ), todas AS (
        SELECT * FROM dup
        UNION ALL
        SELECT 'sin_serial_gsb', ord, NULL, 1, '{{}}', {desc}, registro_id, fila_excel, hoja, tec
        FROM dash
        WHERE EXISTS (SELECT 1 FROM dash_all WHERE serial IS NOT NULL)
          AND est <> 'prestamo' AND serial IS NULL AND NOT ({excep})
        UNION ALL
        SELECT 'salidas_sin_despacho', ord, serial, 1, '{{}}', {desc}, registro_id, fila_excel, hoja, tec
        FROM dash WHERE est IN ('pendiente', 'instalado') AND ofic IS NULL AND tec IS NULL AND f_desp IS NULL
        UNION ALL
        SELECT 'salidas_sin_fecha', ord, serial, 1, '{{}}', {desc}, registro_id, fila_excel, hoja, tec
        FROM dash WHERE est IN ('pendiente', 'instalado') AND f_desp IS NULL
    ), num AS (
        SELECT *, COUNT(*) OVER (PARTITION BY tipo) total_tipo,
               row_number() OVER (PARTITION BY tipo ORDER BY COALESCE(serial, ''), ord) rn
        FROM todas
    )
    SELECT tipo, total_tipo, serial, cnt, filas, descr, rid, fila, hoja, tec
    FROM num WHERE rn <= {LIM} ORDER BY tipo, rn
    """
    conteo = {
        "sin_serial_gsb": 0,
        "seriales_duplicados": 0,
        "fechas_invalidas": 0,
        "salidas_sin_despacho": 0,
        "salidas_sin_fecha": 0,
    }
    clave_conteo = {"serial_duplicado": "seriales_duplicados"}
    sev = {"serial_duplicado": "alta", "sin_serial_gsb": "media", "salidas_sin_despacho": "media", "salidas_sin_fecha": "baja"}
    items: List[Dict[str, Any]] = []
    for tipo, total_tipo, serial, cnt, filas, descr, rid, fila, hoja, tec in _q(db, sql):
        conteo[clave_conteo.get(tipo, tipo)] = int(total_tipo)
        if tipo == "serial_duplicado":
            msg = f"Serial GSB '{serial}' repetido {cnt} veces ({descr})"
        elif tipo == "sin_serial_gsb":
            msg = f"Equipo sin serial GSB: {descr}"
        elif tipo == "salidas_sin_despacho":
            msg = f"Salida marcada sin oficina, técnico ni fecha de despacho ({descr})"
        else:
            msg = f"Salida sin FECHA DE SALIDA: no aparece en la gráfica de tiempo ({descr}{' · ' + tec if tec else ''})"
        it: Dict[str, Any] = {"tipo": tipo, "severidad": sev[tipo], "mensaje": msg, "descripcion": descr,
                              "serial": serial, "registro_id": rid, "fila_excel": fila, "hoja": hoja}
        if tipo == "serial_duplicado":
            it["cantidad_repeticiones"] = int(cnt)
            it["filas_excel"] = list(filas or [])
        items.append(it)

    # Fechas inválidas detectadas al leer el archivo Excel (solo planillas por archivo)
    for fi in (meta.get("adv_parse") or {}).get("fechas_invalidas", []):
        conteo["fechas_invalidas"] += 1
        items.append({"tipo": "fecha_invalida", "severidad": "baja",
                      "mensaje": f"Fecha inválida '{fi.get('valor')}' en {fi.get('campo')} ({fi.get('descripcion')})",
                      "descripcion": fi.get("descripcion"), "serial": None, "registro_id": None,
                      "fila_excel": fi.get("fila"), "hoja": fi.get("hoja")})

    orden_sev = {"alta": 0, "media": 1, "baja": 2}
    items.sort(key=lambda a: (orden_sev.get(a.get("severidad"), 9), str(a.get("serial") or "")))
    return {"total": sum(conteo.values()), "resumen": conteo, "items": items[:LIM]}


def _obtener_ultima_actualizacion(db: Session, planilla_id: int, meta_archivo: Dict[str, Any]) -> Dict[str, Any]:
    row = db.execute(
        text(
            "(SELECT 1 p, m.fecha, m.tipo, m.resumen_texto, COALESCE(u.nombre, 'Sistema') "
            " FROM inventario_historial_movimientos m LEFT JOIN usuarios u ON u.id = m.usuario_id "
            " WHERE m.planilla_id = :pid ORDER BY m.id DESC LIMIT 1) "
            "UNION ALL "
            "(SELECT 2, c.fecha, 'carga_excel', 'Carga Excel: ' || c.nombre_archivo, "
            " COALESCE(c.usuario_nombre, u.nombre, 'Administrador') "
            " FROM inventario_cargas_excel c LEFT JOIN usuarios u ON u.id = c.usuario_id "
            " WHERE c.planilla_id = :pid AND c.estado = 'aplicada' ORDER BY c.id DESC LIMIT 1) "
            "ORDER BY 1 LIMIT 1"
        ),
        {"pid": planilla_id},
    ).fetchone()
    if row:
        return {"fecha": row[1].isoformat() if row[1] else None, "fecha_bogota": fmt_bogota(row[1]),
                "tipo": row[2], "resumen": row[3], "usuario": row[4]}
    if meta_archivo.get("mtime"):
        return {
            "fecha": meta_archivo["mtime"].isoformat(),
            "fecha_bogota": meta_archivo["mtime"].strftime("%d/%m/%Y %H:%M"),
            "tipo": "archivo_excel",
            "resumen": f"Archivo en servidor: {meta_archivo.get('archivo')}",
            "usuario": "Servidor",
        }
    return {"fecha": None, "tipo": None, "resumen": None, "usuario": None}


def _ejecutar_bloque(
    db: Session,
    planilla_id: int,
    nombre: str,
    fn: Callable[[], Any],
    errores: Dict[str, str],
    por_defecto: Any,
    reconstruir: Callable[[], None],
) -> Any:
    """Corre un bloque de forma independiente.

    Sin SAVEPOINT por bloque (cada uno costaría 2 viajes a la BD): si un bloque
    falla, la transacción se descarta, se reconstruyen las tablas temporales y
    los bloques siguientes continúan normalmente.
    """
    try:
        return fn()
    except Exception:
        logger.exception("[Dashboard] planilla=%s bloque '%s' falló", planilla_id, nombre)
        errores[nombre] = MENSAJE_BLOQUE_FALLIDO
        db.rollback()
        try:
            reconstruir()
        except Exception:
            logger.exception("[Dashboard] planilla=%s no se pudo reconstruir la base tras '%s'", planilla_id, nombre)
        return por_defecto


# ═════════════════════════════════════════════════════════════════════════════
# ENTRADA PRINCIPAL
# ═════════════════════════════════════════════════════════════════════════════

def obtener_dashboard_planilla(
    db: Session,
    planilla_id: int,
    desde: Optional[date] = None,
    hasta: Optional[date] = None,
    producto: Optional[str] = None,
    tecnico: Optional[str] = None,
    oficina: Optional[str] = None,
    forzar: bool = False,
    completo: bool = False,
) -> Dict[str, Any]:
    """Calcula y retorna todas las métricas, series y alertas del Dashboard de una planilla.

    completo=True (informe descargable): oficinas y entradas sin tope y salidas por técnico.
    """
    planilla = db.get(InventarioPlanilla, planilla_id)
    if not planilla or not planilla.activa:
        raise HTTPException(status_code=404, detail="Planilla no encontrada o inactiva.")
    info = info_planilla(planilla)
    es_app = planilla.fuente == "app"

    f_desde = desde.isoformat() if desde else None
    f_hasta = hasta.isoformat() if hasta else None
    f_prod = _sin_tildes(producto).upper().strip() if producto and producto.strip() else None
    f_tec = _sin_tildes(tecnico).upper().strip() if tecnico and tecnico.strip() else None
    f_ofic = _sin_tildes(oficina).upper().strip() if oficina and oficina.strip() else None

    cache_key = (planilla_id, f_desde, f_hasta, f_prod, f_tec, f_ofic, completo)
    now_ts = time.monotonic()
    if not forzar:
        cached = _dashboard_cache.get(cache_key)
        if cached and (now_ts - cached["ts"]) < DASHBOARD_CACHE_TTL_SEGUNDOS:
            return cached["data"]

    t0 = time.perf_counter()
    meta: Dict[str, Any] = {}
    filas_archivo: List[Dict[str, Any]] = []
    if not es_app:
        try:
            filas_archivo, meta = _filas_desde_archivo(planilla)
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("[Dashboard] planilla=%s no se pudo leer el Excel", planilla_id)
            raise HTTPException(
                status_code=422,
                detail=f"No se pudo leer el archivo Excel de la planilla '{planilla.nombre}': {type(exc).__name__}.",
            ) from exc

    # Tablas temporales base (viven solo dentro de esta transacción)
    filas_json = _filas_a_json(filas_archivo) if (not es_app and filas_archivo) else None
    sql_filtro, params_filtro = _sql_tabla_filtrada(f_prod, f_tec, f_ofic, desde, hasta)

    def preparar() -> None:
        _preparar_base(db, planilla_id, es_app, filas_json, sql_filtro, params_filtro)

    try:
        db.rollback()  # transacción limpia: las tablas temporales viven solo en ella
        preparar()
    except Exception as exc:
        db.rollback()
        logger.exception("[Dashboard] planilla=%s no se pudo preparar la base de cálculo", planilla_id)
        raise HTTPException(
            status_code=503,
            detail="No se pudieron leer los registros de la planilla en la base de datos. Intenta de nuevo en unos segundos.",
        ) from exc

    errores: Dict[str, str] = {}
    try:
        def bloque(nombre: str, fn: Callable[[], Any], defecto: Any) -> Any:
            return _ejecutar_bloque(db, planilla_id, nombre, fn, errores, defecto, preparar)

        opciones = bloque("filtros", lambda: _bloque_filtros(db), {"productos": [], "tecnicos": [], "oficinas": []})
        kpis = bloque("kpis", lambda: _bloque_kpis(db), None)
        ultima_act = bloque(
            "ultima_actualizacion", lambda: _obtener_ultima_actualizacion(db, planilla_id, meta),
            {"fecha": None, "tipo": None, "resumen": None, "usuario": None},
        )
        stock = bloque("stock", lambda: _bloque_stock(db), [])
        tiempo = bloque("salidas_tiempo", lambda: _bloque_salidas_tiempo(db),
                        {"por_mes": [], "por_semana": [], "salidas_sin_fecha": 0})
        tecnicos_l = bloque("tecnicos", lambda: _bloque_tecnicos(db), [])
        oficinas_l = bloque("oficinas", lambda: _bloque_oficinas(db, None if completo else 10), [])
        entradas = bloque("entradas", lambda: _bloque_entradas(db, None if completo else 30), [])
        sal_tec = bloque("salidas_por_tecnico", lambda: _bloque_salidas_por_tecnico(db), []) if completo else None
        prestamos = bloque("prestamos", lambda: _bloque_prestamos(db),
                           {"mostrar": False, "total_unidades": 0, "items": []})
        alertas = bloque("alertas", lambda: _bloque_alertas(db, meta),
                         {"total": 0, "resumen": {}, "items": []})
    finally:
        db.rollback()  # descarta las tablas temporales

    if kpis is None:
        errores.setdefault("estado", MENSAJE_BLOQUE_FALLIDO)
        kpis_out: Dict[str, Any] = {"ultima_actualizacion": ultima_act}
        estado_salidas: List[Dict[str, Any]] = []
    else:
        sal = kpis["salidas_totales"]
        pct_inst = round((kpis["instaladas"] / sal) * 100, 1) if sal > 0 else 0.0
        pct_pend = round((kpis["pendientes_instalar"] / sal) * 100, 1) if sal > 0 else 0.0
        kpis_out = {**kpis, "ultima_actualizacion": ultima_act}
        estado_salidas = [
            {"estado": "instalado", "label": "Instaladas", "cantidad": kpis["instaladas"], "porcentaje": pct_inst},
            {"estado": "pendiente", "label": "Pendientes", "cantidad": kpis["pendientes_instalar"], "porcentaje": pct_pend},
        ]

    resultado = {
        "planilla": info,
        "filtros_aplicados": {
            "desde": f_desde,
            "hasta": f_hasta,
            "producto": producto,
            "tecnico": tecnico,
            "oficina": oficina,
        },
        "opciones_filtro": opciones,
        "kpis": kpis_out,
        "stock_por_producto": stock,
        "salidas_tiempo": tiempo,
        "estado_salidas": estado_salidas,
        "equipos_tecnicos": tecnicos_l,
        "salidas_por_oficina": oficinas_l,
        "entradas_por_orden": entradas,
        "prestamos": prestamos,
        "alertas": alertas,
        **({"salidas_por_tecnico": sal_tec} if completo else {}),
        "errores": errores,
        "duracion_ms": int((time.perf_counter() - t0) * 1000),
        "calculado_en": datetime.now().isoformat(),
        "calculado_en_bogota": ahora_bogota().strftime("%d/%m/%Y %H:%M"),
    }

    if errores:
        logger.warning("[Dashboard] planilla=%s con bloques fallidos: %s", planilla_id, sorted(errores))
    else:
        _dashboard_cache[cache_key] = {"ts": now_ts, "data": resultado}
    return resultado
