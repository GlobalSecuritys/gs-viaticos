// Generador PDF corporativo del Dashboard de Viáticos ("INFORME DE VIÁTICOS").
// Se carga con import() perezoso al pulsar "Descargar informe PDF" para no engrosar el bundle inicial.
// Usa exclusivamente los datos y cálculos ya resueltos por construirVista(data, periodo).
import { jsPDF } from 'jspdf';
import autoTable from 'jspdf-autotable';
import logoDataUrl from '../assets/logo-gsb-transparent.png?inline';
import { etiquetaMes, mesAnterior } from './dashboardViaticos';

const MARGEN_X = 54;
const HEADER_Y = 24;
const HEADER_LINE_Y = 76;
const CONTENT_TOP = 92;
const FOOTER_LINE_Y = 714;
const CONTENT_BOTTOM = 700;

const COLOR_AZUL = [29, 99, 200];        // #1D63C8
const COLOR_NAVY = [15, 23, 42];         // #0F172A
const COLOR_GRIS_OSCURO = [64, 64, 64];  // #404040
const COLOR_TEXTO = [51, 65, 85];        // #334155
const COLOR_MUTED = [100, 116, 139];     // #64748B
const COLOR_BORDE = [203, 213, 225];     // #CBD5E1
const COLOR_FONDO_SUAVE = [248, 250, 252]; // #F8FAFC
const COLOR_ROJO = [220, 38, 38];        // #DC2626
const COLOR_ROJO_FONDO = [254, 242, 242]; // #FEF2F2
const COLOR_ROJO_TEXTO = [153, 27, 27];  // #991B1B

const MESES_LARGO = [
    '',
    'enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
    'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre',
];

const WINANSI_EXTRA = '€‚ƒ„…†‡ˆ‰Š‹ŒŽ‘’“”•–—˜™š›œžŸ';

function limpiar(texto) {
    if (texto === null || texto === undefined) return '';
    return String(texto)
        .normalize('NFC')
        .replace(/\u00A0/g, ' ')
        .split('')
        .filter((c) => {
            const code = c.charCodeAt(0);
            return c === '\n' || c === '\t' || (code >= 0x20 && code <= 0xff) || WINANSI_EXTRA.includes(c);
        })
        .join('')
        .replace(/\r\n?/g, '\n')
        .trim();
}

function formatCopPdf(value) {
    const num = Math.round(Number(value || 0));
    const absStr = Math.abs(num)
        .toString()
        .replace(/\B(?=(\d{3})+(?!\d))/g, '.');
    return num < 0 ? `-$ ${absStr}` : `$ ${absStr}`;
}

function partesFechaColombia(ahora = new Date()) {
    const fmt = new Intl.DateTimeFormat('en-CA', {
        timeZone: 'America/Bogota',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
    });
    const [y, m, d] = fmt.format(ahora).split('-').map(Number);
    return { y, m, d, iso: `${y}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}` };
}

function formatFechaCarta(ahora = new Date()) {
    const { y, m, d } = partesFechaColombia(ahora);
    return `${d} de ${MESES_LARGO[m]} de ${y}`;
}

function hexToRgb(hex) {
    const limpio = String(hex || '#1D63C8').replace('#', '');
    if (limpio.length !== 6) return COLOR_AZUL;
    return [
        parseInt(limpio.slice(0, 2), 16),
        parseInt(limpio.slice(2, 4), 16),
        parseInt(limpio.slice(4, 6), 16),
    ];
}

