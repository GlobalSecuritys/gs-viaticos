"""
Carga manual del Excel de una planilla (reutiliza app/services/inventario_excel_carga.py).

Uso (desde backend/):
    python scripts/cargar_excel_planilla.py --planilla 2 --archivo <ruta.xlsx>            # solo revisa
    python scripts/cargar_excel_planilla.py --planilla 2 --archivo <ruta.xlsx> --aplicar  # reemplaza

Sin --aplicar NO escribe nada en la base de datos: lee el Excel, muestra los
totales, las diferencias contra el inventario actual y los errores E01–E15.

Con --aplicar hace el mismo reemplazo completo que el botón "Subir Excel"
(vista previa + DELETE + INSERT masivo en una transacción) y muestra el conteo
resultante en la BD.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, BACKEND_DIR)
os.chdir(BACKEND_DIR)

from sqlalchemy import text  # noqa: E402

from app.database import SessionLocal  # noqa: E402
from app.models.inventario import InventarioPlanilla  # noqa: E402
from app.services import inventario_excel_carga as carga  # noqa: E402
from app.services.inventario_errores import detectar_errores  # noqa: E402


def _fmt(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def imprimir_totales(r: dict) -> None:
    print(
        f"  {_fmt(r['total_equipos'])} equipos · {_fmt(r['bodega'])} en bodega ({_fmt(r.get('bodega_cyan', 0))} cyan) · "
        f"{_fmt(r['salidas'])} salidas ({_fmt(r['instaladas'])} instaladas, {_fmt(r['pendientes'])} pendientes) · "
        f"{_fmt(r['prestamos'])} préstamos"
    )


def imprimir_errores(filas: list, advertencias: dict) -> None:
    res = detectar_errores(filas)
    print("\nErrores del inventario:")
    print(f"  {'Cód':<4} {'Gravedad':<8} {'Casos':>6} {'Filas':>6}  Error")
    for e in res["errores"]:
        print(f"  {e['codigo']:<4} {e['gravedad']:<8} {_fmt(e['casos']):>6} {_fmt(e['cantidad_filas']):>6}  {e['titulo']}")
        if e["codigo"] in ("E02", "E03", "E05", "E12", "E13") and 0 < e["cantidad_filas"] <= 20:
            print(f"        filas: {', '.join(str(x['fila_excel']) for x in e['filas'])}")
        if e["detalle"]:
            print("        " + " · ".join(f"{k}: {_fmt(v)}" for k, v in e["detalle"].items()))
        for g in e["grupos"]:
            print(f"        {g['campo']}: " + " / ".join(f"{v['nombre']} ({v['filas']})" for v in g["variantes"]))
    print(f"  Por gravedad: {res['por_gravedad']}")
    print(
        f"  Fechas inválidas: {len(advertencias.get('fechas_invalidas', []))} · "
        f"Filas sin descripción: {len(advertencias.get('sin_descripcion', []))}"
    )


_CAMPOS = (
    "estado", "etiqueta_color", "fecha", "numero_orden", "codigo_barras", "descripcion", "cantidad", "id_equipo",
    "serial", "concatenado", "oficina", "tecnico", "fecha_despacho", "observacion", "numero_orden_despacho",
    "oficina_instalada", "fecha_instalacion", "marcas",
)


def comparar_campos(db, planilla_id: int, filas: list) -> None:
    """Compara campo a campo contra la BD, emparejando por fila de referencia (fila Excel original)."""
    rows = db.execute(
        text(
            "SELECT (datos_extra->>'fila_excel')::int, estado, etiqueta_color, to_char(fecha, 'YYYY-MM-DD'), numero_orden, "
            "codigo_barras, descripcion, cantidad, id_equipo, serial, concatenado, oficina, tecnico, "
            "to_char(fecha_despacho, 'YYYY-MM-DD'), observacion, numero_orden_despacho, oficina_instalada, "
            "to_char(fecha_instalacion, 'YYYY-MM-DD'), datos_extra->'marcas' "
            "FROM inventario_registros WHERE planilla_id = :pid AND anulado_en IS NULL"
        ),
        {"pid": planilla_id},
    ).all()
    bd = {r[0]: dict(zip(_CAMPOS, r[1:])) for r in rows}
    nuevas = {f["fila_excel"]: f for f in filas}
    solo_bd = sorted(set(bd) - set(nuevas))
    solo_xl = sorted(set(nuevas) - set(bd))
    dif = {}
    ejemplos = {}
    for k in set(bd) & set(nuevas):
        a, b = bd[k], nuevas[k]
        for c in _CAMPOS:
            va, vb = a.get(c), b.get(c)
            if c == "marcas":
                va, vb = sorted(va or []), sorted(vb or [])
            if (va if va not in ("", None) else None) != (vb if vb not in ("", None) else None):
                dif[c] = dif.get(c, 0) + 1
                ejemplos.setdefault(c, (k, va, vb))
    print(f"\nComparación campo a campo contra la BD (por fila Excel original): "
          f"{_fmt(len(set(bd) & set(nuevas)))} filas en ambos · {len(solo_bd)} solo en BD · {len(solo_xl)} solo en el Excel")
    if not dif:
        print("  0 diferencias en todos los campos.")
    for c, n in sorted(dif.items(), key=lambda x: -x[1]):
        k, va, vb = ejemplos[c]
        print(f"  {c}: {_fmt(n)} filas distintas · ej. fila {k}: BD={va!r} → Excel={vb!r}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--planilla", type=int, required=True)
    ap.add_argument("--archivo", required=True)
    ap.add_argument("--aplicar", action="store_true", help="Reemplazar el inventario de la planilla")
    ap.add_argument("--usuario-id", type=int, default=None, help="Usuario que figura en el historial de cargas")
    args = ap.parse_args()

    ruta = os.path.abspath(args.archivo)
    if not os.path.isfile(ruta):
        print(f"No existe el archivo: {ruta}")
        return 2

    db = SessionLocal()
    try:
        planilla = db.get(InventarioPlanilla, args.planilla)
        if not planilla:
            print(f"No existe la planilla {args.planilla}.")
            return 2
        print(f"Planilla {planilla.id}: {planilla.nombre} (fuente={planilla.fuente})")
        print(f"Archivo: {ruta}")

        t = time.perf_counter()
        filas, advertencias, resumen = carga.parsear_archivo_planilla(ruta, planilla)
        print(f"\nTotales del Excel (leído en {time.perf_counter() - t:.1f} s, hoja '{resumen['hoja_leida']}'):")
        imprimir_totales(resumen)
        if resumen.get("formato"):
            print(f"  Formato: {resumen['formato']}")
            if planilla.fuente == "app":
                n = carga.heredar_marcas_bd(db, planilla.id, filas)
                print(f"  Marca id_numerico conservada desde la BD en {_fmt(n)} filas (ID guardado como número en el original)")
        comparar_campos(db, planilla.id, filas)

        actuales = carga._obtener_filas_actuales_planilla(db, planilla)
        diff = carga._calcular_diff(filas, actuales)
        print(
            f"\nDiferencias contra el inventario actual en BD ({_fmt(len(actuales))} registros): "
            f"+{diff['nuevos']} nuevos · −{diff['eliminados']} ya no están · "
            f"{diff['cambios_estado']} cambios de estado · {diff['cambios_datos']} cambios de datos · "
            f"{diff['sin_cambios']} sin cambios"
        )
        imprimir_errores(filas, advertencias)

        if not args.aplicar:
            print("\nModo revisión: no se modificó la base de datos. Usa --aplicar para reemplazar el inventario.")
            return 0

        print("\nAplicando reemplazo completo...")
        with open(ruta, "rb") as fh:
            contenido = fh.read()
        t = time.perf_counter()
        prev = carga.previsualizar_excel_planilla(
            db=db, planilla_id=planilla.id, contenido_bytes=contenido,
            nombre_archivo=os.path.basename(ruta), usuario_id=args.usuario_id,
        )
        t_prev = time.perf_counter() - t
        res = carga._aplicar_en_transaccion(
            db, planilla.id, prev["token"], args.usuario_id, "Carga manual (script)",
        )
        carga.invalidar_meta_excel_vivo(planilla.id)
        print(f"  Vista previa guardada en {t_prev:.1f} s · reemplazo en {res['duracion_ms']} ms {res['tiempos']}")
        print(f"  {res['mensaje']} (carga #{res['carga_id']})")

        rows = db.execute(
            text(
                "SELECT estado, COUNT(*), COALESCE(SUM(cantidad), 0), "
                "COUNT(*) FILTER (WHERE etiqueta_color = '#E0F7FA') "
                "FROM inventario_registros WHERE planilla_id = :pid AND anulado_en IS NULL GROUP BY estado"
            ),
            {"pid": planilla.id},
        ).fetchall()
        c = {r[0]: (int(r[1]), int(r[3])) for r in rows}
        tot = sum(v[0] for v in c.values())
        print("\nConteo en la BD tras aplicar:")
        imprimir_totales({
            "total_equipos": tot,
            "bodega": c.get("stock", (0, 0))[0],
            "bodega_cyan": c.get("stock", (0, 0))[1],
            "salidas": c.get("instalado", (0, 0))[0] + c.get("pendiente", (0, 0))[0],
            "instaladas": c.get("instalado", (0, 0))[0],
            "pendientes": c.get("pendiente", (0, 0))[0],
            "prestamos": c.get("prestamo", (0, 0))[0],
        })
        print("Nota: la caché en memoria del servidor (dashboard/menú) se renueva con ↻ o en ≤ 60 s.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
