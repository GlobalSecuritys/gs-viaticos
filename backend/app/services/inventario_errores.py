"""
Motor de errores del inventario (por planilla, reutilizable).

Recibe filas canónicas (las del parser de Excel o las de inventario_registros) y
DESCRIBE los errores: qué es, cuántos hay y en qué filas. No propone
correcciones: esas las deciden el equipo de inventario y la gerencia.

Reglas del inventario:
  - Los huecos del consecutivo GSB son normales (no son error).
  - Todo equipo debe tener serial GSB, salvo cable UTP, gabinetes y contactos
    magnéticos (productos de excepción).
  - Los productos de excepción no llevan referencia, serial, ID, técnico, oficina
    ni documento: salir de bodega sin esos datos NO es error. Ninguna regla que
    exija esos datos se les aplica (E01, E02, E03, E05, E11).

Cada fila de entrada es un dict con (todas opcionales salvo fila_excel/estado):
  registro_id, fila_excel, hoja, estado, fecha, numero_orden, descripcion,
  serial, id_equipo, oficina, tecnico, fecha_despacho, oficina_instalada,
  fecha_instalacion, marcas (lista: 'id_numerico', 'sin_color').
Las fechas vienen como 'YYYY-MM-DD' (o None).
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Tuple

# código, título, gravedad, descripción del error
CATALOGO: List[Tuple[str, str, str, str]] = [
    ("E01", "Equipo sin serial GSB", "Alta",
     "Equipo sin serial GSB fuera de las excepciones permitidas (cable UTP, gabinetes y contactos magnéticos)."),
    ("E02", "Serial GSB duplicado", "Alta",
     "El mismo serial GSB aparece en más de una fila."),
    ("E03", "ID de equipo repetido con serial distinto", "Alta",
     "El mismo ID de equipo aparece en filas con seriales GSB diferentes."),
    ("E04", "ID de equipo dañado (perdió dígitos)", "Alta",
     "ID. EQUIPO largo que Excel guardó como número: quedó con ceros al final o en notación científica y perdió dígitos."),
    ("E05", "Salida sin datos de despacho completos", "Alta",
     "Salida a la que le falta la oficina de destino, el técnico o la fecha de salida "
     "(no aplica a cable UTP, gabinetes ni contactos magnéticos)."),
    ("E06", "Fecha de salida anterior a la fecha de ingreso", "Alta",
     "La FECHA DE SALIDA es anterior a la FECHA de ingreso del equipo."),
    ("E07", "Fecha de instalación anterior a la fecha de salida", "Alta",
     "La fecha de instalación es anterior a la FECHA DE SALIDA."),
    ("E08", "Oficina de instalación distinta de la oficina de destino", "Alta",
     "La oficina donde figura instalado no corresponde a la OFICINA de destino de la salida."),
    ("E09", "Descripción con numeración arrastrada o texto repetido", "Media",
     "La descripción repite la referencia del producto o trae una referencia con la numeración corrida."),
    ("E10", "Variantes de nombre de técnico u oficina", "Media",
     "Un mismo técnico u oficina aparece escrito de varias formas."),
    ("E11", "Fila sin documento", "Baja",
     "La fila no tiene DOCUMENTO (orden de compra o factura); no aplica a cable UTP, gabinetes ni contactos magnéticos."),
    ("E12", "Fila sin color reconocido", "Media",
     "La fila no tiene un color reconocido (bodega, salida, préstamo o cyan); se contó como bodega."),
    ("E13", "Salida marcada como devolución", "Alta",
     "La OFICINA de destino de la salida indica una devolución."),
    ("E14", "ID de equipo guardado como número (completo)", "Baja",
     "ID. EQUIPO corto (8, 10 o 13 dígitos) que Excel guardó como número; no perdió dígitos."),
    ("E15", "DOCUMENTO con fecha en vez de orden o factura", "Media",
     "La columna DOCUMENTO trae una fecha (o un texto con forma de fecha) en lugar del número de orden o factura."),
]

GRAVEDADES = ("Alta", "Media", "Baja")
_INFO = {c[0]: c for c in CATALOGO}

_EXCEPCIONES_SERIAL = ("CABLE UTP", "CARRETA DE CABLE", "GABINETE", "CONTACTO MAGNETICO")
_ESTADOS_SALIDA = ("pendiente", "instalado")  # valores internos; los dos son "Salida"


def es_producto_excepcion(descripcion: Optional[str]) -> bool:
    """Cable UTP, carreta de cable, gabinetes y contactos magnéticos."""
    d = _sin_tildes(descripcion or "")
    return any(x in d for x in _EXCEPCIONES_SERIAL)
_RE_MODELO = re.compile(r"[A-Z0-9]+(?:-[A-Z0-9]+)+")
# DOCUMENTO con forma de fecha: aaaa-mm-dd, aaaa/mm/dd, mezclas (2026-10/20) o año mal escrito (0226-10-20)
_RE_DOC_FECHA = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}$")


def tipo_documento_fecha(doc: Optional[str]) -> Optional[str]:
    """'fecha' si DOCUMENTO es una fecha válida (venía como fecha en Excel), 'texto' si solo
    tiene forma de fecha (año o separadores inválidos) y None si no parece fecha."""
    d = (doc or "").strip()
    if not _RE_DOC_FECHA.match(d):
        return None
    a, m, dd = (int(x) for x in re.split(r"[-/]", d))
    if "/" in d or not (2000 <= a <= 2100):
        return "texto"
    try:
        date(a, m, dd)
        return "fecha"
    except ValueError:
        return "texto"


def id_danado(id_eq: Optional[str]) -> bool:
    """ID guardado como número que perdió dígitos: notación científica o 16+ dígitos
    (Excel solo conserva 15 cifras; el resto queda en ceros)."""
    t = (id_eq or "").strip().upper()
    if not t:
        return False
    if "E+" in t or "E-" in t:
        return True
    return t.isdigit() and len(t) >= 16


def _sin_tildes(txt: Optional[str]) -> str:
    nfkd = unicodedata.normalize("NFKD", (txt or "").upper())
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def clave_nombre(txt: Optional[str]) -> str:
    """Nombre normalizado para agrupar (sin tildes, sin signos, espacios colapsados).

    Solo sirve para comparar/agrupar: el dato original nunca se modifica.
    """
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9 ]", " ", _sin_tildes(txt))).strip()


def _tokens_oficina(txt: Optional[str]) -> set:
    return {t for t in clave_nombre(txt).split() if t != "RTC"}


def _levenshtein(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _son_variantes(a: str, b: str) -> bool:
    """Mismo nombre normalizado, uno es el inicio del otro, o difieren en 1 letra."""
    ka, kb = clave_nombre(a), clave_nombre(b)
    if not ka or not kb:
        return False
    ta, tb = ka.split(), kb.split()
    corto, largo = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if ta == tb or largo[: len(corto)] == corto:
        return True
    return len(ta) == len(tb) and min(len(ka), len(kb)) >= 8 and _levenshtein(ka, kb) <= 1


def agrupar_variantes(nombres: Iterable[str]) -> List[List[str]]:
    """Grupos (de 2+ escrituras) que parecen el mismo nombre. No decide cuál es el correcto."""
    lista = sorted({n for n in nombres if n})
    padre = {n: n for n in lista}

    def raiz(x: str) -> str:
        while padre[x] != x:
            padre[x] = padre[padre[x]]
            x = padre[x]
        return x

    for i, a in enumerate(lista):
        for b in lista[i + 1:]:
            if _son_variantes(a, b):
                padre[raiz(a)] = raiz(b)
    grupos: Dict[str, List[str]] = defaultdict(list)
    for n in lista:
        grupos[raiz(n)].append(n)
    return sorted((sorted(g) for g in grupos.values() if len(g) > 1), key=lambda g: g[0])


def _tipo_descripcion(desc: Optional[str]) -> Optional[str]:
    """'repetido' si la referencia aparece dos veces; 'arrastrada' si la segunda es la misma con la numeración corrida."""
    modelos = [m for m in _RE_MODELO.findall(_sin_tildes(desc)) if re.search(r"\d", m)]
    if len(modelos) < 2:
        return None
    if len(set(modelos)) < len(modelos):
        return "repetido"
    for i, a in enumerate(modelos):
        for b in modelos[i + 1:]:
            raiz_a, raiz_b = re.sub(r"\d+$", "", a), re.sub(r"\d+$", "", b)
            if raiz_a == raiz_b and raiz_a != a:
                return "arrastrada"
    return None


def _fila_salida(f: Dict[str, Any], campo: str, problema: str) -> Dict[str, Any]:
    return {
        "registro_id": f.get("registro_id"),
        "fila_excel": f.get("fila_excel"),
        "hoja": f.get("hoja"),
        "estado": f.get("estado"),
        "fecha": f.get("fecha"),
        "numero_orden": f.get("numero_orden"),
        "descripcion": f.get("descripcion"),
        "serial": f.get("serial"),
        "id_equipo": f.get("id_equipo"),
        "oficina": f.get("oficina"),
        "tecnico": f.get("tecnico"),
        "fecha_despacho": f.get("fecha_despacho"),
        "oficina_instalada": f.get("oficina_instalada"),
        "fecha_instalacion": f.get("fecha_instalacion"),
        "campo": campo,
        "problema": problema,
    }


def _orden(f: Dict[str, Any]) -> Tuple[int, int]:
    return (f.get("fila_excel") or 10**9, f.get("registro_id") or 0)


def detectar_errores(filas: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Detecta E01–E15 sobre las filas dadas. Retorna resumen + filas por código."""
    filas = sorted(filas, key=_orden)
    res: Dict[str, Dict[str, Any]] = {
        c: {"codigo": c, "titulo": t, "gravedad": g, "descripcion": d, "casos": 0, "filas": [], "grupos": [], "detalle": {}}
        for c, t, g, d in CATALOGO
    }

    def agregar(cod: str, f: Dict[str, Any], campo: str, problema: str) -> None:
        res[cod]["filas"].append(_fila_salida(f, campo, problema))

    por_serial: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    por_id: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for f in filas:
        est = f.get("estado") or "stock"
        desc = f.get("descripcion") or ""
        serial = (f.get("serial") or "").strip()
        id_eq = (f.get("id_equipo") or "").strip()
        marcas = f.get("marcas") or []
        f_ing, f_sal, f_inst = f.get("fecha"), f.get("fecha_despacho"), f.get("fecha_instalacion")
        es_salida = est in _ESTADOS_SALIDA
        # Cable UTP, gabinetes y contactos magnéticos: no se les exige serial, ID,
        # técnico, oficina ni documento.
        excepcion = es_producto_excepcion(desc)

        if excepcion:
            pass
        elif serial:
            por_serial[serial].append(f)
        else:
            agregar("E01", f, "SERIALES GSB", "La fila no tiene serial GSB y el producto no es una excepción.")

        if id_eq and not excepcion:
            por_id[id_eq].append(f)

        if "id_numerico" in marcas:
            if id_danado(id_eq):
                agregar("E04", f, "ID. EQUIPO",
                        f"El ID. EQUIPO '{id_eq}' estaba guardado como número y perdió dígitos (Excel conserva solo 15 cifras).")
            else:
                agregar("E14", f, "ID. EQUIPO",
                        f"El ID. EQUIPO '{id_eq or 'vacío'}' estaba guardado como número en Excel; está completo.")

        tipo_doc = tipo_documento_fecha(f.get("numero_orden"))
        if tipo_doc:
            det = res["E15"]["detalle"]
            clave_det = "fechas reales" if tipo_doc == "fecha" else "textos con forma de fecha"
            det[clave_det] = det.get(clave_det, 0) + 1
            agregar("E15", f, "DOCUMENTO",
                    f"DOCUMENTO '{f.get('numero_orden')}' es una fecha, no una orden de compra o factura."
                    if tipo_doc == "fecha" else
                    f"DOCUMENTO '{f.get('numero_orden')}' tiene forma de fecha, no de orden de compra o factura.")

        if es_salida and not excepcion:
            faltan = [n for n, v in (("OFICINA", f.get("oficina")), ("TECNICO", f.get("tecnico")),
                                     ("FECHA DE SALIDA", f_sal)) if not v]
            if faltan:
                agregar("E05", f, ", ".join(faltan), f"Salida sin {', '.join(faltan).lower()}.")

        if f_ing and f_sal and f_sal < f_ing:
            agregar("E06", f, "FECHA DE SALIDA", f"Salió el {f_sal} pero ingresó el {f_ing}.")

        if f_inst and f_sal and f_inst < f_sal:
            agregar("E07", f, "FECHA DE INSTALACIÓN", f"Figura instalado el {f_inst}, antes de su salida el {f_sal}.")

        if est == "instalado" and f.get("oficina_instalada") and f.get("oficina"):
            if not _tokens_oficina(f["oficina_instalada"]) <= _tokens_oficina(f["oficina"]):
                agregar("E08", f, "OFICINA INSTALADA",
                        f"Instalado en '{f['oficina_instalada']}' pero su destino es '{f['oficina']}'.")

        tipo_desc = _tipo_descripcion(desc)
        if tipo_desc:
            det = res["E09"]["detalle"]
            clave_det = "numeración arrastrada" if tipo_desc == "arrastrada" else "texto repetido"
            det[clave_det] = det.get(clave_det, 0) + 1
        if tipo_desc == "arrastrada":
            agregar("E09", f, "DESCRIPCIÓN", f"La descripción '{desc}' trae la referencia con la numeración corrida.")
        elif tipo_desc == "repetido":
            agregar("E09", f, "DESCRIPCIÓN", f"La descripción '{desc}' repite la referencia del producto.")

        if not excepcion and not (f.get("numero_orden") or "").strip():
            agregar("E11", f, "DOCUMENTO", "La fila no tiene documento (orden de compra o factura).")

        if "sin_color" in marcas:
            agregar("E12", f, "COLOR", "La fila no tiene un color reconocido; se contó como bodega.")

        if es_salida and "DEVOLUCI" in _sin_tildes(f.get("oficina")):
            agregar("E13", f, "OFICINA", f"La oficina de destino es '{f.get('oficina')}'.")

    # E02 seriales duplicados (casos = seriales)
    for serial, fs in sorted(por_serial.items(), key=lambda kv: kv[0]):
        if len(fs) > 1:
            res["E02"]["casos"] += 1
            filas_txt = ", ".join(str(x.get("fila_excel")) for x in fs)
            for x in fs:
                agregar("E02", x, "SERIALES GSB", f"El serial GSB {serial} aparece en {len(fs)} filas ({filas_txt}).")

    # E03 ID de equipo repetido con serial distinto (casos = ID)
    for id_eq, fs in sorted(por_id.items(), key=lambda kv: kv[0]):
        seriales = {(x.get("serial") or "").strip() for x in fs}
        if len(fs) > 1 and len(seriales) > 1:
            res["E03"]["casos"] += 1
            detalle = ", ".join(f"fila {x.get('fila_excel')}: serial {x.get('serial') or 'no está'}" for x in fs)
            for x in fs:
                agregar("E03", x, "ID. EQUIPO", f"El ID {id_eq} se repite con seriales distintos ({detalle}).")

    # E10 variantes de nombre (casos = grupos)
    for campo, clave in (("TECNICO", "tecnico"), ("OFICINA", "oficina")):
        conteo = Counter(f.get(clave) for f in filas if f.get(clave))
        for grupo in agrupar_variantes(conteo):
            res["E10"]["casos"] += 1
            res["E10"]["grupos"].append({
                "campo": campo,
                "variantes": [{"nombre": n, "filas": conteo[n]} for n in grupo],
            })
            txt = " / ".join(grupo)
            miembros = set(grupo)
            for f in filas:
                if f.get(clave) in miembros:
                    agregar("E10", f, campo, f"'{f.get(clave)}' es una de las escrituras de: {txt}.")

    for cod, r in res.items():
        if cod not in ("E02", "E03", "E10"):
            r["casos"] = len(r["filas"])
        r["cantidad_filas"] = len(r["filas"])

    errores = [res[c[0]] for c in CATALOGO]
    por_gravedad = {g: sum(e["cantidad_filas"] for e in errores if e["gravedad"] == g) for g in GRAVEDADES}
    return {
        "errores": errores,
        "por_gravedad": por_gravedad,
        "total_filas_con_error": len({(x.get("fila_excel"), x.get("registro_id")) for e in errores for x in e["filas"]}),
    }


def resumen_errores(resultado: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Solo la tabla código | error | gravedad | casos | filas (sin listas de filas)."""
    return [
        {k: e[k] for k in ("codigo", "titulo", "gravedad", "descripcion", "casos", "cantidad_filas")}
        | ({"grupos": e["grupos"]} if e["grupos"] else {})
        | ({"detalle": e["detalle"]} if e["detalle"] else {})
        for e in resultado["errores"]
    ]
