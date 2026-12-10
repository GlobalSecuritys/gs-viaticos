import api from './api';

/**
 * Obtiene las planillas de inventario con sus conteos reales desde el kardex.
 */
export async function listarPlanillas({ incluirInactivas = false } = {}) {
  const res = await api.get('/inventario/planillas', {
    params: incluirInactivas ? { incluir_inactivas: true } : {},
  });
  return res.data; // Array de PlanillaResponse
}

/**
 * Crea una nueva planilla de inventario (solo admin).
 */
export async function crearPlanilla(datos) {
  const res = await api.post('/inventario/planillas', datos);
  return res.data;
}

/**
 * Obtiene el contenido del archivo Excel en el servidor (con hojas y filas de la hoja solicitada).
 */
export async function obtenerDatosExcel({
  hoja,
  limit = 50,
  offset = 0,
  planilla_id,
  planilla_nombre,
  archivo,
  serial_filtro,
  fila_filtro,
  q,
  estado,
} = {}) {
  const params = {};
  if (hoja) params.hoja = hoja;
  if (limit) params.limit = limit;
  if (offset !== undefined && offset !== null && offset > 0) params.offset = offset;
  if (planilla_id) params.planilla_id = planilla_id;
  if (planilla_nombre) params.planilla_nombre = planilla_nombre;
  if (archivo) params.archivo = archivo;
  if (serial_filtro) params.serial_filtro = serial_filtro;
  if (fila_filtro !== undefined && fila_filtro !== null) params.fila_filtro = fila_filtro;
  if (q && q.trim()) params.q = q.trim();
  if (estado && estado !== 'todos') params.estado = estado;

  const res = await api.get('/inventario/excel', { params });
  return res.data;
}

/**
 * Realiza una búsqueda progresiva sobre las filas del Excel según los criterios provistos.
 */
export async function buscarEnExcel({ hoja, serial, oficina, tecnico, fecha, planilla_id, planilla_nombre, archivo } = {}) {
  const params = {};
  if (hoja) params.hoja = hoja;
  if (serial && serial.trim()) params.serial = serial.trim();
  if (oficina && oficina.trim()) params.oficina = oficina.trim();
  if (tecnico && tecnico.trim()) params.tecnico = tecnico.trim();
  if (fecha && fecha.trim()) params.fecha = fecha.trim();
  if (planilla_id) params.planilla_id = planilla_id;
  if (planilla_nombre) params.planilla_nombre = planilla_nombre;
  if (archivo) params.archivo = archivo;

  const res = await api.get('/inventario/buscar', { params });
  return res.data;
}

/**
 * Guarda un registro de salida en inventario_salidas_registro.
 */
export async function guardarSalidaRegistro(datos) {
  const res = await api.post('/inventario/salidas', datos);
  return res.data;
}

/**
 * Consulta el histórico de salidas registradas.
 */
export async function listarSalidasRegistradas(limit = 100) {
  const res = await api.get('/inventario/salidas', { params: { limit } });
  return res.data;
}

/**
 * Obtiene la lectura inteligente determinística del estado del inventario.
 * Piloto: activo exclusivamente para CI FR - INVENTARIO MANTENIMIENTO 2026 (planilla_id = 1).
 */
export async function obtenerLecturaInteligente(planillaId = 1) {
  const res = await api.get(`/inventario/planillas/${planillaId}/lectura-inteligente`);
  return res.data;
}

/**
 * Obtiene los 4 indicadores del encabezado y números de las tarjetas de Mantenimiento 2026.
 */
export async function obtenerExcelResumen(planillaId = 1) {
  const res = await api.get(`/inventario/planillas/${planillaId}/excel-resumen`);
  return res.data;
}

/**
 * Obtiene los datos paginados y filtrados de una vista (cantidad_total, salidas, prestamos, compras).
 */
export async function obtenerExcelVista({
  planillaId = 1,
  vista,
  q,
  filtro_estado,
  filtro_tecnico,
  page = 1,
  page_size = 50,
} = {}) {
  const params = { vista, page, page_size };
  if (q && q.trim()) params.q = q.trim();
  if (filtro_estado && filtro_estado.trim()) params.filtro_estado = filtro_estado.trim();
  if (filtro_tecnico && filtro_tecnico.trim()) params.filtro_tecnico = filtro_tecnico.trim();

  const res = await api.get(`/inventario/planillas/${planillaId}/excel-vista`, { params });
  return res.data;
}

/**
 * Obtiene la lista de técnicos activos con préstamos para el slider.
 */
