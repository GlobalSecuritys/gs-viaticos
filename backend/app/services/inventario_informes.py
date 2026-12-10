"""
Informe único en PDF del dashboard de inventario (reemplaza los dos .xlsx).

Contenido, en orden:
  1. Portada: planilla, fecha y hora (Bogotá), generado por, filtros.
  2. Resumen: KPIs y definición de "Pendiente".
  3. Gráficos estáticos: estado de las salidas, top 10 de stock, salidas por semana.
  4. Tablas: stock por producto · salidas por técnico · salidas por oficina ·
     préstamos · entradas por documento.
  5. Errores: resumen E01–E15 agrupado por gravedad.
  6. Detalle de errores: filas de cada error. Los que pasan de 200 filas muestran
     un resumen agrupado y las primeras 30 filas ("Total: N filas").

Se genera solo al descargar, con reportlab + matplotlib (backend Agg, sin
navegador). matplotlib se importa solo al generar el PDF (no al arrancar el
backend) y cada figura se cierra apenas se convierte en imagen. Respeta los filtros activos. Solo describe: no propone correcciones.
Si un valor no está, se escribe "no está".
"""

from __future__ import annotations

import io
import re
import time
from collections import Counter
from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Tuple

from reportlab.lib import colors  # noqa: E402
from reportlab.lib.enums import TA_CENTER  # noqa: E402
from reportlab.lib.pagesizes import landscape, letter  # noqa: E402
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet  # noqa: E402
from reportlab.lib.units import cm  # noqa: E402
from reportlab.pdfgen import canvas as rl_canvas  # noqa: E402
from reportlab.platypus import (  # noqa: E402
    BaseDocTemplate,
    CondPageBreak,
    Frame,
    Image,
    KeepTogether,
    NextPageTemplate,
    PageBreak,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)
from sqlalchemy.orm import Session  # noqa: E402

from app.models.inventario import InventarioPlanilla  # noqa: E402
from app.services.hora_bogota import ahora_bogota  # noqa: E402
from app.services.inventario_dashboard import obtener_dashboard_planilla  # noqa: E402
from app.services.inventario_errores import GRAVEDADES  # noqa: E402
from app.services.inventario_errores_planilla import errores_para_informe, normalizar_filtros  # noqa: E402

NO_ESTA = "no está"
LIMITE_DETALLE = 200       # errores con más filas se resumen
FILAS_MUESTRA = 30         # filas que se muestran de un error resumido
DEFINICION_PENDIENTE = "Pendiente = salida sin oficina ni fecha de instalación registradas."

_TINTA = colors.HexColor("#0f172a")
_TINTA_2 = colors.HexColor("#475569")
_LINEA = colors.HexColor("#e2e8f0")
_FONDO_CAB = colors.HexColor("#f1f5f9")
_GRAV_FONDO = {"Alta": colors.HexColor("#fee2e2"), "Media": colors.HexColor("#fef3c7"), "Baja": colors.HexColor("#e0f2fe")}

_ss = getSampleStyleSheet()
_P = ParagraphStyle("p", parent=_ss["Normal"], fontName="Helvetica", fontSize=8.5, leading=10.5, textColor=_TINTA)
_P_CEL = ParagraphStyle("cel", parent=_P, fontSize=7.5, leading=9)
_P_CAB = ParagraphStyle("cab", parent=_P_CEL, fontName="Helvetica-Bold", textColor=_TINTA)
_P_NOTA = ParagraphStyle("nota", parent=_P, fontSize=8, textColor=_TINTA_2)
_H1 = ParagraphStyle("h1", parent=_P, fontName="Helvetica-Bold", fontSize=15, leading=19, spaceAfter=6)
_H2 = ParagraphStyle("h2", parent=_P, fontName="Helvetica-Bold", fontSize=11.5, leading=15, spaceBefore=8, spaceAfter=4)


def _txt(x: Any) -> str:
    if x is None or (isinstance(x, str) and not x.strip()):
        return NO_ESTA
    return str(x)


