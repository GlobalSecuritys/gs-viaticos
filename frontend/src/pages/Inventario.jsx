import { useCallback, useEffect, useState, useRef } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { useAuth } from '../context/AuthContext';
import { esAdministradorSeccion, tieneAccesoSeccion } from '../utils/permisos';
import { formatApiError } from '../utils/formatError';
import { listarProcesosCalidad } from '../services/calidadProcesos';
import {
  listarPlanillas,
  obtenerDatosExcel,
  buscarEnExcel,
  guardarSalidaRegistro,
  descargarExcelPlanilla,
  listarCargasExcel,
  revertirUltimaCargaExcel,
} from '../services/inventario';
import MantenimientoView from '../components/inventario/mantenimiento/MantenimientoView';
import MenuLateralInventario from '../components/inventario/MenuLateralInventario';
import ModalEntrada from '../components/inventario/ModalEntrada';
import ModalSalida from '../components/inventario/ModalSalida';
import ModalSubirExcel from '../components/inventario/ModalSubirExcel';
import './Inventario.css';

// Constante para el piloto Mantenimiento 2026
const PLANILLA_PILOTO_EXCEL = 1;

// ── Metadatos visuales por planilla (orden fijo 1-5) ─────────────────────────
const PLANILLA_META = {
  1: { emoji: '🔴', color: 'planilla-red',   etiqueta: 'RTC'          },
  2: { emoji: '🔵', color: 'planilla-blue',  etiqueta: 'RTC'          },
  3: { emoji: '🟢', color: 'planilla-green', etiqueta: 'Mantenimiento' },
  4: { emoji: '🟡', color: 'planilla-gold',  etiqueta: 'Zeus'         },
  5: { emoji: '🏛️', color: 'planilla-navy',  etiqueta: 'General'      },
};

function getMeta(orden) {
  return PLANILLA_META[orden] || { emoji: '📋', color: 'planilla-default', etiqueta: '' };
}

function fmtFechaHoraFija(dateObj = new Date()) {
  const d = dateObj instanceof Date ? dateObj : new Date(dateObj);
  if (Number.isNaN(d.getTime())) return '--/--/---- --:--';
  const dd = String(d.getDate()).padStart(2, '0');
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const yyyy = d.getFullYear();
  const hh = String(d.getHours()).padStart(2, '0');
  const min = String(d.getMinutes()).padStart(2, '0');
  return `${dd}/${mm}/${yyyy} ${hh}:${min}`;
}

