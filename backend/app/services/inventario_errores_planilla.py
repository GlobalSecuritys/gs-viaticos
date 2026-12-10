"""
Errores del inventario por planilla (E01–E15), para el dashboard y el informe.

- Planillas de la app (Comware): las filas salen SIEMPRE de inventario_registros
  (BD), con las marcas que dejó la carga de Excel en datos_extra.
- Planillas Excel: se leen del archivo de la planilla (igual que su dashboard).

La detección corre sobre la planilla completa (un serial duplicado lo es aunque
el filtro muestre solo una de sus filas); los filtros del dashboard solo
recortan las filas que se listan y cuentan.

Caché en memoria por planilla: se invalida en cada carga de Excel o cambio de
registros (invalidar_caches_planilla) y con ↻ (forzar=True). Sin refresco
automático.
"""

from __future__ import annotations

import logging
import time
import unicodedata
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.inventario import InventarioPlanilla
from app.services.inventario_errores import CATALOGO, GRAVEDADES, detectar_errores
from app.services.inventario_locks import registrar_invalidador_cache
from app.services.hora_bogota import ahora_bogota

logger = logging.getLogger("inventario.errores")
if not logger.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(_h)
    logger.setLevel(logging.INFO)
    logger.propagate = False

ERRORES_CACHE_TTL_SEGUNDOS = 600.0
_cache: Dict[int, Dict[str, Any]] = {}

# Códigos cuyo "casos" cuenta grupos (serial, ID, variante) y no filas
_CODIGOS_POR_GRUPO = ("E02", "E03", "E10")
_INFO = {c[0]: {"titulo": c[1], "gravedad": c[2], "descripcion": c[3]} for c in CATALOGO}


def invalidar_cache_errores(planilla_id: int) -> None:
    _cache.pop(planilla_id, None)


registrar_invalidador_cache(invalidar_cache_errores)


_SQL_FILAS_BD = text(
    """
    SELECT r.id, (r.datos_extra->>'fila_excel')::int, r.hoja, r.estado,
           to_char(r.fecha, 'YYYY-MM-DD'), r.numero_orden, r.descripcion, r.serial, r.id_equipo,
           r.oficina, r.tecnico, to_char(r.fecha_despacho, 'YYYY-MM-DD'), r.oficina_instalada,
           to_char(r.fecha_instalacion, 'YYYY-MM-DD'), r.datos_extra->'marcas'
      FROM inventario_registros r
     WHERE r.planilla_id = :pid AND r.anulado_en IS NULL
    """
)
_CLAVES_BD = (
    "registro_id", "fila_excel", "hoja", "estado", "fecha", "numero_orden", "descripcion", "serial",
    "id_equipo", "oficina", "tecnico", "fecha_despacho", "oficina_instalada", "fecha_instalacion", "marcas",
)


def _filas_planilla(db: Session, planilla: InventarioPlanilla) -> Tuple[List[Dict[str, Any]], str]:
    if planilla.fuente == "app":
        filas = [dict(zip(_CLAVES_BD, r)) for r in db.execute(_SQL_FILAS_BD, {"pid": planilla.id}).all()]
        return filas, "bd"
    from app.services.inventario_dashboard import _filas_desde_archivo  # evita import circular

    filas, _meta = _filas_desde_archivo(planilla)
    return [f for f in filas if f.get("fila_excel") is not None], "archivo"


def _resultado_completo(db: Session, planilla: InventarioPlanilla, forzar: bool) -> Dict[str, Any]:
    ahora = time.monotonic()
    c = _cache.get(planilla.id)
    if c and not forzar and (ahora - c["ts"]) < ERRORES_CACHE_TTL_SEGUNDOS:
        return c["data"]
    t0 = time.perf_counter()
    try:
        filas, fuente = _filas_planilla(db, planilla)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("[Errores] planilla=%s no se pudieron leer las filas", planilla.id)
        raise HTTPException(
            status_code=503,
            detail="No se pudieron leer los registros de la planilla en la base de datos. Intenta de nuevo en unos segundos.",
        ) from exc
    t_lect = time.perf_counter() - t0
    res = detectar_errores(filas)
    data = {
        "resultado": res,
        "fuente": fuente,
        "total_filas_planilla": len(filas),
        "calculado_en": ahora_bogota().strftime("%d/%m/%Y %H:%M"),
    }
    logger.info(
        "[Errores] planilla=%s filas=%s lectura=%.1fs total=%.1fs", planilla.id, len(filas),
        t_lect, time.perf_counter() - t0,
    )
    _cache[planilla.id] = {"ts": ahora, "data": data}
    return data


# ── filtros (mismo criterio que el dashboard) ────────────────────────────────

def _sin_tildes_u(txt: Optional[str]) -> str:
    nfkd = unicodedata.normalize("NFKD", txt or "")
    return " ".join("".join(ch for ch in nfkd if not unicodedata.combining(ch)).upper().split())


def normalizar_filtros(
    desde: Optional[date], hasta: Optional[date], producto: Optional[str], tecnico: Optional[str], oficina: Optional[str],
) -> Dict[str, Any]:
    return {
        "desde": desde,
        "hasta": hasta,
        "producto": _sin_tildes_u(producto) or None,
        "tecnico": _sin_tildes_u(tecnico) or None,
        "oficina": _sin_tildes_u(oficina) or None,
    }