function dibujarPapeleria(doc, pagina, totalPaginas) {
    const anchoPag = doc.internal.pageSize.getWidth();
    const centroX = anchoPag / 2;

    // ── Encabezado ──
    doc.setFont('times', 'bold');
    doc.setFontSize(13);
    doc.setTextColor(...COLOR_GRIS_OSCURO);
    doc.text('GLOBAL SECURITY BANK SAS', MARGEN_X, HEADER_Y + 26);

    try {
        const props = doc.getImageProperties(logoDataUrl);
        const maxW = 42;
        const maxH = 44;
        const escala = Math.min(maxW / props.width, maxH / props.height);
        const w = props.width * escala;
        const h = props.height * escala;
        doc.addImage(
            logoDataUrl,
            'PNG',
            anchoPag - MARGEN_X - w,
            HEADER_Y + (maxH - h) / 2,
            w,
            h,
            'logo-gsb-papeleria'
        );
    } catch {
        // Si fallara el logo, la papelería sigue siendo válida
    }

    doc.setDrawColor(...COLOR_BORDE);
    doc.setLineWidth(0.6);
    doc.line(MARGEN_X, HEADER_LINE_Y, anchoPag - MARGEN_X, HEADER_LINE_Y);

    // ── Pie de página ──
    doc.setDrawColor(...COLOR_BORDE);
    doc.setLineWidth(0.5);
    doc.line(MARGEN_X, FOOTER_LINE_Y, anchoPag - MARGEN_X, FOOTER_LINE_Y);

    doc.setFont('times', 'bold');
    doc.setFontSize(8);
    doc.setTextColor(...COLOR_GRIS_OSCURO);
    doc.text('GLOBAL SECURITY BANK SAS', centroX, FOOTER_LINE_Y + 13, { align: 'center' });

    doc.setFont('times', 'normal');
    doc.setFontSize(8);
    doc.setTextColor(...COLOR_AZUL);
    const url = 'https://www.gsbsecurity.com';
    doc.text(url, centroX, FOOTER_LINE_Y + 24, { align: 'center' });
    const urlW = doc.getTextWidth(url);
    doc.link(centroX - urlW / 2, FOOTER_LINE_Y + 16, urlW, 10, { url });

    doc.text(
        limpiar('gerencia@gsbsecurity.com – subgerencia@gsbsecurity.com'),
        centroX,
        FOOTER_LINE_Y + 35,
        { align: 'center' }
    );

    doc.setTextColor(...COLOR_GRIS_OSCURO);
    doc.text('CEL. 3148121301 - 3213739405', centroX, FOOTER_LINE_Y + 46, { align: 'center' });

    doc.setFontSize(7.5);
    doc.setTextColor(...COLOR_MUTED);
    doc.text(limpiar(`Página ${pagina} de ${totalPaginas}`), anchoPag - MARGEN_X, FOOTER_LINE_Y + 56, {
        align: 'right',
    });
    doc.setTextColor(...COLOR_NAVY);
}

/**
 * Calcula una cota superior precisa de la altura de una tabla autoTable
 * para decidir el salto de página ANTES de pintarla y evitar partirla.
 */
function estimarAlturaTabla(doc, { head = [], body = [], foot = [], colWidths = [], fontSize = 8, paddingV = 8 }) {
    doc.setFont('helvetica', 'normal');
    doc.setFontSize(fontSize);
    const lineHeight = fontSize * 1.25;

    const alturaFila = (fila) => {
        let maxLines = 1;
        fila.forEach((celda, idx) => {
            const w = (colWidths[idx] || 90) - 10;
            const txt = limpiar(celda);
            const lines = doc.splitTextToSize(txt || ' ', Math.max(20, w));
            if (lines.length > maxLines) maxLines = lines.length;
        });
        return maxLines * lineHeight + paddingV;
    };

    let total = 4;
    head.forEach((f) => { total += alturaFila(f) + 2; });
    body.forEach((f) => { total += alturaFila(f); });
    foot.forEach((f) => { total += alturaFila(f); });
    return total;
}

function dibujarTituloSeccion(doc, y, titulo, subtitulo = '') {
    doc.setFont('helvetica', 'bold');
    doc.setFontSize(10.5);
    doc.setTextColor(...COLOR_NAVY);
    doc.text(limpiar(titulo), MARGEN_X, y);

    let siguienteY = y + 12;
    if (subtitulo) {
        doc.setFont('helvetica', 'normal');
        doc.setFontSize(8);
        doc.setTextColor(...COLOR_MUTED);
        doc.text(limpiar(subtitulo), MARGEN_X, y + 11);
        siguienteY = y + 20;
    }
    return siguienteY;
}