export async function obtenerExcelTecnicos(planillaId = 1) {
  const res = await api.get(`/inventario/planillas/${planillaId}/excel-tecnicos`);
  return res.data;
}

/**
 * Obtiene el detalle de préstamos de un técnico específico.
 */
export async function obtenerExcelDetalleTecnico(planillaId = 1, nombreHoja, { q, page = 1, page_size = 50 } = {}) {
  const params = { page, page_size };
  if (q && q.trim()) params.q = q.trim();
  const hojaEncoded = encodeURIComponent(nombreHoja);
  const res = await api.get(`/inventario/planillas/${planillaId}/excel-tecnicos/${hojaEncoded}`, { params });
  return res.data;
}

/**
 * Obtiene el resumen de indicadores y tarjetas para el menú lateral (drawer) de la planilla.
 */
export async function obtenerResumenMenu(planillaId, { forzar = false } = {}) {
  const res = await api.get(`/inventario/planillas/${planillaId}/resumen-menu`, {
    params: forzar ? { forzar: true } : {},
  });
  return res.data;
}



// ─────────────────────────────────────────────────────────────────────────────
// Endpoints APP-MANAGED (Comware y futuras planillas con fuente='app')
// ─────────────────────────────────────────────────────────────────────────────

/** Catálogo de descripciones únicas con stock y sugerencia de tipo serial. */
export async function obtenerCatalogo(planillaId) {
  const res = await api.get(`/inventario/planillas/${planillaId}/catalogo`);
  return res.data;
}

/** Lista de técnicos que han tenido salidas. */
export async function obtenerTecnicos(planillaId) {
  const res = await api.get(`/inventario/planillas/${planillaId}/tecnicos`);
  return res.data;
}

/** Resumen rápido desde inventario_registros. */
export async function obtenerResumenApp(planillaId) {
  const res = await api.get(`/inventario/planillas/${planillaId}/resumen-app`);
  return res.data;
}

/** Registra una entrada (ingreso a bodega). */
export async function registrarEntrada(planillaId, datos) {
  const res = await api.post(`/inventario/planillas/${planillaId}/entradas`, datos);
  return res.data;
}

/** Registra una salida (despacho). */
export async function registrarSalida(planillaId, datos) {
  const res = await api.post(`/inventario/planillas/${planillaId}/salidas`, datos);
  return res.data;
}

/** Marca salidas pendientes como instaladas. */
export async function registrarInstalacion(planillaId, datos) {
  const res = await api.post(`/inventario/planillas/${planillaId}/salidas/instalar`, datos);
  return res.data;
}

/** Devuelve una salida pendiente a bodega. */
export async function devolverSalida(planillaId, registroId, motivo) {
  const res = await api.post(
    `/inventario/planillas/${planillaId}/salidas/${registroId}/devolver`,
    { registro_id: registroId, motivo }
  );
  return res.data;
}

/** Anula una entrada en stock. */
export async function anularEntrada(planillaId, registroId, motivo) {
  const res = await api.post(
    `/inventario/planillas/${planillaId}/entradas/${registroId}/anular`,
    { registro_id: registroId, motivo }
  );
  return res.data;
}

/** Historial paginado de movimientos. */
export async function obtenerMovimientos(planillaId, { page = 1, page_size = 50 } = {}) {
  const res = await api.get(`/inventario/planillas/${planillaId}/movimientos`, {
    params: { page, page_size },
  });
  return res.data;
}

// ─────────────────────────────────────────────────────────────────────────────
// Excel bajo demanda, Carga Masiva y Dashboard por Planilla
// ─────────────────────────────────────────────────────────────────────────────

/** Descarga el Excel actualizado (vivo o maestro) como archivo .xlsx. */
export async function descargarExcelPlanilla(planillaId, fallbackNombre = 'inventario.xlsx') {
  const res = await api.get(`/inventario/planillas/${planillaId}/excel/descargar`, {
    responseType: 'blob',
  });
  const disposition = res.headers?.['content-disposition'] || '';
  const match = disposition.match(/filename\*?=(?:UTF-8'')?["']?([^"';\n]+)["']?/i);
  const filename = match ? decodeURIComponent(match[1]) : fallbackNombre;

  const url = window.URL.createObjectURL(new Blob([res.data]));
  const link = document.createElement('a');
  link.href = url;
  link.setAttribute('download', filename);
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.URL.revokeObjectURL(url);
  return filename;
}