def hay_filtros(f: Dict[str, Any]) -> bool:
    return any(f.get(k) for k in ("desde", "hasta", "producto", "tecnico", "oficina"))


def _pasa_filtro(fila: Dict[str, Any], f: Dict[str, Any]) -> bool:
    if f["producto"] and f["producto"] not in _sin_tildes_u(fila.get("descripcion")):
        return False
    if f["tecnico"] and f["tecnico"] not in _sin_tildes_u(fila.get("tecnico")):
        return False
    if f["oficina"] and (
        f["oficina"] not in _sin_tildes_u(fila.get("oficina"))
        and f["oficina"] not in _sin_tildes_u(fila.get("oficina_instalada"))
    ):
        return False
    if f["desde"] or f["hasta"]:
        es_salida = fila.get("estado") in ("pendiente", "instalado", "prestamo")
        ev = (fila.get("fecha_despacho") or fila.get("fecha")) if es_salida else fila.get("fecha")
        ev = (ev or "")[:10]
        if not ev:
            return False
        if f["desde"] and ev < f["desde"].isoformat():
            return False
        if f["hasta"] and ev > f["hasta"].isoformat():
            return False
    return True


def _errores_filtrados(data: Dict[str, Any], filtros: Dict[str, Any]) -> List[Dict[str, Any]]:
    errores = data["resultado"]["errores"]
    if not hay_filtros(filtros):
        return errores
    salida = []
    for e in errores:
        filas = [x for x in e["filas"] if _pasa_filtro(x, filtros)]
        casos = len({x["problema"] for x in filas}) if e["codigo"] in _CODIGOS_POR_GRUPO else len(filas)
        salida.append({**e, "filas": filas, "casos": casos, "cantidad_filas": len(filas)})
    return salida


def _planilla_activa(db: Session, planilla_id: int) -> InventarioPlanilla:
    pl = db.get(InventarioPlanilla, planilla_id)
    if not pl or not pl.activa:
        raise HTTPException(status_code=404, detail="Planilla no encontrada o inactiva.")
    return pl


# ── API ─────────────────────────────────────────────────────────────────────

def obtener_errores_planilla(
    db: Session, planilla_id: int, filtros: Dict[str, Any], forzar: bool = False,
) -> Dict[str, Any]:
    """Resumen: tarjetas por gravedad y tabla código | error | gravedad | casos | filas."""
    pl = _planilla_activa(db, planilla_id)
    t0 = time.perf_counter()
    data = _resultado_completo(db, pl, forzar)
    errores = _errores_filtrados(data, filtros)
    tabla = [
        {k: e[k] for k in ("codigo", "titulo", "gravedad", "descripcion", "casos", "cantidad_filas")}
        | ({"grupos": e["grupos"]} if e.get("grupos") and not hay_filtros(filtros) else {})
        | ({"detalle": e["detalle"]} if e.get("detalle") and not hay_filtros(filtros) else {})
        for e in errores
    ]
    por_gravedad = {
        g: {
            "filas": sum(e["cantidad_filas"] for e in errores if e["gravedad"] == g),
            "errores": sum(1 for e in errores if e["gravedad"] == g and e["cantidad_filas"] > 0),
        }
        for g in GRAVEDADES
    }
    return {
        "planilla": {"id": pl.id, "nombre": pl.nombre, "color_hex": pl.color_hex},
        "fuente": data["fuente"],
        "total_filas_planilla": data["total_filas_planilla"],
        "total_filas_con_error": len({(x.get("fila_excel"), x.get("registro_id")) for e in errores for x in e["filas"]}),
        "por_gravedad": por_gravedad,
        "errores": tabla,
        "filtros": {k: (v.isoformat() if isinstance(v, date) else v) for k, v in filtros.items() if v},
        "calculado_en": data["calculado_en"],
        "duracion_ms": int((time.perf_counter() - t0) * 1000),
    }


def obtener_filas_error(
    db: Session, planilla_id: int, codigo: str, filtros: Dict[str, Any],
    offset: int = 0, limit: int = 200,
) -> Dict[str, Any]:
    """Lista de filas de un error (paginada): fila Excel, serial, descripción, campo, problema."""
    codigo = (codigo or "").upper()
    if codigo not in _INFO:
        raise HTTPException(status_code=404, detail=f"No existe el error '{codigo}'. Códigos válidos: E01 a E15.")
    pl = _planilla_activa(db, planilla_id)
    data = _resultado_completo(db, pl, False)
    e = next(x for x in _errores_filtrados(data, filtros) if x["codigo"] == codigo)
    total = len(e["filas"])
    return {
        "codigo": codigo,
        **_INFO[codigo],
        "casos": e["casos"],
        "total": total,
        "offset": offset,
        "limit": limit,
        "filas": e["filas"][offset: offset + limit],
        "grupos": e.get("grupos") or [],
    }


def errores_para_informe(db: Session, planilla_id: int, filtros: Dict[str, Any]) -> Dict[str, Any]:
    """Todo (con todas las filas) para el informe .xlsx."""
    pl = _planilla_activa(db, planilla_id)
    data = _resultado_completo(db, pl, False)
    return {"planilla": pl, "errores": _errores_filtrados(data, filtros), "calculado_en": data["calculado_en"]}