def _esc(x: Any) -> str:
    return _txt(x).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _num(n: Any) -> str:
    if n is None:
        return NO_ESTA
    return f"{int(n):,}".replace(",", ".")


def _fecha(x: Any) -> str:
    if not x:
        return NO_ESTA
    s = str(x)[:10]
    try:
        return date.fromisoformat(s).strftime("%d/%m/%Y")
    except ValueError:
        return s


def _txt_filtros(filtros: Dict[str, Any]) -> str:
    etiquetas = (("desde", "Desde"), ("hasta", "Hasta"), ("producto", "Producto"), ("tecnico", "Técnico"), ("oficina", "Oficina"))
    partes = []
    for k, e in etiquetas:
        v = filtros.get(k)
        if v:
            partes.append(f"{e}: {_fecha(v) if k in ('desde', 'hasta') else v}")
    return " · ".join(partes) if partes else "Sin filtros (planilla completa)"


# ── tablas ──────────────────────────────────────────────────────────────────

def _tabla(encabezados: Sequence[str], filas: List[Sequence[Any]], anchos: Sequence[float],
           num_cols: Sequence[int] = (), fondos: Optional[List[Optional[Any]]] = None, color: Any = None) -> Table:
    datos = [[Paragraph(h, _P_CAB) for h in encabezados]]
    for f in filas:
        datos.append([Paragraph(_esc(v), _P_CEL) for v in f])
    if not filas:
        datos.append([Paragraph("Sin datos para los filtros actuales.", _P_CEL)] + [""] * (len(encabezados) - 1))
    t = Table(datos, colWidths=anchos, repeatRows=1)
    estilo = [
        ("BACKGROUND", (0, 0), (-1, 0), _FONDO_CAB),
        ("LINEBELOW", (0, 0), (-1, 0), 1, color or _TINTA),
        ("LINEBELOW", (0, 1), (-1, -1), 0.25, _LINEA),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
    ]
    for c in num_cols:
        estilo.append(("ALIGN", (c, 1), (c, -1), "RIGHT"))
    if not filas:
        estilo.append(("SPAN", (0, 1), (-1, 1)))
    for i, fondo in enumerate(fondos or [], start=1):
        if fondo is not None:
            estilo.append(("BACKGROUND", (0, i), (-1, i), fondo))
    t.setStyle(TableStyle(estilo))
    # Párrafos de celdas numéricas alineados a la derecha
    for fila in datos[1:]:
        for c in num_cols:
            if c < len(fila) and isinstance(fila[c], Paragraph):
                fila[c].style = ParagraphStyle("num", parent=_P_CEL, alignment=2)
    return t


# ── gráficos (matplotlib sin interfaz) ───────────────────────────────────────

