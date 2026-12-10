import React, { useCallback, useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { motivoErrorApi } from '../../../utils/formatError';
import { obtenerErroresPlanilla, obtenerFilasError } from '../../../services/inventario';

const GRAVEDADES = ['Alta', 'Media', 'Baja'];
const PAGINA = 200;

function fmtNum(n) {
  return Number(n || 0).toLocaleString('es-CO');
}

/**
 * Sección "Errores del inventario" (E01–E15) del dashboard.
 * Carga al abrir y con ↻ (recargaToken); sin refresco automático.
 * Solo describe: qué error, cuántos y en qué filas.
 */
export default function SeccionErroresInventario({ planillaId, planillaNombre, colorPlanilla, filtros, recargaToken }) {
  const navigate = useNavigate();
  const [datos, setDatos] = useState(null);
  const [cargando, setCargando] = useState(true);
  const [error, setError] = useState('');
  const [abierto, setAbierto] = useState(null); // código expandido
  const [detalle, setDetalle] = useState(null);
  const [cargandoDetalle, setCargandoDetalle] = useState(false);
  const [errorDetalle, setErrorDetalle] = useState('');

  const cargar = useCallback(
    async (forzar) => {
      setCargando(true);
      setError('');
      try {
        setDatos(await obtenerErroresPlanilla(planillaId, filtros, { forzar }));
      } catch (err) {
        setError(motivoErrorApi(err, 'No se pudieron calcular los errores del inventario.', 'El cálculo de errores'));
      } finally {
        setCargando(false);
      }
    },
    [planillaId, filtros]
  );

  useEffect(() => {
    setAbierto(null);
    setDetalle(null);
    cargar(recargaToken > 0);
  }, [cargar, recargaToken]);

  const cargarFilas = async (codigo, offset = 0) => {
    setCargandoDetalle(true);
    setErrorDetalle('');
    try {
      const resp = await obtenerFilasError(planillaId, codigo, filtros, { offset, limit: PAGINA });
      setDetalle((prev) =>
        offset > 0 && prev?.codigo === codigo ? { ...resp, filas: [...prev.filas, ...resp.filas] } : resp
      );
    } catch (err) {
      setErrorDetalle(motivoErrorApi(err, 'No se pudieron cargar las filas de este error.', 'La lista de filas'));
    } finally {
      setCargandoDetalle(false);
    }
  };

  const alternar = (e) => {
    if (abierto === e.codigo) {
      setAbierto(null);
      setDetalle(null);
      return;
    }
    setAbierto(e.codigo);
    setDetalle(null);
    if (e.cantidad_filas > 0) cargarFilas(e.codigo, 0);
  };

  const irAFila = (f) => {
    const qs = new URLSearchParams();
    qs.set('planilla', String(planillaId));
    if (f.fila_excel) qs.set('fila', String(f.fila_excel));
    if (f.serial) qs.set('serial', f.serial);
    navigate(`/inventario?${qs.toString()}`);
  };

  const pg = datos?.por_gravedad || {};

  return (
    <section className="idb-card idb-errores">
      <div className="idb-card-head">
        <div>
          <h2>Errores del inventario</h2>
          <p className="idb-errores-planilla">
            <span className="idb-color-sphere idb-color-sphere--sm" style={{ backgroundColor: colorPlanilla }} />
            {planillaNombre || `Planilla #${planillaId}`}
            {datos ? ` · ${fmtNum(datos.total_filas_con_error)} filas con algún error de ${fmtNum(datos.total_filas_planilla)}` : ''}
          </p>
        </div>
        {datos?.calculado_en ? <span className="idb-muted">Calculado: {datos.calculado_en}</span> : null}
      </div>

      {cargando && !datos ? (
        <div className="idb-empty">Calculando errores…</div>
      ) : error ? (
        <div className="idb-empty idb-empty--error">
          ⚠ {error}{' '}
          <button type="button" className="idb-btn idb-btn--sm" onClick={() => cargar(true)}>
            Reintentar
          </button>
        </div>
      ) : datos ? (
        <>
          <div className="idb-errores-cards">
            {GRAVEDADES.map((g) => (
              <div key={g} className={`idb-grav-card idb-grav-card--${g.toLowerCase()}`}>
                <span className="idb-grav-label">Gravedad {g}</span>
                <strong>{fmtNum(pg[g]?.filas)}</strong>
                <span className="idb-muted">
                  filas · {pg[g]?.errores || 0} tipo{pg[g]?.errores === 1 ? '' : 's'} de error
                </span>
              </div>
            ))}
          </div>

          <div className="idb-table-scroll">
            <table className="idb-table idb-errores-tabla">
              <thead>
                <tr>
                  <th>Código</th>
                  <th>Error</th>
                  <th>Gravedad</th>
                  <th className="idb-num">Casos</th>
                  <th className="idb-num">Filas</th>
                </tr>
              </thead>
              <tbody>
                {datos.errores.map((e) => {
                  const cero = e.cantidad_filas === 0;
                  const exp = abierto === e.codigo;
                  return (
                    <React.Fragment key={e.codigo}>
                      <tr
                        className={`idb-tr-clickable ${cero ? 'idb-tr-ok' : ''} ${exp ? 'idb-tr-abierta' : ''}`}
                        onClick={() => alternar(e)}
                        title={e.descripcion}
                      >
                        <td>
                          <code>{e.codigo}</code>
                        </td>
                        <td>
                          {e.titulo}
                          {e.detalle ? (
                            <span className="idb-muted">
                              {' '}
                              ({Object.entries(e.detalle).map(([k, v]) => `${fmtNum(v)} ${k}`).join(' + ')})
                            </span>
                          ) : null}
                        </td>
                        <td>
                          <span className={`idb-grav-badge idb-grav-badge--${e.gravedad.toLowerCase()}`}>{e.gravedad}</span>
                        </td>
                        <td className="idb-num">{cero ? <span className="idb-ok">0 ✓</span> : fmtNum(e.casos)}</td>
                        <td className="idb-num">{cero ? <span className="idb-ok">0</span> : fmtNum(e.cantidad_filas)}</td>
                      </tr>
                      {exp ? (
                        <tr className="idb-tr-detalle">
                          <td colSpan={5}>
                            <p className="idb-nota">{e.descripcion}</p>
                            {cero ? (
                              <div className="idb-empty idb-empty--ok">✓ No hay filas con este error.</div>
                            ) : errorDetalle ? (
                              <div className="idb-empty idb-empty--error">⚠ {errorDetalle}</div>
                            ) : !detalle && cargandoDetalle ? (
                              <div className="idb-empty">Cargando filas…</div>
                            ) : detalle ? (
                              <>
                                {e.codigo === 'E10' && detalle.grupos?.length ? (
                                  <ul className="idb-variantes">
                                    {detalle.grupos.map((g, i) => (
                                      <li key={i}>
                                        <strong>{g.campo}:</strong>{' '}
                                        {g.variantes.map((v) => `${v.nombre} (${v.filas})`).join(' / ')}
                                      </li>
                                    ))}
                                  </ul>
                                ) : null}
                                <div className="idb-table-scroll idb-errores-filas">
                                  <table className="idb-table">
                                    <thead>
                                      <tr>
                                        <th>Fila Excel</th>
                                        <th>Serial GSB</th>
                                        <th>Descripción</th>
                                        <th>Campo</th>
                                        <th>Problema</th>
                                        <th />
                                      </tr>
                                    </thead>
                                    <tbody>
                                      {detalle.filas.map((f, i) => (
                                        <tr key={`${f.registro_id || f.fila_excel}-${i}`}>
                                          <td>{f.fila_excel ?? <span className="idb-muted">no está</span>}</td>
                                          <td>{f.serial ? <code>{f.serial}</code> : <span className="idb-muted">no está</span>}</td>
                                          <td>{f.descripcion || <span className="idb-muted">no está</span>}</td>
                                          <td>{f.campo}</td>
                                          <td>{f.problema}</td>
                                          <td>
                                            <button type="button" className="idb-link-ir idb-btn-link" onClick={() => irAFila(f)}>
                                              Ir a fila →
                                            </button>
                                          </td>
                                        </tr>
                                      ))}
                                    </tbody>
                                  </table>
                                </div>
                                <div className="idb-errores-pie">
                                  <span className="idb-muted">
                                    Mostrando {fmtNum(detalle.filas.length)} de {fmtNum(detalle.total)} filas
                                  </span>
                                  {detalle.filas.length < detalle.total ? (
                                    <button
                                      type="button"
                                      className="idb-btn idb-btn--sm"
                                      disabled={cargandoDetalle}
                                      onClick={() => cargarFilas(e.codigo, detalle.filas.length)}
                                    >
                                      {cargandoDetalle ? 'Cargando…' : `Ver ${Math.min(PAGINA, detalle.total - detalle.filas.length)} más`}
                                    </button>
                                  ) : null}
                                </div>
                              </>
                            ) : null}
                          </td>
                        </tr>
                      ) : null}
                    </React.Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
          <p className="idb-nota">
            Los huecos en el consecutivo de serial GSB son normales y no cuentan como error. El informe solo describe
            los errores; no propone correcciones.
          </p>
        </>
      ) : null}
    </section>
  );
}
