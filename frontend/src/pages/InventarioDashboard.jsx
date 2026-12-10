import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Legend,
  Line,
  LineChart,
  Pie,
  PieChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { useAuth } from '../context/AuthContext';
import { esAdministradorSeccion, tieneAccesoSeccion } from '../utils/permisos';
import { motivoErrorApi } from '../utils/formatError';
import { descargarInformePdf, obtenerDashboardPlanilla, obtenerInfoPlanilla } from '../services/inventario';
import SeccionErroresInventario from '../components/inventario/dashboard/SeccionErroresInventario';
import './InventarioDashboard.css';

const FILTROS_INICIALES = {
  desde: '',
  hasta: '',
  producto: '',
  tecnico: '',
  oficina: '',
};

const ALERTA_LABEL = {
  serial_duplicado: 'Serial duplicado',
  sin_serial_gsb: 'Sin serial GSB',
  salidas_sin_despacho: 'Salida sin despacho',
  fecha_invalida: 'Fecha inválida',
  salidas_sin_fecha: 'Salida sin fecha',
};

/** Aviso de un bloque que el backend no pudo calcular (el resto del dashboard sigue). */
function FalloSeccion({ mensaje }) {
  return <div className="idb-empty idb-empty--error">⚠ {mensaje || 'No se pudo calcular esta sección.'}</div>;
}

function fmtNum(n) {
  return Number(n || 0).toLocaleString('es-CO');
}