def _pyplot() -> Any:
    """Importa matplotlib en modo sin interfaz (Agg) solo cuando se genera un PDF."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    return plt


def _fig_a_imagen(fig: Any, ancho_cm: float) -> Image:
    plt = _pyplot()
    buf = io.BytesIO()
    try:
        fig.savefig(buf, format="png", dpi=150, bbox_inches="tight")
        w, h = fig.get_size_inches()
    finally:
        plt.close(fig)
    buf.seek(0)
    img = Image(buf, width=ancho_cm * cm, height=ancho_cm * cm * h / w)
    return img


def _estilo_ejes(ax: Any) -> None:
    for lado in ("top", "right", "left"):
        ax.spines[lado].set_visible(False)
    ax.spines["bottom"].set_color("#cbd5e1")
    ax.tick_params(colors="#475569", labelsize=8, length=0)
    ax.grid(axis="x", color="#e2e8f0", linewidth=0.6)
    ax.set_axisbelow(True)


def _grafico_barras_h(etiquetas: List[str], valores: List[int], color: str, titulo: str, ancho_cm: float = 17) -> Image:
    alto = max(1.4, 0.32 * len(etiquetas) + 0.6)
    fig, ax = _pyplot().subplots(figsize=(7.2, alto))
    y = list(range(len(etiquetas)))[::-1]
    ax.barh(y, valores, color=color, height=0.62)
    ax.set_yticks(y)
    ax.set_yticklabels([e if len(e) <= 42 else e[:40] + "…" for e in etiquetas], fontsize=8, color="#0f172a")
    tope = max(valores or [1])
    for yi, v in zip(y, valores):
        ax.text(v + tope * 0.01, yi, _num(v), va="center", fontsize=7.5, color="#0f172a")
    ax.set_xlim(0, tope * 1.12)
    ax.set_title(titulo, fontsize=9.5, color="#0f172a", loc="left", fontweight="bold")
    _estilo_ejes(ax)
    return _fig_a_imagen(fig, ancho_cm)


def _grafico_semanas(series: List[Dict[str, Any]], color: str, ancho_cm: float = 17) -> Image:
    fig, ax = _pyplot().subplots(figsize=(7.2, 2.6))
    x = list(range(len(series)))
    vals = [s["salidas"] for s in series]
    ax.bar(x, vals, color=color, width=0.7)
    paso = max(1, len(series) // 12)
    ax.set_xticks(x[::paso])
    ax.set_xticklabels([s["periodo"].replace("-W", "\nS") for s in series][::paso], fontsize=7)
    tope = max(vals or [1])
    i_max = vals.index(tope) if vals else None
    if i_max is not None:
        ax.text(i_max, tope * 1.02, _num(tope), ha="center", fontsize=7.5, color="#0f172a")
    ax.set_ylim(0, tope * 1.15)
    ax.set_title("Salidas por semana (por fecha de salida)", fontsize=9.5, color="#0f172a", loc="left", fontweight="bold")
    for lado in ("top", "right"):
        ax.spines[lado].set_visible(False)
    ax.spines["left"].set_color("#cbd5e1")
    ax.spines["bottom"].set_color("#cbd5e1")
    ax.tick_params(colors="#475569", labelsize=7.5, length=0)
    ax.grid(axis="y", color="#e2e8f0", linewidth=0.6)
    ax.set_axisbelow(True)
    return _fig_a_imagen(fig, ancho_cm)


# ── documento: encabezado, pie y "Página X de Y" ─────────────────────────────

class _CanvasNumerado(rl_canvas.Canvas):
    """Guarda cada página y al final escribe 'Página X de Y'."""

    def __init__(self, *a: Any, **k: Any) -> None:
        super().__init__(*a, **k)
        self._paginas: List[Dict[str, Any]] = []

    def showPage(self) -> None:  # noqa: N802
        self._paginas.append(dict(self.__dict__))
        self._startPage()

    def save(self) -> None:
        total = len(self._paginas)
        for estado in self._paginas:
            self.__dict__.update(estado)
            ancho, _alto = self._pagesize
            self.setFont("Helvetica", 7.5)
            self.setFillColor(_TINTA_2)
            self.drawRightString(ancho - 1.5 * cm, 1.0 * cm, f"Página {self._pageNumber} de {total}")
            super().showPage()
        super().save()


def _plantillas(nombre_pl: str, color: Any, generado: str) -> List[PageTemplate]:
    def dibujar(canv: Any, doc: Any) -> None:
        ancho, alto = canv._pagesize
        canv.saveState()
        canv.setFillColor(color)
        canv.rect(0, alto - 0.35 * cm, ancho, 0.35 * cm, stroke=0, fill=1)
        canv.setFont("Helvetica-Bold", 9)
        canv.setFillColor(_TINTA)
        canv.drawString(1.5 * cm, alto - 1.1 * cm, f"Inventario · {nombre_pl}")
        canv.setFont("Helvetica", 7.5)
        canv.setFillColor(_TINTA_2)
        canv.drawRightString(ancho - 1.5 * cm, alto - 1.1 * cm, f"Generado: {generado} (hora de Bogotá)")
        canv.setStrokeColor(_LINEA)
        canv.line(1.5 * cm, alto - 1.3 * cm, ancho - 1.5 * cm, alto - 1.3 * cm)
        canv.line(1.5 * cm, 1.4 * cm, ancho - 1.5 * cm, 1.4 * cm)
        canv.drawString(1.5 * cm, 1.0 * cm, "Informe descriptivo: no propone correcciones.")
        canv.restoreState()

    plantillas = []
    for nombre, tam in (("vertical", letter), ("horizontal", landscape(letter))):
        ancho, alto = tam
        marco = Frame(1.5 * cm, 1.6 * cm, ancho - 3 * cm, alto - 3.2 * cm, id=nombre, leftPadding=0, rightPadding=0)
        plantillas.append(PageTemplate(id=nombre, frames=[marco], onPage=dibujar, pagesize=tam))
    return plantillas


# ── detalle de errores: agrupación de los errores grandes ────────────────────

def _agrupar_error(e: Dict[str, Any]) -> Tuple[str, List[Tuple[str, int]]]:
    """Resumen agrupado según el error: E10 por técnico/oficina, E15 por valor, el resto por producto."""
    cod = e["codigo"]
    if cod == "E10":
        c: Counter = Counter()
        for x in e["filas"]:
            campo = (x.get("campo") or "").upper()
            valor = x.get("tecnico") if campo == "TECNICO" else x.get("oficina")
            c[f"{campo.title()}: {_txt(valor)}"] += 1
        return "Escritura (técnico u oficina)", c.most_common()
    if cod == "E15":
        return "Valor de DOCUMENTO", Counter(_txt(x.get("numero_orden")) for x in e["filas"]).most_common()
    return "Producto", Counter(_txt(x.get("descripcion")) for x in e["filas"]).most_common()


# ═════════════════════════════════════════════════════════════════════════════

def nombre_archivo_pdf(planilla: InventarioPlanilla) -> str:
    base = re.sub(r"[^A-Za-z0-9]+", "_", planilla.nombre.replace("–", "-")).strip("_")
    return f"Informe_{base}_{ahora_bogota():%Y%m%d_%H%M}.pdf"


def generar_informe_pdf(
    db: Session, planilla_id: int, usuario: str, filtros_raw: Dict[str, Any],
) -> Tuple[bytes, Dict[str, Any]]:
    """Retorna (bytes del PDF, métricas {paginas, segundos})."""
    t0 = time.perf_counter()
    d = obtener_dashboard_planilla(
        db, planilla_id,
        desde=filtros_raw.get("desde"), hasta=filtros_raw.get("hasta"), producto=filtros_raw.get("producto"),
        tecnico=filtros_raw.get("tecnico"), oficina=filtros_raw.get("oficina"), completo=True,
    )
    filtros_err = normalizar_filtros(
        filtros_raw.get("desde"), filtros_raw.get("hasta"), filtros_raw.get("producto"),
        filtros_raw.get("tecnico"), filtros_raw.get("oficina"),
    )
    er = errores_para_informe(db, planilla_id, filtros_err)
    pl: InventarioPlanilla = er["planilla"]
    hex_pl = pl.color_hex or "#64748b"
    color = colors.HexColor(hex_pl)
    generado = ahora_bogota().strftime("%d/%m/%Y %H:%M")
    ftxt = _txt_filtros(filtros_raw)
    fallidas = d.get("errores") or {}

    buf = io.BytesIO()
    doc = BaseDocTemplate(
        buf, pagesize=letter, title=f"Informe {pl.nombre}", author=usuario,
        leftMargin=1.5 * cm, rightMargin=1.5 * cm, topMargin=1.6 * cm, bottomMargin=1.6 * cm,
    )
    doc.addPageTemplates(_plantillas(pl.nombre, color, generado))
    ancho_v = letter[0] - 3 * cm
    ancho_h = landscape(letter)[0] - 3 * cm
    h: List[Any] = []

    # 1. Portada
    portada = ParagraphStyle("portada", parent=_H1, fontSize=24, leading=30, alignment=TA_CENTER)
    h += [Spacer(1, 5 * cm), Paragraph("Informe de inventario", portada),
          Paragraph(_esc(pl.nombre), ParagraphStyle("pp", parent=portada, fontSize=18, textColor=color)),
          Spacer(1, 1.2 * cm)]
    datos_portada = [
        ("Planilla", pl.nombre), ("Fecha y hora (Bogotá)", generado),
        ("Generado por", usuario), ("Filtros aplicados", ftxt),
    ]
    tp = Table([[Paragraph(f"<b>{k}</b>", _P), Paragraph(_esc(v), _P)] for k, v in datos_portada],
               colWidths=[5 * cm, 10 * cm], hAlign="CENTER")
    tp.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -1), 0.25, _LINEA), ("TOPPADDING", (0, 0), (-1, -1), 5),
                            ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    h += [tp, Spacer(1, 1 * cm),
          Paragraph("Los datos salen de la base de datos de la planilla. Este informe describe el inventario y sus "
                    "errores; no propone correcciones.", ParagraphStyle("pn", parent=_P_NOTA, alignment=TA_CENTER)),
          PageBreak()]

    # 2. Resumen
    k = d.get("kpis") or {}
    ult = k.get("ultima_actualizacion") or {}
    h.append(Paragraph("Resumen", _H1))
    kpis = [
        ("Total de equipos", k.get("total_equipos")), ("En bodega", k.get("bodega")),
        ("Pendientes por instalar", k.get("pendientes_instalar")), ("Instaladas", k.get("instaladas")),
        ("Préstamos", k.get("prestamos")), ("Técnicos con pendientes", k.get("tecnicos_con_equipos")),
    ]
    _k_lab = ParagraphStyle("klab", parent=_P, fontSize=7, leading=9, textColor=_TINTA_2)
    _k_val = ParagraphStyle("kval", parent=_P, fontName="Helvetica-Bold", fontSize=16, leading=20)
    celdas = [[[Paragraph(n.upper(), _k_lab), Paragraph(_num(v), _k_val)] for n, v in kpis[i:i + 3]] for i in (0, 3)]
    tk = Table(celdas, colWidths=[ancho_v / 3] * 3)
    tk.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.5, _LINEA), ("INNERGRID", (0, 0), (-1, -1), 0.5, _LINEA),
                            ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
                            ("LEFTPADDING", (0, 0), (-1, -1), 8), ("LINEABOVE", (0, 0), (-1, 0), 2, color)]))
    h += [tk, Spacer(1, 6), Paragraph(DEFINICION_PENDIENTE, _P_NOTA),
          Paragraph(f"Salidas sin fecha de salida: {_num((d.get('salidas_tiempo') or {}).get('salidas_sin_fecha'))} "
                    "(no entran en la serie semanal).", _P_NOTA),
          Paragraph(f"Última actualización de la planilla: {_esc(ult.get('fecha_bogota'))} · {_esc(ult.get('resumen'))}"
                    f" · {_esc(ult.get('usuario'))}", _P_NOTA)]
    if fallidas:
        h.append(Paragraph(f"Secciones que no se pudieron calcular: {_esc(', '.join(sorted(fallidas)))}.", _P_NOTA))

    # 3. Gráficos
    h.append(Paragraph("Gráficos", _H2))
    h.append(_grafico_barras_h(["Instaladas", "Pendientes por instalar"],
                               [int(k.get("instaladas") or 0), int(k.get("pendientes_instalar") or 0)],
                               hex_pl, "Estado de las salidas", ancho_cm=14))
    stock = d.get("stock_por_producto") or []
    if stock:
        top = stock[:10]
        h.append(_grafico_barras_h([s["descripcion"] for s in top], [s["cantidad"] for s in top], hex_pl,
                                   "Top 10 de stock por producto (en bodega)"))
    semanas = (d.get("salidas_tiempo") or {}).get("por_semana") or []
    if semanas:
        h.append(_grafico_semanas(semanas, hex_pl))
    else:
        h.append(Paragraph("Salidas por semana: no hay salidas con fecha para los filtros actuales.", _P_NOTA))

    # 4. Tablas
    h += [PageBreak(), Paragraph("Stock por producto", _H2),
          _tabla(["Producto", "En bodega", "Con serial GSB", "Sin serial GSB", "Pendientes", "Instaladas"],
                 [(s["descripcion"], _num(s["cantidad"]), _num(s["con_serial"]), _num(s["sin_serial"]),
                   _num(s["pendientes"]), _num(s["instaladas"])) for s in stock],
                 [ancho_v * 0.45] + [ancho_v * 0.11] * 5, num_cols=(1, 2, 3, 4, 5), color=color)]
    h += [CondPageBreak(5 * cm), Paragraph("Salidas por técnico", _H2),
          _tabla(["Técnico", "Pendientes", "Instaladas", "Total", "Pendiente más antiguo", "Días sin instalar"],
                 [(t["tecnico"], _num(t["pendientes"]), _num(t["instaladas"]), _num(t["total"]),
                   _fecha(t["fecha_mas_antigua"]), _num(t["dias_sin_instalar"]) if t["dias_sin_instalar"] is not None else NO_ESTA)
                  for t in d.get("salidas_por_tecnico") or []],
                 [ancho_v * 0.32, ancho_v * 0.12, ancho_v * 0.12, ancho_v * 0.1, ancho_v * 0.18, ancho_v * 0.16],
                 num_cols=(1, 2, 3, 5), color=color),
          Paragraph("Días sin instalar: desde la fecha de salida del pendiente más antiguo hasta hoy.", _P_NOTA)]
    h += [CondPageBreak(5 * cm), Paragraph("Salidas por oficina de destino", _H2),
          _tabla(["Oficina (destino)", "Total", "Instaladas", "Pendientes"],
                 [(o["oficina"], _num(o["total"]), _num(o["instaladas"]), _num(o["pendientes"]))
                  for o in d.get("salidas_por_oficina") or []],
                 [ancho_v * 0.55, ancho_v * 0.15, ancho_v * 0.15, ancho_v * 0.15], num_cols=(1, 2, 3), color=color),
          Paragraph("Agrupadas por OFICINA de destino; solo se unifican tildes, espacios y guiones. Nombres distintos "
                    "de una misma oficina se reportan en E10.", _P_NOTA)]
    prest = (d.get("prestamos") or {}).get("items") or []
    h += [CondPageBreak(4 * cm), Paragraph("Préstamos", _H2),
          _tabla(["Descripción", "Serial GSB", "Oficina", "Técnico", "Fecha de salida", "Cant."],
                 [(p["descripcion"], p["serial"], p["oficina"], p["tecnico"], _fecha(p["fecha_despacho"]), _num(p["cantidad"]))
                  for p in prest],
                 [ancho_v * 0.32, ancho_v * 0.1, ancho_v * 0.2, ancho_v * 0.18, ancho_v * 0.12, ancho_v * 0.08],
                 num_cols=(5,), color=color)]
    h += [CondPageBreak(4 * cm), Paragraph("Entradas por documento", _H2),
          _tabla(["Documento", "Fecha de ingreso (más reciente)", "Unidades", "Productos distintos"],
                 [(e["orden"], _fecha(e["fecha"]), _num(e["unidades"]), _num(e["productos_distintos"]))
                  for e in d.get("entradas_por_orden") or []],
                 [ancho_v * 0.4, ancho_v * 0.25, ancho_v * 0.15, ancho_v * 0.2], num_cols=(2, 3), color=color),
          Paragraph("DOCUMENTO CON FECHA agrupa las filas cuyo DOCUMENTO es una fecha (E15); "
                    "SIN ORDEN / FACTURA agrupa las filas sin documento (E11).", _P_NOTA)]

    # 5. Errores: resumen por gravedad
    errores = er["errores"]
    h += [PageBreak(), Paragraph("Errores del inventario", _H1),
          Paragraph("Los huecos en el consecutivo de serial GSB son normales y no son error. Todo equipo lleva serial GSB, "
                    "salvo cable UTP, gabinetes y contactos magnéticos.", _P_NOTA), Spacer(1, 4)]
    filas_res, fondos = [], []
    for g in GRAVEDADES:
        for e in (x for x in errores if x["gravedad"] == g):
            filas_res.append((e["codigo"], e["titulo"], g, _num(e["casos"]), _num(e["cantidad_filas"])))
            fondos.append(_GRAV_FONDO[g] if e["cantidad_filas"] else None)
    h.append(_tabla(["Código", "Error", "Gravedad", "Casos", "Filas"], filas_res,
                    [ancho_v * 0.1, ancho_v * 0.56, ancho_v * 0.12, ancho_v * 0.11, ancho_v * 0.11],
                    num_cols=(3, 4), fondos=fondos, color=color))
    tot_g = {g: sum(e["cantidad_filas"] for e in errores if e["gravedad"] == g) for g in GRAVEDADES}
    h.append(Paragraph("Filas por gravedad: " + " · ".join(f"{g} {_num(v)}" for g, v in tot_g.items())
                       + ". Una fila puede tener varios errores.", _P_NOTA))

    # 6. Detalle de errores (horizontal: tabla ancha)
    h += [NextPageTemplate("horizontal"), PageBreak(), Paragraph("Detalle de errores", _H1)]
    cols = ["Fila Excel original", "Descripción", "Serial GSB", "ID. equipo", "Oficina", "Técnico",
            "Fecha ingreso", "Fecha salida", "Fecha instalación", "Problema"]
    anchos = [1.5, 4.0, 1.4, 3.3, 2.9, 2.5, 1.65, 1.65, 1.75, 0]
    anchos[-1] = ancho_h / cm - sum(anchos[:-1])
    anchos_pt = [a * cm for a in anchos]
    for e in errores:
        cab = Paragraph(f"{e['codigo']} · {_esc(e['titulo'])} <font color='#475569' size=8>(gravedad {e['gravedad']} · "
                        f"{_num(e['casos'])} casos · {_num(e['cantidad_filas'])} filas)</font>", _H2)
        desc = Paragraph(_esc(e["descripcion"]), _P_NOTA)
        if not e["filas"]:
            h.append(KeepTogether([cab, desc, Paragraph("Sin filas con este error.", _P_NOTA)]))
            continue
        filas = e["filas"]
        bloque: List[Any] = [CondPageBreak(4 * cm), cab, desc]
        if len(filas) > LIMITE_DETALLE:
            titulo_g, grupos = _agrupar_error(e)
            bloque.append(Paragraph(f"Resumen agrupado por {titulo_g.lower()}:", _P))
            bloque.append(_tabla([titulo_g, "Filas"], [(n, _num(c)) for n, c in grupos[:40]],
                                 [ancho_h * 0.6, ancho_h * 0.12], num_cols=(1,), color=color))
            if len(grupos) > 40:
                bloque.append(Paragraph(f"... y {len(grupos) - 40} grupos más.", _P_NOTA))
            bloque.append(Paragraph(f"Primeras {FILAS_MUESTRA} filas. Total: {_num(len(filas))} filas.", _P))
            filas = filas[:FILAS_MUESTRA]
        bloque.append(_tabla(cols, [
            (x.get("fila_excel"), x.get("descripcion"), x.get("serial"), x.get("id_equipo"), x.get("oficina"),
             x.get("tecnico"), _fecha(x.get("fecha")), _fecha(x.get("fecha_despacho")),
             _fecha(x.get("fecha_instalacion")), x.get("problema"))
            for x in filas
        ], anchos_pt, num_cols=(0,), color=color))
        h += bloque

    doc.build(h, canvasmaker=_CanvasNumerado)
    pdf = buf.getvalue()
    paginas = len(re.findall(rb"/Type\s*/Page(?![a-zA-Z])", pdf))
    return pdf, {"paginas": paginas, "segundos": round(time.perf_counter() - t0, 1), "bytes": len(pdf)}