export default function Inventario() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { user } = useAuth();
  const puedeEditar = user?.rol === 'superadmin' || esAdministradorSeccion(user, 'IN');
  const puedeVer = puedeEditar || tieneAccesoSeccion(user, 'IN');

  const [rutaFichaIN, setRutaFichaIN] = useState('/calidad-de-procesos');
  const [feedback, setFeedback] = useState('');
  const [error, setError] = useState('');

  // ── Planillas (home) ──────────────────────────────────────────────────────
  const [planillas, setPlanillas] = useState([]);
  const [cargandoPlanillas, setCargandoPlanillas] = useState(false);
  const [planillaSeleccionada, setPlanillaSeleccionada] = useState(null); // null = home

  // ── Menú Excel dropdown, Subir Excel y Reversión ──────────────────────────
  const [menuExcelAbierto, setMenuExcelAbierto] = useState(false);
  const menuExcelRef = useRef(null);
  const [modalSubirExcel, setModalSubirExcel] = useState(false);
  const [modalRevertir, setModalRevertir] = useState(false);
  const [revirtiendo, setRevirtiendo] = useState(false);
  const [cargasInfo, setCargasInfo] = useState({ tiene_revertible: false, cargas: [] });
  const [descargandoExcel, setDescargandoExcel] = useState(false);
  const [ultimaActualizacion, setUltimaActualizacion] = useState('');
  const [alertaQuery, setAlertaQuery] = useState(null); // { serial, fila } desde Dashboard

  // ── Piloto Lectura Inteligente (exclusivo Mantenimiento 2026: planilla_id = 1) ─
  const [lecturaInteligente, setLecturaInteligente] = useState(null);
  const [cargandoLectura] = useState(false);
  // ── Stock por producto: filtros UI ──────────────────────────────────────────
  const [busquedaProducto, setBusquedaProducto] = useState('');
  const [filtroStockProductos, setFiltroStockProductos] = useState('con_stock'); // 'con_stock' | 'sin_stock' | 'todos'

  // ── Vista activa: 'excel' | 'buscar' | 'salida' (dentro de una planilla) ─
  const [vistaActiva, setVistaActiva] = useState('excel');

  // ── Datos Excel (paginados en servidor) ───────────────────────────────────
  const [cargandoExcel, setCargandoExcel] = useState(false);
  const [excelData, setExcelData] = useState({
    existe: false,
    archivo: '',
    hojas: [],
    hojas_meta: {},
    hoja_activa: null,
    hoja_vacia: false,
    columnas: [],
    total_filas: 0,
    limit: 50,
    offset: 0,
    filas: [],
    mensaje: null,
  });
  const [hojaSeleccionada, setHojaSeleccionada] = useState('');

  // Paginación y filtros en servidor (50/100 filas por página)
  const [limitPag, setLimitPag] = useState(50);
  const [paginaActual, setPaginaActual] = useState(1);
  const [busquedaInput, setBusquedaInput] = useState('');
  const [busquedaAplicada, setBusquedaAplicada] = useState('');
  const [estadoFiltro, setEstadoFiltro] = useState('todos'); // 'todos' | 'bodega' | 'salida' | 'prestamo'

  // ── Formulario 1: Buscar equipo ───────────────────────────────────────────
  const [formBuscar, setFormBuscar] = useState({ serial: '', oficina: '', tecnico: '', fecha: '' });
  const [busquedaEjecutada, setBusquedaEjecutada] = useState(false);
  const [buscando, setBuscando] = useState(false);
  const [resultadosBusqueda, setResultadosBusqueda] = useState([]);
  const [avisoBusqueda, setAvisoBusqueda] = useState('');

  // ── Formulario 2: Salida ──────────────────────────────────────────────────
  const [formSalida, setFormSalida] = useState({
    orden: '',
    oficina_instalada: '',
    fecha: new Date().toISOString().split('T')[0],
  });
  const [guardandoSalida, setGuardandoSalida] = useState(false);
  const [mensajeExitoSalida, setMensajeExitoSalida] = useState('');
  const [refreshMenuCounter, setRefreshMenuCounter] = useState(0);

  // ── Modales Entrada / Salida (app-managed) ────────────────────────────────
  const PLANILLA_COMWARE_ID = 2;
  const esAppManaged = planillaSeleccionada?.fuente === 'app' || planillaSeleccionada?.id === PLANILLA_COMWARE_ID;
  const [modalEntradaAbierto, setModalEntradaAbierto] = useState(false);
  const [modalSalidaAbierto, setModalSalidaAbierto] = useState(false);
  const [toastMsg, setToastMsg] = useState('');

  const mostrarToast = (msg) => {
    setToastMsg(msg);
    setTimeout(() => setToastMsg(''), 4000);
  };

  // Cerrar dropdown Excel al hacer clic fuera
  useEffect(() => {
    const onDocClick = (e) => {
      if (menuExcelRef.current && !menuExcelRef.current.contains(e.target)) {
        setMenuExcelAbierto(false);
      }
    };
    document.addEventListener('mousedown', onDocClick);
    return () => document.removeEventListener('mousedown', onDocClick);
  }, []);

  const cargarHistorialCargas = useCallback(async (pid) => {
    if (!pid) return;
    try {
      const resp = await listarCargasExcel(pid);
      setCargasInfo(resp);
    } catch {
      setCargasInfo({ tiene_revertible: false, cargas: [] });
    }
  }, []);

  // ── Cargar ficha SGC para botón Volver ────────────────────────────────────
  useEffect(() => {
    listarProcesosCalidad()
      .then((procesos) => {
        const proceso = procesos.find((p) => p.codigo === 'IN');
        if (proceso) setRutaFichaIN('/calidad-de-procesos/proceso/' + proceso.id);
      })
      .catch(() => {});
  }, []);

  // ── Cargar planillas al montar (y refrescar conteos de tarjetas/encabezado) ─
  const cargarPlanillas = useCallback(async () => {
    if (!puedeVer) return;
    setCargandoPlanillas(true);
    setError('');
    try {
      const data = await listarPlanillas();
      setPlanillas(data);
      setPlanillaSeleccionada((prev) => {
        if (!prev) return prev;
        const actualizada = data.find((p) => p.id === prev.id);
        return actualizada ? { ...prev, ...actualizada } : prev;
      });
    } catch (err) {
      setError(formatApiError(err, 'No se pudieron cargar las planillas de inventario.'));
    } finally {
      setCargandoPlanillas(false);
    }
  }, [puedeVer]);

  useEffect(() => {
    cargarPlanillas();
  }, [cargarPlanillas]);

  // ── Cargar página del Excel en servidor (50 / 100 filas) ─────────────────
  const cargarExcel = useCallback(async (hoja = '', planilla = null, opts = {}) => {
    const pl = planilla || planillaSeleccionada;
    if (!pl) return;
    const lim = opts.limit ?? limitPag;
    const pag = opts.pagina ?? paginaActual;
    const qVal = opts.q !== undefined ? opts.q : busquedaAplicada;
    const estVal = opts.estado !== undefined ? opts.estado : estadoFiltro;

    setCargandoExcel(true);
    setError('');
    try {
      const data = await obtenerDatosExcel({
        hoja,
        limit: lim,
        offset: Math.max(0, (pag - 1) * lim),
        q: qVal,
        estado: estVal,
        planilla_id: pl.id,
        planilla_nombre: pl.nombre,
        serial_filtro: opts.serial,
        fila_filtro: opts.fila,
      });
      setExcelData(data);
      if (data.hoja_activa) setHojaSeleccionada(data.hoja_activa);
      setUltimaActualizacion(fmtFechaHoraFija());
    } catch (err) {
      setError(formatApiError(err, 'No se pudo leer el archivo Excel en el servidor.'));
    } finally {
      setCargandoExcel(false);
    }
  }, [planillaSeleccionada, limitPag, paginaActual, busquedaAplicada, estadoFiltro]);

  const handleEntradaExito = (_resumen, mensaje) => {
    setModalEntradaAbierto(false);
    mostrarToast(mensaje || 'Entrada registrada correctamente.');
    setRefreshMenuCounter((c) => c + 1);
    if (planillaSeleccionada) {
      cargarExcel(hojaSeleccionada, planillaSeleccionada);
    }
    cargarPlanillas();
  };

  const handleSalidaExito = (_resumen, mensaje) => {
    setModalSalidaAbierto(false);
    mostrarToast(mensaje || 'Salida registrada correctamente.');
    setRefreshMenuCounter((c) => c + 1);
    if (planillaSeleccionada) {
      cargarExcel(hojaSeleccionada, planillaSeleccionada);
    }
    cargarPlanillas();
  };

  const handleSubirExcelExito = (resp) => {
    setModalSubirExcel(false);
    mostrarToast(resp?.mensaje || 'Excel actualizado correctamente.');
    setRefreshMenuCounter((c) => c + 1);
    setPaginaActual(1);
    setBusquedaInput('');
    setBusquedaAplicada('');
    setEstadoFiltro('todos');
    if (planillaSeleccionada) {
      cargarExcel('', planillaSeleccionada, { pagina: 1, q: '', estado: 'todos' });
      cargarHistorialCargas(planillaSeleccionada.id);
    }
    cargarPlanillas();
  };

  const handleDescargarExcel = async () => {
    if (!planillaSeleccionada || descargandoExcel) return;
    setMenuExcelAbierto(false);
    setDescargandoExcel(true);
    try {
      await descargarExcelPlanilla(
        planillaSeleccionada.id,
        `${planillaSeleccionada.nombre || 'inventario'}.xlsx`
      );
      mostrarToast('Descarga de Excel iniciada.');
    } catch (err) {
      setError(formatApiError(err, 'No se pudo descargar el Excel de la planilla.'));
    } finally {
      setDescargandoExcel(false);
    }
  };

  const handleConfirmarRevertir = async () => {
    if (!planillaSeleccionada || revirtiendo) return;
    setRevirtiendo(true);
    try {
      const resp = await revertirUltimaCargaExcel(planillaSeleccionada.id);
      setModalRevertir(false);
      mostrarToast(resp?.mensaje || 'Carga revertida correctamente.');
      setRefreshMenuCounter((c) => c + 1);
      setPaginaActual(1);
      cargarExcel('', planillaSeleccionada, { pagina: 1 });
      cargarHistorialCargas(planillaSeleccionada.id);
      cargarPlanillas();
    } catch (err) {
      setError(formatApiError(err, 'No se pudo revertir la última carga.'));
    } finally {
      setRevirtiendo(false);
    }
  };

  // Cargar historial de cargas una sola vez al seleccionar planilla (sin polling)
  const planillaSelId = planillaSeleccionada?.id;
  useEffect(() => {
    if (!planillaSelId) return;
    cargarHistorialCargas(planillaSelId);
  }, [planillaSelId, cargarHistorialCargas]);

  // Abrir planilla automáticamente si viene ?planilla=<id> (ej. clic en alerta del Dashboard)
  useEffect(() => {
    const pidParam = Number(searchParams.get('planilla'));
    if (!pidParam || planillas.length === 0) return;
    const encontrada = planillas.find((p) => p.id === pidParam);
    if (!encontrada) return;
    const serialParam = searchParams.get('serial') || '';
    const filaParam = searchParams.get('fila') ? Number(searchParams.get('fila')) : null;

    setPlanillaSeleccionada(encontrada);
    setMenuExcelAbierto(false);
    setPaginaActual(1);
    setEstadoFiltro('todos');

    if (encontrada.id === PLANILLA_PILOTO_EXCEL) {
      setVistaActiva('mantenimiento');
      setSearchParams({}, { replace: true });
      return;
    }

    setVistaActiva('excel');
    if (serialParam || filaParam !== null) {
      setAlertaQuery({ serial: serialParam || null, fila: filaParam });
      if (encontrada.fuente === 'app') {
        setBusquedaInput('');
        setBusquedaAplicada('');
        cargarExcel('', encontrada, { pagina: 1, q: '', estado: 'todos', serial: serialParam || undefined, fila: filaParam ?? undefined });
      } else {
        const qVal = serialParam || String(filaParam || '');
        setBusquedaInput(qVal);
        setBusquedaAplicada(qVal);
        cargarExcel('', encontrada, { pagina: 1, q: qVal, estado: 'todos' });
      }
    } else {
      setAlertaQuery(null);
      setBusquedaInput('');
      setBusquedaAplicada('');
      cargarExcel('', encontrada, { pagina: 1, q: '', estado: 'todos' });
    }
    // Limpiar query params tras aplicarlos para no sobreescribir navegación manual luego
    setSearchParams({}, { replace: true });
  }, [searchParams, planillas, cargarExcel, setSearchParams]);

  const cambiarHoja = (nombreHoja) => {
    setHojaSeleccionada(nombreHoja);
    setPaginaActual(1);
    cargarExcel(nombreHoja, planillaSeleccionada, { pagina: 1 });
  };

  const handleEjecutarBusquedaTabla = (e) => {
    if (e) e.preventDefault();
    const qNorm = busquedaInput.trim();
    setBusquedaAplicada(qNorm);
    setPaginaActual(1);
    cargarExcel(hojaSeleccionada, planillaSeleccionada, { pagina: 1, q: qNorm });
  };

  const handleCambiarEstadoFiltro = (nuevoEstado) => {
    setEstadoFiltro(nuevoEstado);
    setPaginaActual(1);
    cargarExcel(hojaSeleccionada, planillaSeleccionada, { pagina: 1, estado: nuevoEstado });
  };

  const handleCambiarLimitPag = (nuevoLim) => {
    const limNum = Number(nuevoLim) || 50;
    setLimitPag(limNum);
    setPaginaActual(1);
    cargarExcel(hojaSeleccionada, planillaSeleccionada, { pagina: 1, limit: limNum });
  };

  const handleCambiarPagina = (nuevaPag) => {
    setPaginaActual(nuevaPag);
    cargarExcel(hojaSeleccionada, planillaSeleccionada, { pagina: nuevaPag });
  };

  // ── Abrir una planilla ────────────────────────────────────────────────────
  const abrirPlanilla = (planilla) => {
    setPlanillaSeleccionada(planilla);
    setVistaActiva('excel');
    setPaginaActual(1);
    setLimitPag(50);
    setBusquedaInput('');
    setBusquedaAplicada('');
    setEstadoFiltro('todos');
    setAlertaQuery(null);
    setMenuExcelAbierto(false);
    // Piloto: Mantenimiento 2026 utiliza la nueva vista optimizada sin carga anticipada de tablas
    if (planilla.id === PLANILLA_PILOTO_EXCEL) {
      setVistaActiva('mantenimiento');
      setLecturaInteligente(null);
      return;
    }

    setVistaActiva('excel');
    cargarExcel('', planilla, { pagina: 1, limit: 50, q: '', estado: 'todos' });
    setLecturaInteligente(null);
  };

  const volverAlHome = () => {
    setPlanillaSeleccionada(null);
    setLecturaInteligente(null);
    setVistaActiva('excel');
    setAlertaQuery(null);
    setMenuExcelAbierto(false);
    setError('');
    setFeedback('');
    cargarPlanillas(); // Refrescar conteos
  };

  // ── Búsqueda ──────────────────────────────────────────────────────────────
  const handleBuscar = async (e) => {
    if (e) e.preventDefault();
    setAvisoBusqueda('');
    setError('');
    const tieneAlMenosUno =
      formBuscar.serial.trim() || formBuscar.oficina.trim() ||
      formBuscar.tecnico.trim() || formBuscar.fecha.trim();
    if (!tieneAlMenosUno) {
      setAvisoBusqueda('Por favor diligencia al menos un campo para realizar la búsqueda.');
      return;
    }
    setBuscando(true);
    setBusquedaEjecutada(true);
    try {
      const resp = await buscarEnExcel({
        hoja: hojaSeleccionada,
        serial: formBuscar.serial,
        oficina: formBuscar.oficina,
        tecnico: formBuscar.tecnico,
        fecha: formBuscar.fecha,
        planilla_id: planillaSeleccionada?.id,
        planilla_nombre: planillaSeleccionada?.nombre,
      });
      setResultadosBusqueda(resp.resultados || []);
    } catch (err) {
      setError(formatApiError(err, 'Error al buscar en el inventario.'));
    } finally {
      setBuscando(false);
    }
  };

  const irASalidaDesdeFila = (fila) => {
    setFormBuscar((prev) => ({
      ...prev,
      serial: fila['Serial'] || fila['SERIAL'] || fila['ID. EQUIPO'] || fila['Código'] || prev.serial,
      oficina: fila['Oficina'] || fila['OFICINA'] || fila['Destino'] || fila['Sede'] || prev.oficina,
      tecnico: fila['Técnico'] || fila['TECNICO'] || fila['Responsable'] || prev.tecnico,
      fecha: fila['Fecha'] || fila['FECHA'] || prev.fecha,
    }));
    setVistaActiva('salida');
  };

  // ── Guardar Salida ────────────────────────────────────────────────────────
  const handleGuardarSalida = async (e) => {
    if (e) e.preventDefault();
    setError('');
    setMensajeExitoSalida('');
    setGuardandoSalida(true);
    try {
      await guardarSalidaRegistro({
        serial: formBuscar.serial || null,
        oficina: formBuscar.oficina || null,
        tecnico: formBuscar.tecnico || null,
        fecha_busqueda: formBuscar.fecha || null,
        orden: formSalida.orden || null,
        oficina_instalada: formSalida.oficina_instalada || null,
        fecha: formSalida.fecha || null,
      });
      setMensajeExitoSalida('✓ Registro de salida guardado correctamente.');
      setFormSalida({ orden: '', oficina_instalada: '', fecha: new Date().toISOString().split('T')[0] });
      setRefreshMenuCounter((c) => c + 1);
    } catch (err) {
      setError(formatApiError(err, 'No se pudo guardar el registro de salida.'));
    } finally {
      setGuardandoSalida(false);
    }
  };

  // ── Sin permisos ──────────────────────────────────────────────────────────
  if (!puedeVer) {
    return (
      <div className="sgc-inv-panel">
        <header className="sgc-inv-panel-header">
          <button type="button" className="sgc-inv-btn sgc-inv-btn--ghost" onClick={() => navigate(rutaFichaIN)}>
            ← Mapa SGC
          </button>
          <div>
            <h1 className="sgc-inv-title">Inventario</h1>
            <p className="sgc-inv-subtitle">Inventario (IN)</p>
          </div>
        </header>
        <p className="sgc-inv-vacio">
          No tienes permisos sobre el proceso Inventario (IN). Solicítalos al Administrador del Mapa de Procesos SGC.
        </p>
      </div>
    );
  }

  // ═══════════════════════════════════════════════════════════════════════════
  // VISTA HOME: 5 TARJETAS DE PLANILLA
  // ═══════════════════════════════════════════════════════════════════════════
  if (!planillaSeleccionada) {
    return (
      <div className="sgc-inv-panel">
        {/* ── Encabezado ── */}
        <header className="sgc-inv-panel-header">
          <button
            type="button"
            className="sgc-inv-btn sgc-inv-btn--ghost sgc-inv-btn--sm"
            onClick={() => navigate(rutaFichaIN)}
          >
            ← Mapa SGC
          </button>
          <div className="sgc-inv-header-text">
            <h1 className="sgc-inv-title">Inventario General</h1>
            <p className="sgc-inv-subtitle">
              Proceso Inventario (IN) · Selecciona una planilla para gestionar su stock
            </p>
          </div>
        </header>

        {/* ── Avisos globales ── */}
        {feedback && <div className="sgc-inv-alerta sgc-inv-alerta--ok">{feedback}</div>}
        {error && <div className="sgc-inv-alerta sgc-inv-alerta--err">{error}</div>}

        {/* ── Grid de tarjetas ── */}
        {cargandoPlanillas ? (
          <div className="sgc-inv-cargando-box">
            <div className="sgc-inv-spinner" />
            <p>Cargando planillas de inventario...</p>
          </div>
        ) : planillas.length === 0 ? (
          <div className="sgc-inv-vacio-box">
            <span className="sgc-inv-vacio-icono">📋</span>
            <h3>No hay planillas configuradas</h3>
            <p>El servidor aún no ha sembrado las planillas. Reinicia el backend.</p>
            <button type="button" className="sgc-inv-btn sgc-inv-btn--primary" onClick={cargarPlanillas}>
              Reintentar
            </button>
          </div>
        ) : (
          <>
            <div className="sgc-inv-planillas-grid">
              {planillas.map((planilla) => {
                const meta = getMeta(planilla.orden);
                return (
                  <button
                    key={planilla.id}
                    type="button"
                    className={`sgc-inv-planilla-card sgc-inv-planilla-card--${meta.color}`}
                    onClick={() => abrirPlanilla(planilla)}
                    aria-label={`Abrir planilla ${planilla.nombre}`}
                  >
                    <div className="sgc-inv-card-accent" />
                    <div className="sgc-inv-card-body">
                      <div className="sgc-inv-card-emoji">{meta.emoji}</div>
                      {meta.etiqueta && (
                        <span className="sgc-inv-card-etiqueta">{meta.etiqueta}</span>
                      )}
                      <h2 className="sgc-inv-card-nombre">{planilla.nombre}</h2>
                      {planilla.descripcion && (
                        <p className="sgc-inv-card-desc">{planilla.descripcion}</p>
                      )}
                      <div className="sgc-inv-card-stats">
                        <div className="sgc-inv-card-stat">
                          <span className="sgc-inv-card-stat-num">{planilla.total_items ?? 0}</span>
                          <span className="sgc-inv-card-stat-lbl">ítems</span>
                        </div>
                        <div className="sgc-inv-card-stat-sep" />
                        <div className="sgc-inv-card-stat">
                          <span className="sgc-inv-card-stat-num">{planilla.total_unidades ?? 0}</span>
                          <span className="sgc-inv-card-stat-lbl">unidades</span>
                        </div>
                      </div>
                      <div className="sgc-inv-card-cta">
                        Abrir planilla →
                      </div>
                    </div>
                  </button>
                );
              })}
            </div>

            {/* Fila de resumen total */}
            <div className="sgc-inv-home-totales">
              <span className="sgc-inv-home-total-item">
                <strong>{planillas.reduce((s, p) => s + (p.total_items ?? 0), 0)}</strong> ítems totales
              </span>
              <span className="sgc-inv-home-total-sep">·</span>
              <span className="sgc-inv-home-total-item">
                <strong>{planillas.reduce((s, p) => s + (p.total_unidades ?? 0), 0)}</strong> unidades en stock
              </span>
              <span className="sgc-inv-home-total-sep">·</span>
              <span className="sgc-inv-home-total-item">
                <strong>{planillas.length}</strong> planillas activas
              </span>
              <button
                type="button"
                className="sgc-inv-btn sgc-inv-btn--ghost sgc-inv-btn--sm sgc-inv-home-refresh"
                onClick={cargarPlanillas}
                title="Actualizar conteos"
              >
                ↺ Actualizar
              </button>
            </div>
          </>
        )}
      </div>
    );
  }

  // ═══════════════════════════════════════════════════════════════════════════
  // VISTA DETALLE: DENTRO DE UNA PLANILLA (Excel / Búsqueda / Salida)
  // ═══════════════════════════════════════════════════════════════════════════
  if (planillaSeleccionada.id === PLANILLA_PILOTO_EXCEL) {
    return (
      <div className="sgc-inv-panel">
        <MantenimientoView
          planilla={planillaSeleccionada}
          onVolver={volverAlHome}
        />
      </div>
    );
  }

  const metaActiva = getMeta(planillaSeleccionada.orden);

  return (
    <div className="sgc-inv-panel">
      {/* ── Encabezado con breadcrumb ── */}
      <header className="sgc-inv-panel-header">
        <button
          type="button"
          className="sgc-inv-btn sgc-inv-btn--ghost sgc-inv-btn--sm"
          onClick={volverAlHome}
        >
          ← Planillas
        </button>
        <div className="sgc-inv-header-text">
          <h1 className="sgc-inv-title">
            {metaActiva.emoji} {planillaSeleccionada.nombre}
          </h1>
          <p className="sgc-inv-subtitle">
            Inventario (IN) · {planillaSeleccionada.total_items ?? 0} ítems ·{' '}
            {planillaSeleccionada.total_unidades ?? 0} unidades en stock
          </p>
        </div>
      </header>

      {/* ── Avisos globales ── */}
      {feedback && <div className="sgc-inv-alerta sgc-inv-alerta--ok">{feedback}</div>}
      {error && <div className="sgc-inv-alerta sgc-inv-alerta--err">{error}</div>}

      {/* ══════════════════════════════════════════════════════════════════════
           PILOTO: STOCK ACTUAL POR PRODUCTO
           Exclusivo para CI FR - INVENTARIO MANTENIMIENTO 2026 (planilla_id = 1)
           Datos 100% provenientes del backend — sin valores hardcodeados.
      ══════════════════════════════════════════════════════════════════════ */}
      {planillaSeleccionada?.id === 1 && (
        <section className="sgc-stock-section" aria-label="Stock actual por producto">
          {/* ── Encabezado de la sección ── */}
          <div className="sgc-stock-section-header">
            <div className="sgc-stock-section-title-row">
              <span className="sgc-stock-section-icon">📦</span>
              <h2 className="sgc-stock-section-title">Stock actual por producto</h2>
              <span className="sgc-stock-section-badge">Piloto · Lectura Inteligente</span>
            </div>
            <p className="sgc-stock-section-subtitle">
              Datos calculados determinísticamente desde las fuentes de inventario Kardex y Legacy.
            </p>
          </div>

          {cargandoLectura ? (
            <div className="sgc-stock-loading">
              <div className="sgc-inv-spinner" />
              <span>Analizando fuentes determinísticas del inventario...</span>
            </div>
          ) : lecturaInteligente ? (() => {
            const stock = lecturaInteligente.stock_por_producto;
            const productosCon = stock?.productos ?? [];
            const productosSin = stock?.productos_sin_stock ?? [];
            const totalUnidades = stock?.total_unidades ?? 0;
            const totalCon = stock?.total_productos_con_stock ?? productosCon.length;
            const totalSin = stock?.total_productos_sin_stock ?? productosSin.length;
            const totalRefs = stock?.total_referencias ?? (totalCon + totalSin);

            const listaActiva = filtroStockProductos === 'con_stock'
              ? productosCon
              : filtroStockProductos === 'sin_stock'
              ? productosSin
              : [...productosCon, ...productosSin];

            const listaFiltrada = busquedaProducto.trim()
              ? listaActiva.filter(p =>
                  p.nombre.toLowerCase().includes(busquedaProducto.toLowerCase())
                )
              : listaActiva;

            return (
              <>
                {/* ── KPI resumen ── */}
                <div className="sgc-stock-kpi-row">
                  <div className="sgc-stock-kpi">
                    <span className="sgc-stock-kpi-val sgc-stock-kpi-val--green">
                      {Number(totalUnidades).toLocaleString('es-CO')}
                    </span>
                    <span className="sgc-stock-kpi-lbl">Unidades en stock</span>
                  </div>
                  <div className="sgc-stock-kpi">
                    <span className="sgc-stock-kpi-val">{totalCon}</span>
                    <span className="sgc-stock-kpi-lbl">Productos con stock</span>
                  </div>
                  <div className="sgc-stock-kpi">
                    <span className="sgc-stock-kpi-val sgc-stock-kpi-val--muted">{totalSin}</span>
                    <span className="sgc-stock-kpi-lbl">Productos sin stock</span>
                  </div>
                  <div className="sgc-stock-kpi">
                    <span className="sgc-stock-kpi-val">{totalRefs}</span>
                    <span className="sgc-stock-kpi-lbl">Referencias únicas</span>
                  </div>
                </div>

                {/* ── Controles: filtro y búsqueda ── */}
                <div className="sgc-stock-controls">
                  <div className="sgc-stock-pills">
                    <button
                      type="button"
                      className={`sgc-stock-pill ${filtroStockProductos === 'con_stock' ? 'sgc-stock-pill--activa' : ''}`}
                      onClick={() => { setFiltroStockProductos('con_stock'); setBusquedaProducto(''); }}
                    >
                      Con stock ({totalCon})
                    </button>
                    <button
                      type="button"
                      className={`sgc-stock-pill ${filtroStockProductos === 'sin_stock' ? 'sgc-stock-pill--sin-stock' : ''}`}
                      onClick={() => { setFiltroStockProductos('sin_stock'); setBusquedaProducto(''); }}
                    >
                      Sin stock ({totalSin})
                    </button>
                    <button
                      type="button"
                      className={`sgc-stock-pill ${filtroStockProductos === 'todos' ? 'sgc-stock-pill--activa' : ''}`}
                      onClick={() => { setFiltroStockProductos('todos'); setBusquedaProducto(''); }}
                    >
                      Todos ({totalRefs})
                    </button>
                  </div>
                  <div className="sgc-stock-search-wrap">
                    <span className="sgc-stock-search-icon">🔍</span>
                    <input
                      id="stock-busqueda-producto"
                      type="text"
                      className="sgc-stock-search"
                      placeholder="Buscar producto..."
                      value={busquedaProducto}
                      onChange={e => setBusquedaProducto(e.target.value)}
                    />
                    {busquedaProducto && (
                      <button
                        type="button"
                        className="sgc-stock-search-clear"
                        onClick={() => setBusquedaProducto('')}
                        title="Limpiar búsqueda"
                      >
                        ✕
                      </button>
                    )}
                  </div>
                </div>

                {/* ── Tabla de productos ── */}
                {listaFiltrada.length === 0 ? (
                  <div className="sgc-stock-vacio">
                    {busquedaProducto
                      ? `Sin resultados para "${busquedaProducto}" en ${filtroStockProductos === 'con_stock' ? 'productos con stock' : filtroStockProductos === 'sin_stock' ? 'productos sin stock' : 'todos los productos'}.`
                      : 'No hay productos en esta categoría.'}
                  </div>
                ) : (
                  <div className="sgc-stock-tabla-wrapper">
                    <table className="sgc-stock-tabla">
                      <thead>
                        <tr>
                          <th className="sgc-stock-th sgc-stock-th--num">#</th>
                          <th className="sgc-stock-th">Producto / Descripción</th>
                          <th className="sgc-stock-th sgc-stock-th--fuente">Fuente</th>
                          <th className="sgc-stock-th sgc-stock-th--registros">Registros</th>
                          <th className="sgc-stock-th sgc-stock-th--cantidad">Cantidad</th>
                        </tr>
                      </thead>
                      <tbody>
                        {listaFiltrada.map((prod, idx) => (
                          <tr
                            key={prod.nombre}
                            className={`sgc-stock-tr ${prod.cantidad === 0 ? 'sgc-stock-tr--sin-stock' : ''}`}
                          >
                            <td className="sgc-stock-td sgc-stock-td--num">{idx + 1}</td>
                            <td className="sgc-stock-td sgc-stock-td--nombre">{prod.nombre}</td>
                            <td className="sgc-stock-td sgc-stock-td--fuente">
                              <span className={`sgc-stock-fuente-badge sgc-stock-fuente-badge--${prod.fuente}`}>
                                {prod.fuente === 'kardex' ? 'Kardex' : prod.fuente === 'legacy' ? 'Legacy' : 'Mixta'}
                              </span>
                            </td>
                            <td className="sgc-stock-td sgc-stock-td--registros">{prod.total_registros ?? 1}</td>
                            <td className="sgc-stock-td sgc-stock-td--cantidad">
                              <span className={`sgc-stock-cantidad ${prod.cantidad > 0 ? 'sgc-stock-cantidad--ok' : 'sgc-stock-cantidad--cero'}`}>
                                {Number(prod.cantidad).toLocaleString('es-CO')}
                              </span>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}

                {/* ── Pie de sección ── */}
                <div className="sgc-stock-footer">
                  {busquedaProducto && (
                    <span className="sgc-stock-footer-filtro">
                      Mostrando {listaFiltrada.length} de {listaActiva.length} productos
                    </span>
                  )}
                  <span className="sgc-stock-footer-total">
                    Total validado: <strong>{Number(totalUnidades).toLocaleString('es-CO')} unidades físicas</strong>
                  </span>
                  <span className="sgc-stock-footer-fuentes">
                    Kardex: {Number(lecturaInteligente.desglose_fuentes?.kardex_activo?.unidades ?? 0).toLocaleString('es-CO')} u.
                    &nbsp;·&nbsp;
                    Legacy: {Number(lecturaInteligente.desglose_fuentes?.historico_legacy?.unidades ?? 0).toLocaleString('es-CO')} u.
                  </span>
                </div>
              </>
            );
          })() : null}
        </section>
      )}

      {/* ── BARRA DE HERRAMIENTAS ── */}
      <section className="sgc-inv-toolbar-container">
        <div className="sgc-inv-toolbar-left">
          {/* Botón desplegable [📊 Excel ▾] */}
          <div className="sgc-inv-dropdown-wrap" ref={menuExcelRef}>
            <button
              type="button"
              className={`sgc-inv-btn-accion ${vistaActiva === 'excel' ? 'sgc-inv-btn-accion--activo' : ''}`}
              onClick={() => setMenuExcelAbierto((prev) => !prev)}
              aria-expanded={menuExcelAbierto}
              title="Opciones de Excel: ver tabla, descargar o cargar actualizado"
            >
              <span className="sgc-inv-btn-icon">📊</span>
              <span>Excel ▾</span>
            </button>

            {menuExcelAbierto && (
              <div className="sgc-inv-dropdown-menu">
                <button
                  type="button"
                  className="sgc-inv-dropdown-item"
                  onClick={() => {
                    setVistaActiva('excel');
                    setMenuExcelAbierto(false);
                  }}
                >
                  👁 Ver Excel en pantalla
                </button>
                <button
                  type="button"
                  className="sgc-inv-dropdown-item"
                  onClick={handleDescargarExcel}
                  disabled={descargandoExcel}
                >
                  ⬇ {descargandoExcel ? 'Descargando...' : 'Descargar Excel actualizado'}
                </button>
                {puedeEditar && cargasInfo.tiene_revertible && (
                  <>
                    <div className="sgc-inv-dropdown-sep" />
                    <button
                      type="button"
                      className="sgc-inv-dropdown-item sgc-inv-dropdown-item--danger"
                      onClick={() => {
                        setMenuExcelAbierto(false);
                        setModalRevertir(true);
                      }}
                    >
                      ↺ Revertir última carga
                    </button>
                  </>
                )}
              </div>
            )}
          </div>

          {puedeEditar && (
            <button
              type="button"
              className="sgc-inv-btn-accion sgc-inv-btn-accion--subir"
              onClick={() => setModalSubirExcel(true)}
              title="Subir archivo Excel (.xlsx) actualizado para esta planilla"
            >
              <span className="sgc-inv-btn-icon">⬆</span>
              <span>Subir Excel</span>
            </button>
          )}

          <button
            type="button"
            className="sgc-inv-btn-accion"
            onClick={() => {
              setVistaActiva('excel');
              cargarExcel(hojaSeleccionada, planillaSeleccionada);
              cargarPlanillas();
            }}
            disabled={cargandoExcel}
            title="Actualizar tabla y conteos manualmente"
          >
            <span className="sgc-inv-btn-icon">↻</span>
            <span>Actualizar</span>
          </button>

          <button
            type="button"
            className={`sgc-inv-btn-accion ${vistaActiva === 'buscar' || vistaActiva === 'salida' ? 'sgc-inv-btn-accion--activo' : ''}`}
            onClick={() => setVistaActiva('buscar')}
            title="Buscar equipo y gestión de salida"
          >
            <span className="sgc-inv-btn-icon">🔎</span>
            <span>Buscar equipo / Salida</span>
          </button>

          {/* ── Botón Dashboard independiente de esta planilla ── */}
          <button
            type="button"
            className="sgc-inv-btn-accion sgc-inv-btn-accion--dashboard"
            onClick={() => navigate(`/inventario/planillas/${planillaSeleccionada.id}/dashboard`)}
            title="Abrir Dashboard analítico de esta planilla"
          >
            <span className="sgc-inv-btn-icon">📈</span>
            <span>Dashboard</span>
          </button>

          {/* ── Botones Entrada / Salida app-managed (solo Comware / fuente app) ── */}
          {esAppManaged && (
            <>
              <button
                type="button"
                className="sgc-inv-btn-accion sgc-inv-btn-accion--entrada"
                onClick={() => setModalEntradaAbierto(true)}
                title="Registrar ingreso de equipos a bodega"
              >
                <span className="sgc-inv-btn-icon">⬇</span>
                <span>Entrada</span>
              </button>
              <button
                type="button"
                className="sgc-inv-btn-accion sgc-inv-btn-accion--salida"
                onClick={() => setModalSalidaAbierto(true)}
                title="Registrar despacho de equipos desde bodega"
              >
                <span className="sgc-inv-btn-icon">⬆</span>
                <span>Salida</span>
              </button>
            </>
          )}
        </div>

        <div className="sgc-inv-toolbar-right">
          {ultimaActualizacion && (
            <span className="sgc-inv-sync-fijo">
              Última actualización: {ultimaActualizacion}
            </span>
          )}
          <span className="sgc-inv-badge-archivo" title={excelData.archivo || ''}>
            📁 {excelData.archivo || (planillaSeleccionada ? `${planillaSeleccionada.nombre}.xlsx` : 'inventario.xlsx')}
          </span>
          {excelData.existe && (
            <span className="sgc-inv-badge-filas">{Number(excelData.total_filas || 0).toLocaleString('es-CO')} registros</span>
          )}
        </div>
      </section>

      {alertaQuery && (
        <div className="sgc-inv-alerta-filtro-banner">
          <span>
            🎯 Mostrando registro de alerta del Dashboard
            {alertaQuery.serial ? ` · Serial: ${alertaQuery.serial}` : ''}
            {alertaQuery.fila ? ` · Fila Excel #${alertaQuery.fila}` : ''}
          </span>
          <button
            type="button"
            className="sgc-inv-btn sgc-inv-btn--ghost sgc-inv-btn--sm"
            onClick={() => {
              setAlertaQuery(null);
              setBusquedaInput('');
              setBusquedaAplicada('');
              setEstadoFiltro('todos');
              setPaginaActual(1);
              cargarExcel(hojaSeleccionada, planillaSeleccionada, { pagina: 1, q: '', estado: 'todos' });
            }}
          >
            ✕ Mostrar todo el inventario
          </button>
        </div>
      )}

      {/* ── VISTA 1: EXCEL (TABLA LIVIANA PAGINADA EN SERVIDOR) ── */}
      {vistaActiva === 'excel' && (
        <section className="sgc-inv-seccion-excel">
          {excelData.hojas && excelData.hojas.length > 0 && (
            <div className="sgc-inv-hojas-bar">
              <span className="sgc-inv-hojas-label">Hojas:</span>
              <div className="sgc-inv-hojas-pills">
                {excelData.hojas.map((h) => {
                  const esVacia = excelData.hojas_meta?.[h]?.vacia ?? false;
                  return (
                    <button
                      key={h}
                      type="button"
                      className={`sgc-inv-hoja-pill ${hojaSeleccionada === h ? 'sgc-inv-hoja-pill--activa' : ''} ${esVacia ? 'sgc-inv-hoja-pill--vacia' : ''}`}
                      onClick={() => cambiarHoja(h)}
                      title={esVacia ? `${h.trim()} — Plantilla sin diligenciar` : h.trim()}
                    >
                      {h.trim()}
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          {/* Barra simple de búsqueda + filtro estado + filas/página */}
          <form className="sgc-inv-servidor-filtros" onSubmit={handleEjecutarBusquedaTabla}>
            <div className="sgc-inv-servidor-search">
              <input
                type="text"
                className="sgc-inv-input"
                placeholder="Buscar por serial, descripción o técnico..."
                value={busquedaInput}
                onChange={(e) => setBusquedaInput(e.target.value)}
              />
              <button type="submit" className="sgc-inv-btn sgc-inv-btn--primary sgc-inv-btn--sm" disabled={cargandoExcel}>
                🔍 Buscar
              </button>
            </div>

            <div className="sgc-inv-servidor-selects">
              <label className="sgc-inv-servidor-lbl">
                Estado:
                <select
                  className="sgc-inv-select-sm"
                  value={estadoFiltro}
                  onChange={(e) => handleCambiarEstadoFiltro(e.target.value)}
                >
                  <option value="todos">Todos</option>
                  <option value="bodega">Bodega</option>
                  <option value="salida">Salida</option>
                  <option value="prestamo">Préstamo</option>
                </select>
              </label>

              <label className="sgc-inv-servidor-lbl">
                Filas:
                <select
                  className="sgc-inv-select-sm"
                  value={limitPag}
                  onChange={(e) => handleCambiarLimitPag(e.target.value)}
                >
                  <option value={50}>50 / pág</option>
                  <option value={100}>100 / pág</option>
                </select>
              </label>

              {(busquedaAplicada || busquedaInput || estadoFiltro !== 'todos') && (
                <button
                  type="button"
                  className="sgc-inv-btn sgc-inv-btn--ghost sgc-inv-btn--sm"
                  onClick={() => {
                    setBusquedaInput('');
                    setBusquedaAplicada('');
                    setEstadoFiltro('todos');
                    setPaginaActual(1);
                    cargarExcel(hojaSeleccionada, planillaSeleccionada, { pagina: 1, q: '', estado: 'todos' });
                  }}
                >
                  ✕ Limpiar
                </button>
              )}
            </div>
          </form>

          {cargandoExcel ? (
            <div className="sgc-inv-cargando-box">
              <div className="sgc-inv-spinner" />
              <p>Leyendo página desde el servidor...</p>
            </div>
          ) : !excelData.existe ? (
            <div className="sgc-inv-vacio-box">
              <span className="sgc-inv-vacio-icono">📁</span>
              <h3>Archivo no disponible en servidor</h3>
              <p>
                {excelData.mensaje || (
                  <>
                    No se encontró el archivo Excel en <code>backend/data/migracion_inventario/</code>.
                  </>
                )}
              </p>
              <button
                type="button"
                className="sgc-inv-btn sgc-inv-btn--primary"
                onClick={() => cargarExcel(hojaSeleccionada, planillaSeleccionada)}
              >
                Reintentar lectura
              </button>
            </div>
          ) : excelData.hoja_vacia ? (
            <div className="sgc-inv-vacio-box">
              <span className="sgc-inv-vacio-icono">📋</span>
              <h3>Plantilla sin diligenciar</h3>
              <p>La hoja <strong>{hojaSeleccionada?.trim()}</strong> es una plantilla de producto que aún no tiene registros.</p>
            </div>
          ) : excelData.filas.length === 0 ? (
            <div className="sgc-inv-vacio-box">
              <span className="sgc-inv-vacio-icono">📋</span>
              <h3>Sin resultados</h3>
              <p>No se encontraron filas con los filtros actuales.</p>
            </div>
          ) : (() => {
            const esHojaSalidas = hojaSeleccionada?.trim().toUpperCase() === 'SALIDAS';
            const esComware = planillaSeleccionada?.nombre?.toLowerCase().includes('comware');
            const mostrarEstado = esAppManaged || (esHojaSalidas && esComware);
            const columnasMostrar = excelData.columnas.filter((c) => !c.startsWith('_'));
            const totalFilas = Number(excelData.total_filas || 0);
            const totalPaginas = Math.max(1, Math.ceil(totalFilas / limitPag));
            const desdeIdx = totalFilas === 0 ? 0 : (paginaActual - 1) * limitPag + 1;
            const hastaIdx = Math.min(totalFilas, paginaActual * limitPag);

            return (
              <>
                <div className="sgc-inv-tabla-wrapper">
                  <table className="sgc-inv-tabla sgc-inv-tabla--simple">
                    <thead>
                      <tr>
                        {mostrarEstado && <th className="sgc-inv-th sgc-inv-th--estado">Estado</th>}
                        {columnasMostrar.map((col) => (
                          <th key={col} className="sgc-inv-th">{col}</th>
                        ))}
                        {puedeEditar && <th className="sgc-inv-th sgc-inv-th--accion">Acción</th>}
                      </tr>
                    </thead>
                    <tbody>
                      {excelData.filas.map((fila, idx) => {
                        const estRaw = String(fila['_estado'] || 'stock').toLowerCase();
                        const estTipo =
                          estRaw === 'prestamo'
                            ? 'prestamo'
                            : estRaw === 'pendiente' || estRaw === 'instalado' || estRaw === 'salida'
                            ? 'salida'
                            : 'bodega';
                        const estLabel =
                          estTipo === 'prestamo'
                            ? 'Préstamo'
                            : estTipo === 'salida'
                            ? 'Salida'
                            : 'Bodega';
                        const estTitle =
                          estRaw === 'instalado'
                            ? 'Salida instalada'
                            : estRaw === 'pendiente'
                            ? 'Salida pendiente de instalación'
                            : estLabel;

                        return (
                          <tr key={fila._id || idx} className="sgc-inv-tr">
                            {mostrarEstado && (
                              <td className="sgc-inv-td sgc-inv-td--estado">
                                <span
                                  className={`sgc-inv-estado-ind sgc-inv-estado-ind--${estTipo}`}
                                  title={estTitle}
                                >
                                  <span className="sgc-inv-estado-dot" />
                                  {estLabel}
                                </span>
                              </td>
                            )}
                            {columnasMostrar.map((col) => (
                              <td key={col} className="sgc-inv-td">{fila[col] ?? ''}</td>
                            ))}
                            {puedeEditar && (
                              <td className="sgc-inv-td sgc-inv-td--accion">
                                <button
                                  type="button"
                                  className="sgc-inv-btn-tabla-accion"
                                  onClick={() => irASalidaDesdeFila(fila)}
                                  title="Usar este equipo para registrar una salida"
                                >
                                  Salida
                                </button>
                              </td>
                            )}
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>

                {/* Paginación de servidor */}
                <div className="sgc-inv-paginacion">
                  <span className="sgc-inv-paginacion-info">
                    Mostrando {desdeIdx.toLocaleString('es-CO')}–{hastaIdx.toLocaleString('es-CO')} de{' '}
                    <strong>{totalFilas.toLocaleString('es-CO')}</strong> registros · Página {paginaActual} de {totalPaginas}
                  </span>
                  <div className="sgc-inv-paginacion-btns">
                    <button
                      type="button"
                      className="sgc-inv-btn sgc-inv-btn--ghost sgc-inv-btn--sm"
                      onClick={() => handleCambiarPagina(paginaActual - 1)}
                      disabled={paginaActual <= 1 || cargandoExcel}
                    >
                      « Anterior
                    </button>
                    <button
                      type="button"
                      className="sgc-inv-btn sgc-inv-btn--ghost sgc-inv-btn--sm"
                      onClick={() => handleCambiarPagina(paginaActual + 1)}
                      disabled={paginaActual >= totalPaginas || cargandoExcel}
                    >
                      Siguiente »
                    </button>
                  </div>
                </div>
              </>
            );
          })()}
        </section>
      )}

      {/* ── VISTA 2: BUSCAR ── */}
      {vistaActiva === 'buscar' && (
        <section className="sgc-inv-seccion-buscar">
          <h2 className="sgc-inv-seccion-titulo">🔎 Buscar Equipo</h2>
          <form className="sgc-inv-form-buscar" onSubmit={handleBuscar}>
            {avisoBusqueda && (
              <div className="sgc-inv-alerta sgc-inv-alerta--aviso">{avisoBusqueda}</div>
            )}
            <div className="sgc-inv-form-grid">
              <div className="sgc-inv-form-group">
                <label className="sgc-inv-label">Serial / ID Equipo</label>
                <input
                  type="text"
                  className="sgc-inv-input"
                  placeholder="Ej: SN-12345"
                  value={formBuscar.serial}
                  onChange={(e) => setFormBuscar((p) => ({ ...p, serial: e.target.value }))}
                />
              </div>
              <div className="sgc-inv-form-group">
                <label className="sgc-inv-label">Oficina / Sede</label>
                <input
                  type="text"
                  className="sgc-inv-input"
                  placeholder="Ej: Bogotá Norte"
                  value={formBuscar.oficina}
                  onChange={(e) => setFormBuscar((p) => ({ ...p, oficina: e.target.value }))}
                />
              </div>
              <div className="sgc-inv-form-group">
                <label className="sgc-inv-label">Técnico / Responsable</label>
                <input
                  type="text"
                  className="sgc-inv-input"
                  placeholder="Ej: Juan García"
                  value={formBuscar.tecnico}
                  onChange={(e) => setFormBuscar((p) => ({ ...p, tecnico: e.target.value }))}
                />
              </div>
              <div className="sgc-inv-form-group">
                <label className="sgc-inv-label">Fecha</label>
                <input
                  type="date"
                  className="sgc-inv-input"
                  value={formBuscar.fecha}
                  onChange={(e) => setFormBuscar((p) => ({ ...p, fecha: e.target.value }))}
                />
              </div>
            </div>
            <div className="sgc-inv-form-actions">
              <button type="submit" className="sgc-inv-btn sgc-inv-btn--primary" disabled={buscando}>
                {buscando ? 'Buscando...' : '🔍 Buscar'}
              </button>
              {busquedaEjecutada && puedeEditar && (
                <button
                  type="button"
                  className="sgc-inv-btn sgc-inv-btn--secondary"
                  onClick={() => setVistaActiva('salida')}
                >
                  📤 Ir a Salida
                </button>
              )}
            </div>
          </form>

          {busquedaEjecutada && !buscando && (
            <div className="sgc-inv-resultados-busqueda">
              {resultadosBusqueda.length === 0 ? (
                <div className="sgc-inv-vacio-box">
                  <span className="sgc-inv-vacio-icono">🔍</span>
                  <h3>Sin coincidencias</h3>
                  <p>No se encontraron equipos con esos criterios. Intenta con otros datos.</p>
                </div>
              ) : (
                <>
                  <div className="sgc-inv-resultado-header">
                    <strong>{resultadosBusqueda.length}</strong> equipo(s) encontrado(s)
                  </div>
                  <div className="sgc-inv-tabla-wrapper">
                    <table className="sgc-inv-tabla">
                      <thead>
                        <tr>
                          {Object.keys(resultadosBusqueda[0]).map((col) => (
                            <th key={col} className="sgc-inv-th">{col}</th>
                          ))}
                          {puedeEditar && <th className="sgc-inv-th sgc-inv-th--accion">Acción</th>}
                        </tr>
                      </thead>
                      <tbody>
                        {resultadosBusqueda.map((fila, idx) => (
                          <tr key={idx} className="sgc-inv-tr">
                            {Object.values(fila).map((val, i) => (
                              <td key={i} className="sgc-inv-td">{val ?? ''}</td>
                            ))}
                            {puedeEditar && (
                              <td className="sgc-inv-td sgc-inv-td--accion">
                                <button
                                  type="button"
                                  className="sgc-inv-btn-tabla-accion"
                                  onClick={() => irASalidaDesdeFila(fila)}
                                >
                                  📤 Salida
                                </button>
                              </td>
                            )}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </>
              )}
            </div>
          )}
        </section>
      )}

      {/* ── VISTA 3: SALIDA (solo admin) ── */}
      {vistaActiva === 'salida' && puedeEditar && (
        <section className="sgc-inv-seccion-salida">
          <h2 className="sgc-inv-seccion-titulo">📤 Registrar Salida</h2>
          <form className="sgc-inv-form-salida" onSubmit={handleGuardarSalida}>
            {mensajeExitoSalida && (
              <div className="sgc-inv-alerta sgc-inv-alerta--ok">{mensajeExitoSalida}</div>
            )}
            <h3 className="sgc-inv-form-subtitle">Equipo identificado</h3>
            <div className="sgc-inv-form-grid">
              <div className="sgc-inv-form-group">
                <label className="sgc-inv-label">Serial / ID</label>
                <input
                  type="text"
                  className="sgc-inv-input"
                  value={formBuscar.serial}
                  onChange={(e) => setFormBuscar((p) => ({ ...p, serial: e.target.value }))}
                />
              </div>
              <div className="sgc-inv-form-group">
                <label className="sgc-inv-label">Oficina de origen</label>
                <input
                  type="text"
                  className="sgc-inv-input"
                  value={formBuscar.oficina}
                  onChange={(e) => setFormBuscar((p) => ({ ...p, oficina: e.target.value }))}
                />
              </div>
              <div className="sgc-inv-form-group">
                <label className="sgc-inv-label">Técnico</label>
                <input
                  type="text"
                  className="sgc-inv-input"
                  value={formBuscar.tecnico}
                  onChange={(e) => setFormBuscar((p) => ({ ...p, tecnico: e.target.value }))}
                />
              </div>
            </div>

            <h3 className="sgc-inv-form-subtitle">Detalles de la Salida</h3>
            <div className="sgc-inv-form-grid">
              <div className="sgc-inv-form-group">
                <label className="sgc-inv-label">N° Orden de Trabajo</label>
                <input
                  type="text"
                  className="sgc-inv-input"
                  placeholder="Ej: OT-2026-0042"
                  value={formSalida.orden}
                  onChange={(e) => setFormSalida((p) => ({ ...p, orden: e.target.value }))}
                />
              </div>
              <div className="sgc-inv-form-group">
                <label className="sgc-inv-label">Oficina destino / Instalación</label>
                <input
                  type="text"
                  className="sgc-inv-input"
                  placeholder="Ej: Sucursal Centro"
                  value={formSalida.oficina_instalada}
                  onChange={(e) => setFormSalida((p) => ({ ...p, oficina_instalada: e.target.value }))}
                />
              </div>
              <div className="sgc-inv-form-group">
                <label className="sgc-inv-label">Fecha de salida</label>
                <input
                  type="date"
                  className="sgc-inv-input"
                  value={formSalida.fecha}
                  onChange={(e) => setFormSalida((p) => ({ ...p, fecha: e.target.value }))}
                />
              </div>
            </div>

            <div className="sgc-inv-form-actions">
              <button type="submit" className="sgc-inv-btn sgc-inv-btn--primary" disabled={guardandoSalida}>
                {guardandoSalida ? 'Guardando...' : '💾 Guardar Salida'}
              </button>
              <button
                type="button"
                className="sgc-inv-btn sgc-inv-btn--ghost"
                onClick={() => setVistaActiva('buscar')}
              >
                ← Volver a Búsqueda
              </button>
            </div>
          </form>
        </section>
      )}

      {/* ── Menú Lateral Drawer (Pestaña "Menú" fija a la derecha) ── */}
      <MenuLateralInventario
        planillaId={planillaSeleccionada.id}
        planillaNombre={planillaSeleccionada.nombre}
        color={planillaSeleccionada.color_hex || (metaActiva.color === 'planilla-red' ? '#dc2626' : '#2563eb')}
        onSeleccionarHoja={(nombreHoja) => cambiarHoja(nombreHoja)}
        refreshTrigger={refreshMenuCounter}
      />

      {/* ── Modales app-managed ── */}
      {modalEntradaAbierto && (
        <ModalEntrada
          planillaId={planillaSeleccionada.id}
          onClose={() => setModalEntradaAbierto(false)}
          onSuccess={handleEntradaExito}
        />
      )}
      {modalSalidaAbierto && (
        <ModalSalida
          planillaId={planillaSeleccionada.id}
          onClose={() => setModalSalidaAbierto(false)}
          onSuccess={handleSalidaExito}
        />
      )}

      {/* ── Modal Subir Excel actualizado (3 pasos) ── */}
      {modalSubirExcel && (
        <ModalSubirExcel
          planillaId={planillaSeleccionada.id}
          planillaNombre={planillaSeleccionada.nombre}
          colorHex={planillaSeleccionada.color_hex || '#2563eb'}
          onClose={() => setModalSubirExcel(false)}
          onSuccess={handleSubirExcelExito}
        />
      )}

      {/* ── Modal Confirmar Reversión de Última Carga ── */}
      {modalRevertir && (() => {
        const ultimaAplicada = cargasInfo.cargas?.find((c) => c.estado === 'aplicada');
        return (
          <div className="sgc-inv-modal-backdrop" onClick={() => !revirtiendo && setModalRevertir(false)}>
            <div className="sgc-inv-modal-confirm" onClick={(e) => e.stopPropagation()}>
              <h3>↺ Revertir última carga de Excel</h3>
              <p>
                Esta acción restaurará el inventario y el archivo Excel al estado inmediatamente anterior a la última carga aplicada.
              </p>
              {ultimaAplicada && (
                <div className="sgc-inv-modal-confirm-info">
                  <div><strong>Archivo cargado:</strong> {ultimaAplicada.nombre_archivo}</div>
                  <div><strong>Fecha:</strong> {new Date(ultimaAplicada.fecha).toLocaleString('es-CO')}</div>
                  <div><strong>Equipos:</strong> {Number(ultimaAplicada.total_equipos || 0).toLocaleString('es-CO')}</div>
                </div>
              )}
              <div className="sgc-inv-modal-confirm-actions">
                <button
                  type="button"
                  className="sgc-inv-btn sgc-inv-btn--ghost"
                  onClick={() => setModalRevertir(false)}
                  disabled={revirtiendo}
                >
                  Cancelar
                </button>
                <button
                  type="button"
                  className="sgc-inv-btn sgc-inv-btn--danger"
                  onClick={handleConfirmarRevertir}
                  disabled={revirtiendo}
                >
                  {revirtiendo ? 'Revirtiendo...' : 'Sí, revertir carga'}
                </button>
              </div>
            </div>
          </div>
        );
      })()}

      {/* ── Toast de confirmación ── */}
      {toastMsg && (
        <div className="sgc-inv-toast">
          <span>✅ {toastMsg}</span>
        </div>
      )}
    </div>
  );
}