export default function InventarioDashboard() {
  const { id } = useParams();
  const planillaId = Number(id);
  const navigate = useNavigate();
  const { user } = useAuth();
  const puedeVer =
    user?.rol === 'superadmin' ||
    esAdministradorSeccion(user, 'IN') ||
    tieneAccesoSeccion(user, 'IN');

  const [filtros, setFiltros] = useState(FILTROS_INICIALES);
  const [datos, setDatos] = useState(null);
  const [cargando, setCargando] = useState(true);
  const [refrescando, setRefrescando] = useState(false);
  const [error, setError] = useState('');
  // Nombre y color se cargan aparte: el encabezado se ve bien aunque falle el cálculo
  const [infoPlanilla, setInfoPlanilla] = useState(null);

  const [granTiempo, setGranTiempo] = useState('mes'); // 'mes' | 'semana'
  const [verTodosProductos, setVerTodosProductos] = useState(false);
  const [tecnicoExpandido, setTecnicoExpandido] = useState(null);
  const [filtroAlertaTipo, setFiltroAlertaTipo] = useState('todas');
  // ↻ también recalcula la sección de errores (forzar)
  const [recargaErrores, setRecargaErrores] = useState(0);
  const [descargando, setDescargando] = useState(false);
  const [avisoInforme, setAvisoInforme] = useState('');

  const descargarInforme = async () => {
    setDescargando(true);
    setAvisoInforme('');
    try {
      await descargarInformePdf(planillaId, filtros);
    } catch (err) {
      setAvisoInforme(motivoErrorApi(err, 'No se pudo generar el informe.', 'El informe'));
    } finally {
      setDescargando(false);
    }
  };

  const cargarDashboard = useCallback(
    async ({ forzar = false, silencioso = false } = {}) => {
      if (!planillaId || !puedeVer) return;
      if (silencioso) {
        setRefrescando(true);
      } else {
        setCargando(true);
      }
      setError('');
      try {
        const resp = await obtenerDashboardPlanilla(planillaId, {
          ...filtros,
          forzar,
        });
        setDatos(resp);
      } catch (err) {
        setError(motivoErrorApi(err, 'No se pudo cargar el dashboard de la planilla.', 'El dashboard'));
      } finally {
        setCargando(false);
        setRefrescando(false);
      }
    },
    [planillaId, puedeVer, filtros]
  );

  useEffect(() => {
    cargarDashboard();
  }, [cargarDashboard]);

  useEffect(() => {
    if (!planillaId || !puedeVer) return undefined;
    let activo = true;
    obtenerInfoPlanilla(planillaId)
      .then((info) => activo && setInfoPlanilla(info))
      .catch(() => {});
    return () => {
      activo = false;
    };
  }, [planillaId, puedeVer]);

  const planillaHeader = infoPlanilla || datos?.planilla;
  const colorPlanilla = planillaHeader?.color_hex || '#64748b';
  const errBloque = datos?.errores || {};

  const hayFiltrosActivos = Boolean(
    filtros.desde || filtros.hasta || filtros.producto || filtros.tecnico || filtros.oficina
  );

  const stockChartData = useMemo(() => {
    const lista = datos?.stock_por_producto || [];
    const recorte = verTodosProductos ? lista : lista.slice(0, 14);
    return recorte.map((it) => ({
      ...it,
      nombreCorto: it.descripcion.length > 26 ? `${it.descripcion.slice(0, 24)}…` : it.descripcion,
    }));
  }, [datos?.stock_por_producto, verTodosProductos]);

  const salidasTiempo = datos?.salidas_tiempo;
  const serieTiempo = useMemo(() => {
    if (!salidasTiempo) return [];
    return granTiempo === 'semana'
      ? salidasTiempo.por_semana || []
      : salidasTiempo.por_mes || [];
  }, [salidasTiempo, granTiempo]);

  const oficinasChartData = useMemo(() => {
    return (datos?.salidas_por_oficina || []).map((o) => ({
      ...o,
      nombreCorto: o.oficina.length > 22 ? `${o.oficina.slice(0, 20)}…` : o.oficina,
    }));
  }, [datos?.salidas_por_oficina]);

  const alertasFiltradas = useMemo(() => {
    const items = datos?.alertas?.items || [];
    if (filtroAlertaTipo === 'todas') return items;
    return items.filter((a) => a.tipo === filtroAlertaTipo);
  }, [datos?.alertas?.items, filtroAlertaTipo]);

  const irARegistroAlerta = (alerta) => {
    const qs = new URLSearchParams();
    qs.set('planilla', String(planillaId));
    if (alerta.serial) qs.set('serial', alerta.serial);
    if (alerta.fila_excel) qs.set('fila', String(alerta.fila_excel));
    navigate(`/inventario?${qs.toString()}`);
  };

  if (!puedeVer) {
    return (
      <div className="idb-page">
        <div className="idb-error-box">
          No tienes permisos sobre el módulo Inventario (IN).
          <button
            type="button"
            className="idb-btn idb-btn--ghost"
            onClick={() => navigate('/inventario')}
          >
            Volver
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="idb-page" style={{ '--planilla-color': colorPlanilla }}>
      {/* ── Header ── */}
      <header className="idb-header">
        <div className="idb-header-left">
          <button
            type="button"
            className="idb-btn idb-btn--back"
            onClick={() => navigate(`/inventario?planilla=${planillaId}`)}
          >
            ← Planilla
          </button>

          <div className="idb-title-wrap">
            <span className="idb-color-sphere" style={{ backgroundColor: colorPlanilla }} />
            <div>
              <h1 className="idb-title">
                Dashboard · {planillaHeader?.nombre || `Planilla #${planillaId}`}
              </h1>
              <p className="idb-subtitle">
                Analítica independiente por planilla · Sin mezcla entre planillas
              </p>
            </div>
          </div>
        </div>

        <div className="idb-header-right">
          {datos?.calculado_en_bogota && (
            <span className="idb-sync-age">
              Calculado: {datos.calculado_en_bogota}
            </span>
          )}
          <button
            type="button"
            className="idb-btn idb-btn--refresh"
            onClick={() => {
              cargarDashboard({ forzar: true, silencioso: true });
              setRecargaErrores((n) => n + 1);
            }}
            disabled={refrescando || cargando}
            title="Recalcular métricas ahora"
          >
            <span className={refrescando ? 'idb-spin' : ''}>↻</span>
            <span>{refrescando ? 'Actualizando...' : 'Actualizar'}</span>
          </button>
          <button
            type="button"
            className="idb-btn idb-btn--refresh"
            onClick={descargarInforme}
            disabled={descargando}
            title={hayFiltrosActivos ? 'Incluye solo lo que muestran los filtros activos' : 'Planilla completa (sin filtros)'}
          >
            {descargando ? 'Generando PDF…' : '⬇ Descargar informe (PDF)'}
          </button>
        </div>
      </header>
      {avisoInforme ? <div className="idb-empty idb-empty--error">⚠ {avisoInforme}</div> : null}

      {/* ── Barra de filtros compartidos ── */}
      <section className="idb-filters-bar" aria-label="Filtros del dashboard">
        <div className="idb-filter-item">
          <label htmlFor="idb-desde">Desde</label>
          <input
            id="idb-desde"
            type="date"
            value={filtros.desde}
            onChange={(e) => setFiltros((p) => ({ ...p, desde: e.target.value }))}
          />
        </div>

        <div className="idb-filter-item">
          <label htmlFor="idb-hasta">Hasta</label>
          <input
            id="idb-hasta"
            type="date"
            value={filtros.hasta}
            onChange={(e) => setFiltros((p) => ({ ...p, hasta: e.target.value }))}
          />
        </div>

        <div className="idb-filter-item">
          <label htmlFor="idb-producto">Producto</label>
          <select
            id="idb-producto"
            value={filtros.producto}
            onChange={(e) => setFiltros((p) => ({ ...p, producto: e.target.value }))}
          >
            <option value="">Todos los productos</option>
            {(datos?.opciones_filtro?.productos || []).map((p) => (
              <option key={p} value={p}>
                {p}
              </option>
            ))}
          </select>
        </div>

        <div className="idb-filter-item">
          <label htmlFor="idb-tecnico">Técnico</label>
          <select
            id="idb-tecnico"
            value={filtros.tecnico}
            onChange={(e) => setFiltros((p) => ({ ...p, tecnico: e.target.value }))}
          >
            <option value="">Todos los técnicos</option>
            {(datos?.opciones_filtro?.tecnicos || []).map((t) => (
              <option key={t} value={t}>
                {t}
              </option>
            ))}
          </select>
        </div>

        <div className="idb-filter-item">
          <label htmlFor="idb-oficina">Oficina / Sede</label>
          <select
            id="idb-oficina"
            value={filtros.oficina}
            onChange={(e) => setFiltros((p) => ({ ...p, oficina: e.target.value }))}
          >
            <option value="">Todas las oficinas</option>
            {(datos?.opciones_filtro?.oficinas || []).map((o) => (
              <option key={o} value={o}>
                {o}
              </option>
            ))}
          </select>
        </div>

        {errBloque.filtros && (
          <span className="idb-nota">No se pudieron cargar las opciones de filtro.</span>
        )}

        {hayFiltrosActivos && (
          <button
            type="button"
            className="idb-btn idb-btn--clear"
            onClick={() => setFiltros(FILTROS_INICIALES)}
          >
            ✕ Limpiar filtros
          </button>
        )}
      </section>

      {error && <div className="idb-error-box">{error}</div>}

      {cargando && !datos ? (
        <div className="idb-loading">
          <div className="idb-loader-spinner" />
          <p>Calculando métricas e indicadores del inventario...</p>
        </div>
      ) : datos ? (
        <div className="idb-content">
          {/* ═══ 1. KPIs ═══ */}
          {errBloque.kpis && <FalloSeccion mensaje={`Indicadores principales: ${errBloque.kpis}`} />}
          <section className="idb-kpis-grid" aria-label="Indicadores principales">
            <div className="idb-kpi-card idb-kpi-card--accent">
              <span className="idb-kpi-label">En bodega</span>
              <strong className="idb-kpi-value">{fmtNum(datos.kpis.bodega)}</strong>
              <span className="idb-kpi-hint">Total equipos: {fmtNum(datos.kpis.total_equipos)}</span>
            </div>

            <div className="idb-kpi-card">
              <span className="idb-kpi-label">Salidas totales</span>
              <strong className="idb-kpi-value">{fmtNum(datos.kpis.salidas_totales)}</strong>
              <span className="idb-kpi-hint">{fmtNum(datos.kpis.instaladas)} instaladas</span>
            </div>

            <div className="idb-kpi-card idb-kpi-card--amber">
              <span className="idb-kpi-label">Pendientes por instalar</span>
              <strong className="idb-kpi-value">{fmtNum(datos.kpis.pendientes_instalar)}</strong>
              <span className="idb-kpi-hint">En poder de técnicos</span>
            </div>

            <div className="idb-kpi-card">
              <span className="idb-kpi-label">Técnicos con equipos</span>
              <strong className="idb-kpi-value">{fmtNum(datos.kpis.tecnicos_con_equipos)}</strong>
              <span className="idb-kpi-hint">Con pendientes activos</span>
            </div>

            {datos.prestamos?.mostrar && (
              <div className="idb-kpi-card idb-kpi-card--lila">
                <span className="idb-kpi-label">Préstamos</span>
                <strong className="idb-kpi-value">{fmtNum(datos.kpis.prestamos)}</strong>
                <span className="idb-kpi-hint">Unidades prestadas aparte</span>
              </div>
            )}

            <div className="idb-kpi-card idb-kpi-card--wide">
              <span className="idb-kpi-label">Última actualización</span>
              <strong className="idb-kpi-date">
                {datos.kpis.ultima_actualizacion?.fecha_bogota || 'Sin registro'}
              </strong>
              <span className="idb-kpi-hint">
                {datos.kpis.ultima_actualizacion?.resumen || 'Sin movimientos recientes'}
                {datos.kpis.ultima_actualizacion?.usuario
                  ? ` · ${datos.kpis.ultima_actualizacion.usuario}`
                  : ''}
              </span>
            </div>
          </section>

          {/* ═══ GRÁFICOS: 2. Stock por producto + 4. Estado salidas ═══ */}
          <div className="idb-grid-2col">
            {/* 2. Stock por producto */}
            <section className="idb-card idb-card--span2">
              <div className="idb-card-head">
                <div>
                  <h2>Stock por producto en bodega</h2>
                  <p>{fmtNum(datos.stock_por_producto?.length)} referencias con existencias</p>
                </div>
                {(datos.stock_por_producto?.length || 0) > 14 && (
                  <button
                    type="button"
                    className="idb-btn idb-btn--sm"
                    onClick={() => setVerTodosProductos((v) => !v)}
                  >
                    {verTodosProductos
                      ? 'Ver top 14'
                      : `Ver todos (${datos.stock_por_producto.length})`}
                  </button>
                )}
              </div>

              {errBloque.stock ? (
                <FalloSeccion mensaje={errBloque.stock} />
              ) : stockChartData.length === 0 ? (
                <div className="idb-empty">No hay stock en bodega para los filtros actuales.</div>
              ) : (
                <div
                  className="idb-chart-wrap"
                  style={{ height: Math.max(260, stockChartData.length * 30 + 40) }}
                >
                  <ResponsiveContainer width="100%" height="100%">
                    <BarChart
                      data={stockChartData}
                      layout="vertical"
                      margin={{ top: 8, right: 24, left: 10, bottom: 8 }}
                    >
                      <CartesianGrid strokeDasharray="3 3" stroke="#e2e8f0" />
                      <XAxis type="number" tick={{ fontSize: 12 }} />
                      <YAxis
                        type="category"
                        dataKey="nombreCorto"
                        width={190}
                        tick={{ fontSize: 11.5 }}
                      />
                      <Tooltip
                        formatter={(value) => [fmtNum(value), 'Unidades en bodega']}
                        labelFormatter={(_, payload) =>
                          payload?.[0]?.payload?.descripcion || ''
                        }
                      />
                      <Bar
                        dataKey="cantidad"
                        name="En bodega"
                        fill={colorPlanilla}
                        radius={[0, 6, 6, 0]}
                      />
                    </BarChart>
                  </ResponsiveContainer>
                </div>
              )}
            </section>
          </div>

          {/* ═══ 3. Salidas en el tiempo + 4. Estado salidas ═══ */}
          <div className="idb-grid-asymmetric">
            <section className="idb-card">
              <div className="idb-card-head">
                <div>
                  <h2>Salidas en el tiempo</h2>
                  <p>Tendencia de despachos según fecha de salida</p>
                </div>
                <div className="idb-toggle-group">
                  <button
                    type="button"
                    className={`idb-toggle-btn ${granTiempo === 'semana' ? 'active' : ''}`}
                    onClick={() => setGranTiempo('semana')}
                  >
                    Semana
                  </button>
                  <button
                    type="button"
                    className={`idb-toggle-btn ${granTiempo === 'mes' ? 'active' : ''}`}
                    onClick={() => setGranTiempo('mes')}
                  >
                    Mes
                  </button>
                </div>
              </div>

              {(salidasTiempo?.salidas_sin_fecha || 0) > 0 && !errBloque.salidas_tiempo && (
                <p className="idb-nota">
                  {fmtNum(salidasTiempo.salidas_sin_fecha)} salida(s) sin FECHA DE SALIDA no aparecen en la gráfica
                  (ver Alertas).
                </p>
              )}
              {errBloque.salidas_tiempo ? (
                <FalloSeccion mensaje={errBloque.salidas_tiempo} />
              ) : serieTiempo.length === 0 ? (
                <div className="idb-empty">Sin salidas con fecha de despacho registrada.</div>
              ) : (
                <div className="idb-chart-wrap" style={{ height: 290 }}>
                  <ResponsiveContainer width="100%" height="100%">
                    <LineChart data={serieTiempo} margin={{ top: 10, right: 20, left: 0, bottom: 10 }}>
                      <CartesianGrid strokeDasharray="3 3" stroke="#e2e8f0" />
                      <XAxis dataKey="etiqueta" tick={{ fontSize: 11.5 }} />
                      <YAxis tick={{ fontSize: 12 }} />
                      <Tooltip formatter={(val) => fmtNum(val)} />
                      <Legend />
                      <Line
                        type="monotone"
                        dataKey="salidas"
                        name="Total salidas"
                        stroke={colorPlanilla}
                        strokeWidth={2.5}
                        dot={{ r: 3.5 }}
                      />
                      <Line
                        type="monotone"
                        dataKey="instaladas"
                        name="Instaladas"
                        stroke="#16a34a"
                        strokeWidth={2}
                      />
                      <Line
                        type="monotone"
                        dataKey="pendientes"
                        name="Pendientes"
                        stroke="#d97706"
                        strokeWidth={2}
                      />
                    </LineChart>
                  </ResponsiveContainer>
                </div>
              )}
            </section>

            {/* 4. Estado de las salidas */}
            <section className="idb-card">
              <div className="idb-card-head">
                <div>
                  <h2>Estado de las salidas</h2>
                  <p>Instaladas vs pendientes por instalar</p>
                </div>
              </div>

              {errBloque.estado || errBloque.kpis ? (
                <FalloSeccion mensaje={errBloque.estado || errBloque.kpis} />
              ) : (datos.kpis.salidas_totales || 0) === 0 ? (
                <div className="idb-empty">No hay salidas para calcular distribución.</div>
              ) : (
                <>
                  <div className="idb-chart-wrap" style={{ height: 230 }}>
                    <ResponsiveContainer width="100%" height="100%">
                      <PieChart>
                        <Pie
                          data={datos.estado_salidas}
                          dataKey="cantidad"
                          nameKey="label"
                          innerRadius={52}
                          outerRadius={84}
                          paddingAngle={3}
                        >
                          <Cell fill="#16a34a" />
                          <Cell fill="#f59e0b" />
                        </Pie>
                        <Tooltip formatter={(val) => fmtNum(val)} />
                        <Legend />
                      </PieChart>
                    </ResponsiveContainer>
                  </div>
                  <div className="idb-estado-resumen">
                    {datos.estado_salidas.map((e) => (
                      <div key={e.estado} className="idb-estado-pill">
                        <span>{e.label}</span>
                        <strong>
                          {fmtNum(e.cantidad)} ({e.porcentaje}%)
                        </strong>
                      </div>
                    ))}
                  </div>
                </>
              )}
            </section>
          </div>

          {/* ═══ 5. Equipos en técnicos + 6. Salidas por oficina/sede ═══ */}
          <div className="idb-grid-2col">
            {/* 5. Equipos en técnicos */}
            <section className="idb-card">
              <div className="idb-card-head">
                <div>
                  <h2>Equipos en técnicos</h2>
                  <p>Pendientes por instalar · Se resalta &gt; 15 días sin instalar</p>
                </div>
                <span className="idb-count-pill">
                  {fmtNum(datos.equipos_tecnicos?.length)} técnicos
                </span>
              </div>

              {errBloque.tecnicos ? (
                <FalloSeccion mensaje={errBloque.tecnicos} />
              ) : (datos.equipos_tecnicos || []).length === 0 ? (
                <div className="idb-empty">No hay técnicos con equipos pendientes.</div>
              ) : (
                <div className="idb-table-scroll">
                  <table className="idb-table">
                    <thead>
                      <tr>
                        <th>Técnico</th>
                        <th>Pend.</th>
                        <th>Antigüedad</th>
                        <th>Oficinas</th>
                      </tr>
                    </thead>
                    <tbody>
                      {datos.equipos_tecnicos.map((tec) => {
                        const abierto = tecnicoExpandido === tec.tecnico;
                        return (
                          <React.Fragment key={tec.tecnico}>
                            <tr
                              className={`idb-tr-clickable ${tec.alerta_retraso ? 'idb-tr-retraso' : ''}`}
                              onClick={() =>
                                setTecnicoExpandido(abierto ? null : tec.tecnico)
                              }
                            >
                              <td>
                                <strong>{tec.tecnico}</strong>
                              </td>
                              <td>
                                <span className="idb-badge-qty">
                                  {fmtNum(tec.unidades_pendientes)}
                                </span>
                              </td>
                              <td>
                                {tec.fecha_mas_antigua ? (
                                  <span
                                    className={`idb-dias-badge ${tec.alerta_retraso ? 'idb-dias-badge--warn' : ''}`}
                                  >
                                    {tec.dias_sin_instalar} días
                                    {tec.alerta_retraso ? ' (>15d)' : ''}
                                  </span>
                                ) : (
                                  <span className="idb-muted">Sin fecha</span>
                                )}
                              </td>
                              <td className="idb-muted">
                                {tec.oficinas?.slice(0, 2).join(', ') || '—'}
                                {(tec.oficinas?.length || 0) > 2
                                  ? ` +${tec.oficinas.length - 2}`
                                  : ''}
                              </td>
                            </tr>
                            {abierto && (
                              <tr className="idb-tr-detail">
                                <td colSpan={4}>
                                  <div className="idb-tec-equipos">
                                    {(tec.equipos || []).map((eq, i) => (
                                      <div key={i} className="idb-tec-eq-row">
                                        <span>{eq.descripcion}</span>
                                        {eq.serial && <code>{eq.serial}</code>}
                                        {eq.oficina && <span>{eq.oficina}</span>}
                                        {eq.fecha_despacho && <span>{eq.fecha_despacho}</span>}
                                      </div>
                                    ))}
                                  </div>
                                </td>
                              </tr>
                            )}
                          </React.Fragment>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            {/* 6. Salidas por oficina / sede (top 10) */}
            <section className="idb-card">
              <div className="idb-card-head">
                <div>
                  <h2>Salidas por oficina / sede (Top 10)</h2>
                  <p>Sedes con mayor volumen de despachos</p>
                </div>
              </div>

              {errBloque.oficinas ? (
                <FalloSeccion mensaje={errBloque.oficinas} />
              ) : oficinasChartData.length === 0 ? (
                <div className="idb-empty">Sin salidas por oficina registradas.</div>
              ) : (
                <div className="idb-chart-wrap" style={{ height: Math.max(240, oficinasChartData.length * 32 + 40) }}>
                  <ResponsiveContainer width="100%" height="100%">
                    <BarChart
                      data={oficinasChartData}
                      layout="vertical"
                      margin={{ top: 8, right: 20, left: 10, bottom: 8 }}
                    >
                      <CartesianGrid strokeDasharray="3 3" stroke="#e2e8f0" />
                      <XAxis type="number" tick={{ fontSize: 12 }} />
                      <YAxis
                        type="category"
                        dataKey="nombreCorto"
                        width={165}
                        tick={{ fontSize: 11 }}
                      />
                      <Tooltip
                        formatter={(val, name) => [fmtNum(val), name]}
                        labelFormatter={(_, payload) =>
                          payload?.[0]?.payload?.oficina || ''
                        }
                      />
                      <Legend />
                      <Bar dataKey="instaladas" name="Instaladas" stackId="a" fill="#16a34a" />
                      <Bar
                        dataKey="pendientes"
                        name="Pendientes"
                        stackId="a"
                        fill={colorPlanilla}
                        radius={[0, 6, 6, 0]}
                      />
                    </BarChart>
                  </ResponsiveContainer>
                </div>
              )}
            </section>
          </div>

          {/* ═══ 7. Entradas por orden de compra / factura + 8. Préstamos (si aplica) ═══ */}
          <div className={datos.prestamos?.mostrar ? 'idb-grid-2col' : 'idb-grid-1col'}>
            <section className="idb-card">
              <div className="idb-card-head">
                <div>
                  <h2>Entradas por orden de compra / factura</h2>
                  <p>Órdenes recientes registradas en esta planilla</p>
                </div>
                <span className="idb-count-pill">
                  {fmtNum(datos.entradas_por_orden?.length)} órdenes
                </span>
              </div>

              {errBloque.entradas ? (
                <FalloSeccion mensaje={errBloque.entradas} />
              ) : (datos.entradas_por_orden || []).length === 0 ? (
                <div className="idb-empty">No hay entradas registradas con orden o factura.</div>
              ) : (
                <div className="idb-table-scroll">
                  <table className="idb-table">
                    <thead>
                      <tr>
                        <th>Orden / Factura</th>
                        <th>Última fecha</th>
                        <th>Productos</th>
                        <th>Unidades</th>
                      </tr>
                    </thead>
                    <tbody>
                      {datos.entradas_por_orden.map((ord) => (
                        <tr key={ord.orden}>
                          <td>
                            <strong>{ord.orden}</strong>
                          </td>
                          <td>{ord.fecha || <span className="idb-muted">—</span>}</td>
                          <td>{fmtNum(ord.productos_distintos)}</td>
                          <td>
                            <span className="idb-badge-qty">{fmtNum(ord.unidades)}</span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            {errBloque.prestamos && (
              <section className="idb-card">
                <div className="idb-card-head">
                  <div>
                    <h2>Préstamos activos</h2>
                  </div>
                </div>
                <FalloSeccion mensaje={errBloque.prestamos} />
              </section>
            )}
            {datos.prestamos?.mostrar && (
              <section className="idb-card">
                <div className="idb-card-head">
                  <div>
                    <h2>Préstamos activos</h2>
                    <p>Equipos prestados aparte (no cuentan como bodega ni pendiente técnico)</p>
                  </div>
                  <span className="idb-count-pill idb-count-pill--lila">
                    {fmtNum(datos.prestamos.total_unidades)} uds
                  </span>
                </div>

                <div className="idb-table-scroll">
                  <table className="idb-table">
                    <thead>
                      <tr>
                        <th>Descripción</th>
                        <th>Serial</th>
                        <th>Oficina / Destino</th>
                        <th>Cant.</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(datos.prestamos.items || []).map((pr, idx) => (
                        <tr key={pr.id || idx}>
                          <td>{pr.descripcion}</td>
                          <td>
                            {pr.serial ? <code>{pr.serial}</code> : <span className="idb-muted">—</span>}
                          </td>
                          <td>{pr.oficina || <span className="idb-muted">—</span>}</td>
                          <td>
                            <span className="idb-badge-qty">{fmtNum(pr.cantidad)}</span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            )}
          </div>

          {/* ═══ 9. Alertas del análisis (clickables hacia la fila de la planilla) ═══ */}
          <section className="idb-card">
            <div className="idb-card-head">
              <div>
                <h2>Alertas del análisis</h2>
                <p>
                  Haz clic en cualquier alerta para ir directo al registro en la planilla. Los huecos en consecutivos de serial GSB son normales y no se listan.
                </p>
              </div>
              <span
                className={`idb-count-pill ${
                  (datos.alertas?.total || 0) > 0 ? 'idb-count-pill--warn' : 'idb-count-pill--ok'
                }`}
              >
                {fmtNum(datos.alertas?.total)} alertas
              </span>
            </div>

            <div className="idb-alertas-chips">
              <button
                type="button"
                className={`idb-alerta-chip ${filtroAlertaTipo === 'todas' ? 'active' : ''}`}
                onClick={() => setFiltroAlertaTipo('todas')}
              >
                Todas ({fmtNum(datos.alertas?.total)})
              </button>
              <button
                type="button"
                className={`idb-alerta-chip ${filtroAlertaTipo === 'serial_duplicado' ? 'active' : ''}`}
                onClick={() => setFiltroAlertaTipo('serial_duplicado')}
              >
                Seriales duplicados ({fmtNum(datos.alertas?.resumen?.seriales_duplicados)})
              </button>
              <button
                type="button"
                className={`idb-alerta-chip ${filtroAlertaTipo === 'sin_serial_gsb' ? 'active' : ''}`}
                onClick={() => setFiltroAlertaTipo('sin_serial_gsb')}
              >
                Sin serial GSB ({fmtNum(datos.alertas?.resumen?.sin_serial_gsb)})
              </button>
              <button
                type="button"
                className={`idb-alerta-chip ${filtroAlertaTipo === 'salidas_sin_despacho' ? 'active' : ''}`}
                onClick={() => setFiltroAlertaTipo('salidas_sin_despacho')}
              >
                Salidas sin despacho ({fmtNum(datos.alertas?.resumen?.salidas_sin_despacho)})
              </button>
              <button
                type="button"
                className={`idb-alerta-chip ${filtroAlertaTipo === 'fecha_invalida' ? 'active' : ''}`}
                onClick={() => setFiltroAlertaTipo('fecha_invalida')}
              >
                Fechas inválidas ({fmtNum(datos.alertas?.resumen?.fechas_invalidas)})
              </button>
              <button
                type="button"
                className={`idb-alerta-chip ${filtroAlertaTipo === 'salidas_sin_fecha' ? 'active' : ''}`}
                onClick={() => setFiltroAlertaTipo('salidas_sin_fecha')}
              >
                Salidas sin fecha ({fmtNum(datos.alertas?.resumen?.salidas_sin_fecha)})
              </button>
            </div>

            {errBloque.alertas ? (
              <FalloSeccion mensaje={errBloque.alertas} />
            ) : alertasFiltradas.length === 0 ? (
              <div className="idb-empty idb-empty--ok">
                ✓ No se detectaron alertas para el filtro seleccionado.
              </div>
            ) : (
              <div className="idb-table-scroll">
                <table className="idb-table">
                  <thead>
                    <tr>
                      <th>Tipo</th>
                      <th>Detalle</th>
                      <th>Serial / Fila</th>
                      <th>Hoja</th>
                      <th>Acción</th>
                    </tr>
                  </thead>
                  <tbody>
                    {alertasFiltradas.map((al, idx) => (
                      <tr
                        key={`${al.tipo}-${al.serial || al.fila_excel || idx}-${idx}`}
                        className="idb-tr-clickable"
                        onClick={() => irARegistroAlerta(al)}
                      >
                        <td>
                          <span className={`idb-sev-badge idb-sev-badge--${al.severidad}`}>
                            {ALERTA_LABEL[al.tipo] || al.tipo}
                          </span>
                        </td>
                        <td>{al.mensaje}</td>
                        <td>
                          {al.serial ? <code>{al.serial}</code> : ''}
                          {al.fila_excel ? ` Fila #${al.fila_excel}` : ''}
                          {!al.serial && !al.fila_excel ? <span className="idb-muted">—</span> : ''}
                        </td>
                        <td className="idb-muted">{al.hoja || '—'}</td>
                        <td>
                          <span className="idb-link-ir">Ir a fila →</span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </div>
      ) : null}

      {/* ═══ 10. Errores del inventario (E01–E15), independiente del resto ═══ */}
      <SeccionErroresInventario
        planillaId={planillaId}
        planillaNombre={planillaHeader?.nombre}
        colorPlanilla={colorPlanilla}
        filtros={filtros}
        recargaToken={recargaErrores}
      />
    </div>
  );
}