function calcularAlturaGraficoBarras(cantidadFilas) {
    return 18 + cantidadFilas * 19 + 8;
}

/**
 * Dibuja un gráfico de barras horizontales 100 % vectorial y nítido.
 * Nunca se parte entre páginas porque la altura se verifica antes de llamarlo.
 */
function dibujarGraficoBarras(doc, y, items, { colorHex = '#1D63C8', colorPorItem = false, anchoUtil = 504 }) {
    const labelW = 148;
    const valueW = 112;
    const barMaxW = anchoUtil - labelW - valueW - 14;
    const rowH = 19;
    const barH = 10;

    const totalMonto = items.reduce((acc, it) => acc + (Number(it.monto) || 0), 0);
    const maxMonto = Math.max(...items.map((it) => Number(it.monto) || 0), 1);

    // Marco sutil contenedor del gráfico
    const boxH = calcularAlturaGraficoBarras(items.length) - 6;
    doc.setFillColor(...COLOR_FONDO_SUAVE);
    doc.setDrawColor(...COLOR_BORDE);
    doc.setLineWidth(0.4);
    doc.roundedRect(MARGEN_X, y, anchoUtil, boxH, 4, 4, 'FD');

    let curY = y + 10;
    const barStartX = MARGEN_X + labelW + 6;

    items.forEach((item) => {
        const monto = Number(item.monto) || 0;
        const pctBase = typeof item.pct === 'number'
            ? item.pct
            : (totalMonto > 0 ? (monto / totalMonto) * 100 : 0);

        // Etiqueta a la izquierda (recortada limpiamente si excede el ancho)
        doc.setFont('helvetica', 'normal');
        doc.setFontSize(7.5);
        doc.setTextColor(...COLOR_TEXTO);
        let etiqueta = limpiar(item.nombre);
        while (etiqueta.length > 3 && doc.getTextWidth(etiqueta) > labelW - 10) {
            etiqueta = `${etiqueta.slice(0, -4)}...`;
        }
        doc.text(etiqueta, MARGEN_X + 8, curY + 8);

        // Carril fondo barra
        doc.setFillColor(226, 232, 240);
        doc.roundedRect(barStartX, curY + 1, barMaxW, barH, 2, 2, 'F');

        // Barra proporcional
        if (monto > 0) {
            const wBarra = Math.max(3, (monto / maxMonto) * barMaxW);
            const rgb = hexToRgb(colorPorItem ? item.color : colorHex);
            doc.setFillColor(...rgb);
            doc.roundedRect(barStartX, curY + 1, wBarra, barH, 2, 2, 'F');
        }

        // Valor + porcentaje a la derecha
        doc.setFont('helvetica', 'bold');
        doc.setFontSize(7.5);
        doc.setTextColor(...COLOR_NAVY);
        const textoVal = `${formatCopPdf(monto)} (${pctBase.toFixed(1)}%)`;
        doc.text(limpiar(textoVal), MARGEN_X + anchoUtil - 8, curY + 8, { align: 'right' });

        curY += rowH;
    });

    return y + boxH + 12;
}

/**
 * Genera y descarga el Informe PDF oficial del Dashboard de Viáticos.
 * @param {object} params
 * @param {object} params.data Payload del endpoint GET /admin/dashboard-viaticos
 * @param {object} params.vista Resultado de construirVista(data, periodo)
 * @param {string} params.periodo 'historico' o 'AAAA-MM'
 * @param {string} params.generadoPor Nombre del Super Admin que genera el informe
 */