/** Paso 1 -> 2: sube .xlsx para validar y obtener vista previa (sin modificar inventario). */
export async function previsualizarExcelPlanilla(planillaId, file) {
  const formData = new FormData();
  formData.append('file', file);
  const res = await api.post(`/inventario/planillas/${planillaId}/excel/previsualizar`, formData, {
    headers: { 'Content-Type': 'multipart/form-data' },
    // Sube el archivo, lo analiza completo (colores incluidos) y guarda ~10.000 filas:
    // con el timeout general de 30 s el navegador abandonaba aunque el servidor terminara.
    timeout: 180000,
  });
  return res.data;
}

/**
 * Paso 3: confirma la vista previa por token. El backend responde de inmediato
 * con { estado: 'aplicando' } y aplica el reemplazo en segundo plano.
 */
export async function aplicarExcelPlanilla(planillaId, token) {
  const res = await api.post(`/inventario/planillas/${planillaId}/excel/aplicar`, { token });
  return res.data;
}

/** Estado de una carga en curso: { estado: 'aplicando' | 'aplicada' | 'error', mensaje, resumen, duracion_ms }. */
export async function consultarEstadoCargaExcel(planillaId, token) {
  const res = await api.get(
    `/inventario/planillas/${planillaId}/excel/aplicar/${encodeURIComponent(token)}/estado`,
  );
  return res.data;
}

/** Lista las cargas recientes de Excel de la planilla. */
export async function listarCargasExcel(planillaId) {
  const res = await api.get(`/inventario/planillas/${planillaId}/excel/cargas`);
  return res.data;
}

/** Nombre y color de la planilla (encabezado del dashboard), sin cálculos. */
export async function obtenerInfoPlanilla(planillaId) {
  const res = await api.get(`/inventario/planillas/${planillaId}/info`);
  return res.data;
}

/** Obtiene datos del Dashboard analítico independiente de la planilla. */
export async function obtenerDashboardPlanilla(planillaId, filtros = {}) {
  const params = {};
  if (filtros.desde) params.desde = filtros.desde;
  if (filtros.hasta) params.hasta = filtros.hasta;
  if (filtros.producto) params.producto = filtros.producto;
  if (filtros.tecnico) params.tecnico = filtros.tecnico;
  if (filtros.oficina) params.oficina = filtros.oficina;
  if (filtros.forzar) params.forzar = true;

  // Las planillas basadas en archivo leen su Excel en cada cálculo: margen sobre los 30 s generales
  const res = await api.get(`/inventario/planillas/${planillaId}/dashboard`, { params, timeout: 90000 });
  return res.data;
}

function paramsFiltrosDashboard(filtros = {}) {
  const params = {};
  ['desde', 'hasta', 'producto', 'tecnico', 'oficina'].forEach((k) => {
    if (filtros[k]) params[k] = filtros[k];
  });
  return params;
}

/** Errores del inventario (E01–E15): totales por gravedad y tabla. */
export async function obtenerErroresPlanilla(planillaId, filtros = {}, { forzar = false } = {}) {
  const params = paramsFiltrosDashboard(filtros);
  if (forzar) params.forzar = true;
  const res = await api.get(`/inventario/planillas/${planillaId}/errores`, { params, timeout: 90000 });
  return res.data;
}

/** Filas de un error (paginadas). */
export async function obtenerFilasError(planillaId, codigo, filtros = {}, { offset = 0, limit = 200 } = {}) {
  const params = { ...paramsFiltrosDashboard(filtros), offset, limit };
  const res = await api.get(`/inventario/planillas/${planillaId}/errores/${codigo}`, { params, timeout: 90000 });
  return res.data;
}

/**
 * Descarga el informe único en PDF (dashboard + errores) con los filtros activos.
 * Se genera en el momento de descargar.
 */
export async function descargarInformePdf(planillaId, filtros = {}) {
  try {
    const res = await api.get(`/inventario/planillas/${planillaId}/informe.pdf`, {
      params: paramsFiltrosDashboard(filtros),
      responseType: 'blob',
      timeout: 180000,
    });
    const disp = res.headers?.['content-disposition'] || '';
    const m = disp.match(/filename="?([^";]+)"?/i);
    const nombre = m ? m[1] : 'Informe.pdf';
    const url = URL.createObjectURL(res.data);
    const a = document.createElement('a');
    a.href = url;
    a.download = nombre;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
    return nombre;
  } catch (err) {
    // Con responseType blob el detalle del error llega como Blob: se convierte a JSON
    const data = err?.response?.data;
    if (data instanceof Blob) {
      try {
        err.response.data = JSON.parse(await data.text());
      } catch {
        /* se deja tal cual */
      }
    }
    throw err;
  }
}