export function generarPdfInformeViaticos({ data, vista, periodo, generadoPor }) {
    if (!data || !vista) {
        throw new Error('No hay datos cargados para generar el informe.');
    }

    const doc = new jsPDF({ unit: 'pt', format: 'letter', orientation: 'portrait', compress: true });
    const anchoPag = doc.internal.pageSize.getWidth();
    const altoPag = doc.internal.pageSize.getHeight();
    const anchoUtil = anchoPag - MARGEN_X * 2;
    const marginAutoTable = {
        top: CONTENT_TOP,
        left: MARGEN_X,
        right: MARGEN_X,
        bottom: altoPag - CONTENT_BOTTOM,
    };

    const ahora = new Date();
    const { iso: fechaIso } = partesFechaColombia(ahora);
    const fechaTexto = formatFechaCarta(ahora);
    const etiquetaPeriodo = periodo === 'historico' ? 'Histórico' : etiquetaMes(periodo);
    const nombreSuperAdmin = limpiar(generadoPor || 'Super Administrador');

    let cursorY = CONTENT_TOP;

    const asegurarEspacio = (alturaNecesaria) => {
        if (cursorY > CONTENT_TOP && cursorY + alturaNecesaria > CONTENT_BOTTOM) {
            doc.addPage();
            cursorY = CONTENT_TOP;
        }
    };

    // ── TÍTULO CENTRADO ──────────────────────────────────────────────────────
    doc.setFont('times', 'bold');
    doc.setFontSize(15);
    doc.setTextColor(...COLOR_NAVY);
    doc.text(limpiar('INFORME DE VIÁTICOS'), anchoPag / 2, cursorY + 8, { align: 'center' });
    cursorY += 26;

    // ── DATOS DEL INFORME ────────────────────────────────────────────────────
    doc.setFillColor(...COLOR_FONDO_SUAVE);
    doc.setDrawColor(...COLOR_BORDE);
    doc.setLineWidth(0.5);
    doc.roundedRect(MARGEN_X, cursorY, anchoUtil, 54, 4, 4, 'FD');

    doc.setFont('times', 'normal');
    doc.setFontSize(9.5);
    doc.setTextColor(...COLOR_NAVY);
    doc.text(limpiar(`Ciudad BOGOTÁ DC, ${fechaTexto}`), MARGEN_X + 12, cursorY + 16);

    doc.setFont('helvetica', 'bold');
    doc.setFontSize(8.5);
    doc.setTextColor(...COLOR_MUTED);
    doc.text('Periodo del informe:', MARGEN_X + 12, cursorY + 32);
    doc.text('Generado por:', MARGEN_X + 12, cursorY + 45);

    doc.setFont('helvetica', 'normal');
    doc.setTextColor(...COLOR_NAVY);
    doc.text(limpiar(etiquetaPeriodo), MARGEN_X + 106, cursorY + 32);
    doc.text(nombreSuperAdmin, MARGEN_X + 106, cursorY + 45);
    cursorY += 70;

    // ── 1. RESUMEN GENERAL ───────────────────────────────────────────────────
    const primerMes = data.meses?.[0]?.mes ? etiquetaMes(data.meses[0].mes) : etiquetaMes(data.mes_actual);
    const p = data.proyeccion;
    const textoVariacion = vista.variacion === null
        ? 'Sin mes anterior para comparar'
        : `${vista.variacion >= 0 ? '+' : ''}${vista.variacion.toFixed(1)} % vs ${etiquetaMes(mesAnterior(data.mes_actual))} (${formatCopPdf(vista.previo)})`;

    const cuerpoResumen = [
        [
            'Gasto total desde el día cero',
            formatCopPdf(data.total_gasto),
            `Desde ${primerMes} · sin rechazados`,
        ],
        [
            `Mes en curso (${etiquetaMes(data.mes_actual)})`,
            formatCopPdf(vista.actual),
            `${textoVariacion}${p ? ` · día ${p.dias_transcurridos} de ${p.dias_mes}` : ''}`,
        ],
        [
            'Pendientes por aprobar',
            `${Number(data.pendientes?.cantidad || 0).toLocaleString('es-CO')} viático(s)`,
            `${formatCopPdf(data.pendientes?.monto || 0)} · solo asignaciones activas`,
        ],
        [
            'Proyección cierre del mes',
            p ? formatCopPdf(p.cierre_mes.central) : 'Sin datos suficientes',
            p
                ? `Mín. ${formatCopPdf(p.cierre_mes.minimo)} – Central ${formatCopPdf(p.cierre_mes.central)} – Máx. ${formatCopPdf(p.cierre_mes.maximo)} (confianza ${p.confianza})`
                : 'Se requiere al menos un mes con datos',
        ],
    ];

    const colResumen = [155, 115, anchoUtil - 270];
    const hResumen = 22 + estimarAlturaTabla(doc, {
        head: [['Indicador', 'Valor', 'Detalle']],
        body: cuerpoResumen,
        colWidths: colResumen,
        fontSize: 8,
    });
    asegurarEspacio(hResumen);

    cursorY = dibujarTituloSeccion(doc, cursorY, '1. Resumen general');
    autoTable(doc, {
        startY: cursorY,
        margin: marginAutoTable,
        rowPageBreak: 'avoid',
        head: [['Indicador', 'Valor', 'Detalle'].map(limpiar)],
        body: cuerpoResumen.map((r) => r.map(limpiar)),
        theme: 'grid',
        styles: {
            font: 'helvetica',
            fontSize: 8,
            textColor: COLOR_TEXTO,
            lineColor: COLOR_BORDE,
            lineWidth: 0.4,
            cellPadding: 4,
            valign: 'middle',
        },
        headStyles: {
            fillColor: COLOR_NAVY,
            textColor: [255, 255, 255],
            fontStyle: 'bold',
            fontSize: 8,
        },
        columnStyles: {
            0: { cellWidth: colResumen[0], fontStyle: 'bold', textColor: COLOR_NAVY },
            1: { cellWidth: colResumen[1], halign: 'right', fontStyle: 'bold', textColor: COLOR_NAVY },
            2: { cellWidth: colResumen[2], textColor: COLOR_MUTED },
        },
    });
    cursorY = doc.lastAutoTable.finalY + 18;

    // ── HELPER TABLA + GRÁFICO (se mantienen juntos si caben, o saltan juntos) ──
    const renderizarTablaYGrafico = ({
        titulo,
        subtitulo,
        colNombre,
        items,
        colorHex,
        totalPeriodo,
        etiquetaTotal = 'TOTAL',
    }) => {
        if (!items.length) {
            asegurarEspacio(42);
            cursorY = dibujarTituloSeccion(doc, cursorY, titulo, subtitulo);
            doc.setFont('helvetica', 'italic');
            doc.setFontSize(8.5);
            doc.setTextColor(...COLOR_MUTED);
            doc.text('Sin gasto en el periodo.', MARGEN_X, cursorY + 4);
            cursorY += 22;
            return;
        }

        const basePct = totalPeriodo > 0
            ? totalPeriodo
            : items.reduce((acc, it) => acc + it.monto, 0);
        const sumaMostrada = items.reduce((acc, it) => acc + it.monto, 0);
        const pctMostrado = basePct > 0 ? (sumaMostrada / basePct) * 100 : 0;

        const body = items.map((it) => {
            const pct = basePct > 0 ? (it.monto / basePct) * 100 : 0;
            return [it.nombre, formatCopPdf(it.monto), `${pct.toFixed(1)} %`];
        });
        const foot = [[etiquetaTotal, formatCopPdf(sumaMostrada), `${pctMostrado.toFixed(1)} %`]];
        const colW = [anchoUtil - 190, 120, 70];

        const hTabla = estimarAlturaTabla(doc, {
            head: [[colNombre, 'Monto (COP)', '% del total']],
            body,
            foot,
            colWidths: colW,
            fontSize: 8,
        });
        const itemsGrafico = items.map((it) => ({
            nombre: it.nombre,
            monto: it.monto,
            pct: basePct > 0 ? (it.monto / basePct) * 100 : 0,
        }));
        const hGrafico = calcularAlturaGraficoBarras(itemsGrafico.length);
        const hSeccion = (subtitulo ? 24 : 16) + hTabla + 10 + hGrafico;

        // Si toda la sección (título + tabla + gráfico) cabe en una sola página, evitar partirla
        if (hSeccion <= CONTENT_BOTTOM - CONTENT_TOP) {
            asegurarEspacio(hSeccion);
        } else {
            asegurarEspacio((subtitulo ? 24 : 16) + hTabla);
        }

        cursorY = dibujarTituloSeccion(doc, cursorY, titulo, subtitulo);
        autoTable(doc, {
            startY: cursorY,
            margin: marginAutoTable,
            rowPageBreak: 'avoid',
            head: [[colNombre, 'Monto (COP)', '% del total'].map(limpiar)],
            body: body.map((r) => r.map(limpiar)),
            foot: foot.map((r) => r.map(limpiar)),
            showFoot: 'lastPage',
            theme: 'grid',
            styles: {
                font: 'helvetica',
                fontSize: 8,
                textColor: COLOR_TEXTO,
                lineColor: COLOR_BORDE,
                lineWidth: 0.4,
                cellPadding: 3.8,
                valign: 'middle',
            },
            headStyles: {
                fillColor: COLOR_NAVY,
                textColor: [255, 255, 255],
                fontStyle: 'bold',
            },
            footStyles: {
                fillColor: COLOR_FONDO_SUAVE,
                textColor: COLOR_NAVY,
                fontStyle: 'bold',
            },
            didParseCell: (hookData) => {
                if (hookData.section === 'foot' && hookData.column.index >= 1) {
                    hookData.cell.styles.halign = 'right';
                }
            },
            columnStyles: {
                0: { cellWidth: colW[0] },
                1: { cellWidth: colW[1], halign: 'right', fontStyle: 'bold', textColor: COLOR_NAVY },
                2: { cellWidth: colW[2], halign: 'right' },
            },
        });
        cursorY = doc.lastAutoTable.finalY + 10;

        asegurarEspacio(hGrafico);
        cursorY = dibujarGraficoBarras(doc, cursorY, itemsGrafico, { colorHex, anchoUtil }) + 6;
    };

    // ── 2. GASTO POR CONCEPTO ────────────────────────────────────────────────
    const conceptosItems = (vista.conceptos || [])
        .map((c) => ({
            nombre: c.concepto,
            monto: periodo === 'historico' ? c.historico : c.periodo,
        }))
        .filter((c) => c.monto > 0);
    const totalConceptos = conceptosItems.reduce((acc, c) => acc + c.monto, 0);

    renderizarTablaYGrafico({
        titulo: '2. Gasto por concepto',
        subtitulo: `Distribución del gasto por concepto · ${etiquetaPeriodo}`,
        colNombre: 'Concepto',
        items: conceptosItems,
        colorHex: '#1D63C8',
        totalPeriodo: totalConceptos,
        etiquetaTotal: 'TOTAL',
    });

    // ── 3. GASTO POR TÉCNICO (TOP 10) ────────────────────────────────────────
    renderizarTablaYGrafico({
        titulo: '3. Gasto por técnico (Top 10)',
        subtitulo: `Principales técnicos por gasto en el periodo · ${etiquetaPeriodo}`,
        colNombre: 'Técnico',
        items: vista.tecnicos || [],
        colorHex: '#2563EB',
        totalPeriodo: vista.totalGastoEstados,
        etiquetaTotal: 'Subtotal Top 10',
    });

    // ── 4. GASTO POR CIUDAD (TOP 10) ─────────────────────────────────────────
    renderizarTablaYGrafico({
        titulo: '4. Gasto por ciudad (Top 10)',
        subtitulo: `Principales ciudades por gasto en el periodo · ${etiquetaPeriodo}`,
        colNombre: 'Ciudad',
        items: vista.ciudades || [],
        colorHex: '#7C3AED',
        totalPeriodo: vista.totalGastoEstados,
        etiquetaTotal: 'Subtotal Top 10',
    });

    // ── 5. ESTADOS DE VIÁTICOS Y TASA DE RECHAZO ─────────────────────────────
    const colEstW = [122, anchoUtil - 324, 64, 84, 54];
    const bodyEstados = (vista.estadosGasto || []).map((e) => [
        e.label,
        e.descripcion,
        e.cantidad.toLocaleString('es-CO'),
        formatCopPdf(e.monto),
        `${e.porcentaje.toFixed(1)} %`,
    ]);
    const footEstados = [
        [
            'TOTAL GASTO',
            'Suma del gasto válido (cerradas + aprobados activos + pendientes)',
            vista.totalCantEstados.toLocaleString('es-CO'),
            formatCopPdf(vista.totalGastoEstados),
            vista.totalGastoEstados > 0 ? '100.0 %' : '—',
        ],
    ];
    if (vista.estadoRechazado) {
        footEstados.push([
            `${vista.estadoRechazado.label} (aparte)`,
            vista.estadoRechazado.descripcion,
            vista.estadoRechazado.cantidad.toLocaleString('es-CO'),
            formatCopPdf(vista.estadoRechazado.monto),
            'No suma',
        ]);
    }

    const hTasaBox = 38;
    const itemsEstadosGrafico = (vista.estados || []).map((e) => ({
        nombre: e.label,
        monto: e.monto,
        color: e.color,
        pct: vista.baseTasaRechazo > 0 ? (e.monto / vista.baseTasaRechazo) * 100 : 0,
    }));
    const hGrafEst = itemsEstadosGrafico.length ? calcularAlturaGraficoBarras(itemsEstadosGrafico.length) : 20;
    const hTablaEst = itemsEstadosGrafico.length
        ? estimarAlturaTabla(doc, {
            head: [['Estado', 'Qué significa', 'N.º de viáticos', 'Monto (COP)', '% del total']],
            body: bodyEstados,
            foot: footEstados,
            colWidths: colEstW,
            fontSize: 7.5,
        })
        : 20;
    const hSec5 = 24 + hTasaBox + 10 + hGrafEst + 8 + hTablaEst + 18;

    if (hSec5 <= CONTENT_BOTTOM - CONTENT_TOP) {
        asegurarEspacio(hSec5);
    } else {
        asegurarEspacio(24 + hTasaBox + 10 + hGrafEst);
    }

    cursorY = dibujarTituloSeccion(
        doc,
        cursorY,
        '5. Estados de viáticos y tasa de rechazo',
        `Distribución del dinero por estado · ${etiquetaPeriodo}`
    );

    if (!vista.estados || vista.estados.length === 0) {
        doc.setFont('helvetica', 'italic');
        doc.setFontSize(8.5);
        doc.setTextColor(...COLOR_MUTED);
        doc.text('Sin gasto en el periodo.', MARGEN_X, cursorY + 4);
        cursorY += 22;
    } else {
        // Recuadro destacado de tasa de rechazo
        doc.setFillColor(...COLOR_ROJO_FONDO);
        doc.setDrawColor(254, 202, 202);
        doc.setLineWidth(0.5);
        doc.roundedRect(MARGEN_X, cursorY, anchoUtil, hTasaBox, 4, 4, 'FD');

        const textoTasa = vista.tasaRechazo === null
            ? '—'
            : `${vista.tasaRechazo.toFixed(1)} % del dinero reportado fue rechazado`;
        const textoBase = vista.tasaRechazo === null
            ? 'Sin datos reportados en el periodo'
            : `calculado sobre ${formatCopPdf(vista.baseTasaRechazo)} (cerradas + activas + rechazado · ${vista.cantRechazados} rechazado(s), ${formatCopPdf(vista.rechazado)})`;

        doc.setFont('helvetica', 'bold');
        doc.setFontSize(10);
        doc.setTextColor(...COLOR_ROJO);
        doc.text(limpiar(textoTasa), MARGEN_X + 10, cursorY + 15);

        doc.setFont('helvetica', 'normal');
        doc.setFontSize(7.8);
        doc.setTextColor(...COLOR_ROJO_TEXTO);
        doc.text(limpiar(textoBase), MARGEN_X + 10, cursorY + 29);
        cursorY += hTasaBox + 10;

        // Gráfico de barras por estado
        cursorY = dibujarGraficoBarras(doc, cursorY, itemsEstadosGrafico, {
            colorPorItem: true,
            anchoUtil,
        });

        // Verificar que la tabla completa quepa en la página actual
        asegurarEspacio(hTablaEst + 12);

        const idxRechazado = vista.estadoRechazado ? footEstados.length - 1 : -1;
        autoTable(doc, {
            startY: cursorY,
            margin: marginAutoTable,
            rowPageBreak: 'avoid',
            head: [['Estado', 'Qué significa', 'N.º de viáticos', 'Monto (COP)', '% del total'].map(limpiar)],
            body: bodyEstados.map((r) => r.map(limpiar)),
            foot: footEstados.map((r) => r.map(limpiar)),
            showFoot: 'lastPage',
            theme: 'grid',
            styles: {
                font: 'helvetica',
                fontSize: 7.5,
                textColor: COLOR_TEXTO,
                lineColor: COLOR_BORDE,
                lineWidth: 0.4,
                cellPadding: 3.5,
                valign: 'middle',
            },
            headStyles: {
                fillColor: COLOR_NAVY,
                textColor: [255, 255, 255],
                fontStyle: 'bold',
                fontSize: 7.5,
            },
            footStyles: {
                fillColor: COLOR_FONDO_SUAVE,
                textColor: COLOR_NAVY,
                fontStyle: 'bold',
                fontSize: 7.5,
            },
            didParseCell: (hookData) => {
                if (hookData.section === 'foot') {
                    if (hookData.column.index >= 2) {
                        hookData.cell.styles.halign = 'right';
                    }
                    if (idxRechazado >= 0 && hookData.row.index === idxRechazado) {
                        hookData.cell.styles.fillColor = COLOR_ROJO_FONDO;
                        hookData.cell.styles.textColor = COLOR_ROJO_TEXTO;
                    }
                }
            },
            columnStyles: {
                0: { cellWidth: colEstW[0], fontStyle: 'bold', textColor: COLOR_NAVY },
                1: { cellWidth: colEstW[1], textColor: COLOR_MUTED },
                2: { cellWidth: colEstW[2], halign: 'right' },
                3: { cellWidth: colEstW[3], halign: 'right', fontStyle: 'bold', textColor: COLOR_NAVY },
                4: { cellWidth: colEstW[4], halign: 'right' },
            },
        });
        cursorY = doc.lastAutoTable.finalY + 8;

        if (Math.abs(vista.diferenciaKpi) >= 1) {
            asegurarEspacio(26);
            doc.setFont('helvetica', 'normal');
            doc.setFontSize(7.5);
            doc.setTextColor(...COLOR_MUTED);
            const notaDiff = `Diferencia de ${formatCopPdf(vista.diferenciaKpi)} frente al KPI "Gasto total desde el día cero" (${formatCopPdf(data.total_gasto)}): corresponde a carpetas cerradas sin mes asignado en el resumen histórico.`;
            const linesDiff = doc.splitTextToSize(limpiar(notaDiff), anchoUtil);
            doc.text(linesDiff, MARGEN_X, cursorY + 4);
            cursorY += linesDiff.length * 10 + 6;
        }
    }

    // ── NOTA FINAL CORTA ─────────────────────────────────────────────────────
    asegurarEspacio(26);
    cursorY += 6;
    doc.setFont('times', 'italic');
    doc.setFontSize(8.5);
    doc.setTextColor(...COLOR_MUTED);
    doc.text(
        limpiar('Cifras en pesos colombianos (COP). Información generada automáticamente desde la plataforma GS-Viáticos.'),
        MARGEN_X,
        cursorY
    );

    // ── ESTAMPAR PAPELERÍA EN TODAS LAS PÁGINAS ──────────────────────────────
    const totalPaginas = doc.getNumberOfPages();
    for (let pag = 1; pag <= totalPaginas; pag++) {
        doc.setPage(pag);
        dibujarPapeleria(doc, pag, totalPaginas);
    }

    const etiquetaArchivo = periodo === 'historico' ? 'Historico' : periodo;
    doc.save(`Informe_Viaticos_${etiquetaArchivo}_${fechaIso}.pdf`);
}
