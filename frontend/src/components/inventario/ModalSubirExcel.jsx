import { useEffect, useRef, useState } from 'react';
import {
  aplicarExcelPlanilla,
  consultarEstadoCargaExcel,
  previsualizarExcelPlanilla,
} from '../../services/inventario';
import { formatApiError, motivoErrorApi } from '../../utils/formatError';
import './ModalSubirExcel.css';

const MAX_MB = 20;
const INTERVALO_ESTADO_MS = 3000;
const MAX_FALLOS_CONSULTA = 4;

function motivoError(err, fallback) {
  return motivoErrorApi(err, fallback, 'El servidor');
}

export default function ModalSubirExcel({
  planillaId,
  planillaNombre,
  colorHex = '#2563eb',
  onClose,
  onSuccess,
}) {
  const [paso, setPaso] = useState(1); // 1 = Subir, 2 = Vista previa, 3 = Aplicando/Hecho
  const [archivo, setArchivo] = useState(null);
  const [arrastrando, setArrastrando] = useState(false);
  const [cargando, setCargando] = useState(false);
  const [error, setError] = useState('');
  const [preview, setPreview] = useState(null);

  const [tabDiff, setTabDiff] = useState('');
  const [tabAdv, setTabAdv] = useState('');
  const [verMovsApp, setVerMovsApp] = useState(false);

  const inputRef = useRef(null);
  const backdropRef = useRef(null);
  // Sondeo del estado de la carga: solo mientras el modal está abierto y la carga en curso
  const sondeoRef = useRef(null);
  const montadoRef = useRef(true);

  useEffect(() => {
    montadoRef.current = true;
    return () => {
      montadoRef.current = false;
      clearTimeout(sondeoRef.current);
    };
  }, []);

  useEffect(() => {
    const onKey = (e) => {
      if (e.key === 'Escape' && !cargando) onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose, cargando]);

  const validarYSubir = async (file) => {
    if (!file) return;
    setError('');
    if (!file.name.toLowerCase().endsWith('.xlsx')) {
      setError('Solo se permiten archivos Excel (.xlsx).');
      return;
    }
    if (file.size > MAX_MB * 1024 * 1024) {
      setError(`El archivo supera el límite máximo permitido de ${MAX_MB} MB.`);
      return;
    }

    setArchivo(file);
    setCargando(true);
    try {
      const data = await previsualizarExcelPlanilla(planillaId, file);
      setPreview(data);
      setPaso(2);
      setTabDiff('');
      setTabAdv('');
      setVerMovsApp(false);
    } catch (err) {
      setError(motivoError(err, 'No se pudo procesar el archivo Excel.'));
    } finally {
      setCargando(false);
    }
  };

  const fallarCarga = (mensaje) => {
    clearTimeout(sondeoRef.current);
    if (!montadoRef.current) return;
    setPaso(2);
    setCargando(false);
    setError(mensaje);
  };

  const consultarEstado = (token, fallos = 0) => {
    sondeoRef.current = setTimeout(async () => {
      if (!montadoRef.current) return;
      try {
        const est = await consultarEstadoCargaExcel(planillaId, token);
        if (!montadoRef.current) return;
        if (est.estado === 'aplicada') {
          setCargando(false);
          onSuccess(est);
        } else if (est.estado === 'error') {
          fallarCarga(est.mensaje || 'No se pudo aplicar la carga del Excel.');
        } else {
          consultarEstado(token, 0);
        }
      } catch (err) {
        if (!montadoRef.current) return;
        if (err?.response?.data?.detail || fallos + 1 >= MAX_FALLOS_CONSULTA) {
          fallarCarga(
            err?.response?.data?.detail
              ? formatApiError(err)
              : 'Se perdió la conexión mientras se aplicaba la carga. Actualiza la planilla en unos minutos para ver si quedó aplicada.',
          );
        } else {
          consultarEstado(token, fallos + 1);
        }
      }
    }, INTERVALO_ESTADO_MS);
  };

  const handleConfirmar = async () => {
    if (!preview?.token) return;
    setError('');
    setCargando(true);
    setPaso(3);
    try {
      await aplicarExcelPlanilla(planillaId, preview.token);
      consultarEstado(preview.token);
    } catch (err) {
      fallarCarga(motivoError(err, 'No se pudo aplicar la carga del Excel.'));
    }
  };

  const renderDetalleDiff = () => {
    if (!tabDiff || !preview?.diff?.detalles) return null;
    const lista = preview.diff.detalles[tabDiff] || [];
    if (lista.length === 0) {
      return <p className="mod-xls-dropzone-sub">Sin elementos en esta categoría.</p>;
    }
    return (
      <div className="mod-xls-detail-list">
        {lista.map((item, idx) => (
          <div key={idx} className="mod-xls-detail-row">
            <div>
              <strong>{item.serial || 'Sin serial'}</strong> · {item.descripcion}
            </div>
            <div style={{ color: '#64748b', whiteSpace: 'nowrap' }}>
              {tabDiff === 'cambios_estado'
                ? `${item.estado_anterior} → ${item.estado_nuevo}`
                : tabDiff === 'cambios_datos'
                ? (item.campos || []).map((c) => `${c.campo}: "${c.antes}" → "${c.despues}"`).join(' · ')
                : item.tecnico || item.oficina || item.estado || ''}
            </div>
          </div>
        ))}
      </div>
    );
  };

  const renderDetalleAdv = () => {
    if (!tabAdv || !preview?.advertencias) return null;
    const lista = preview.advertencias[tabAdv] || [];
    if (lista.length === 0) return null;
    return (
      <div className="mod-xls-detail-list">
        {lista.map((item, idx) => (
          <div key={idx} className="mod-xls-detail-row">
            <div>
              {tabAdv === 'seriales_duplicados' ? (
                <>
                  <strong>Serial {item.serial}</strong> ({item.cantidad} veces · filas {(item.filas || []).join(', ')})
                </>
              ) : (
                <>
                  <strong>Fila {item.fila}</strong> · {item.descripcion || item.detalle || 'Registro'}
                </>
              )}
            </div>
            <div style={{ color: '#64748b', whiteSpace: 'nowrap' }}>
              {item.campo ? `${item.campo}: ${item.valor}` : item.serial || item.oficina || ''}
            </div>
          </div>
        ))}
      </div>
    );
  };

  const movsApp = preview?.movimientos_app;
  const totalAdv = preview?.advertencias
    ? (preview.advertencias.seriales_duplicados_total || 0) +
      (preview.advertencias.sin_serial_gsb_total || 0) +
      (preview.advertencias.salidas_sin_despacho_total || 0) +
      (preview.advertencias.fechas_invalidas_total || 0) +
      (preview.advertencias.sin_descripcion_total || 0) +
      (preview.advertencias.colores_no_reconocidos_total || 0)
    : 0;
  const totalColores = preview?.advertencias?.colores_no_reconocidos_total || 0;

  return (
    <div
      className="mod-xls-backdrop"
      ref={backdropRef}
      style={{ '--xls-accent': colorHex }}
      onClick={(e) => {
        if (e.target === backdropRef.current && !cargando) onClose();
      }}
    >
      <div className="mod-xls-card" role="dialog" aria-modal="true" aria-label="Subir Excel actualizado">
        {/* Cabecera */}
        <div className="mod-xls-header">
          <div className="mod-xls-header-icon">📤</div>
          <div>
            <h2 className="mod-xls-titulo">Subir Excel actualizado</h2>
            <p className="mod-xls-subtitulo">
              Planilla: <strong>{planillaNombre}</strong> · Reemplazo completo del inventario
            </p>
          </div>
          <button type="button" className="mod-xls-close" onClick={onClose} disabled={cargando}>
            ✕
          </button>
        </div>

        {/* Stepper */}
        <div className="mod-xls-stepper">
          <div className={`mod-xls-step ${paso === 1 ? 'mod-xls-step--activo' : 'mod-xls-step--hecho'}`}>
            <span className="mod-xls-step-num">{paso > 1 ? '✓' : '1'}</span>
            <span>Subir archivo</span>
          </div>
          <div className="mod-xls-step-sep" />
          <div className={`mod-xls-step ${paso === 2 ? 'mod-xls-step--activo' : paso > 2 ? 'mod-xls-step--hecho' : ''}`}>
            <span className="mod-xls-step-num">{paso > 2 ? '✓' : '2'}</span>
            <span>Vista previa</span>
          </div>
          <div className="mod-xls-step-sep" />
          <div className={`mod-xls-step ${paso === 3 ? 'mod-xls-step--activo' : ''}`}>
            <span className="mod-xls-step-num">3</span>
            <span>Confirmar</span>
          </div>
        </div>

        {/* Cuerpo */}
        <div className="mod-xls-body">
          {error && <div className="mod-xls-err">⚠ {error}</div>}

          {cargando ? (
            <div className="mod-xls-loading">
              <div className="mod-xls-spinner" />
              <span>
                {paso === 3
                  ? 'Aplicando… reemplazando el inventario en la base de datos.'
                  : 'Validando estructura, colores y calculando diferencias...'}
              </span>
            </div>
          ) : paso === 1 ? (
            <>
              <div
                className={`mod-xls-dropzone ${arrastrando ? 'mod-xls-dropzone--drag' : ''}`}
                onClick={() => inputRef.current?.click()}
                onDragOver={(e) => {
                  e.preventDefault();
                  setArrastrando(true);
                }}
                onDragLeave={() => setArrastrando(false)}
                onDrop={(e) => {
                  e.preventDefault();
                  setArrastrando(false);
                  const f = e.dataTransfer?.files?.[0];
                  if (f) validarYSubir(f);
                }}
              >
                <div className="mod-xls-dropzone-icon">📊</div>
                <p className="mod-xls-dropzone-title">
                  Arrastra el archivo .xlsx aquí o haz clic para seleccionarlo
                </p>
                <p className="mod-xls-dropzone-sub">
                  Tamaño máximo: {MAX_MB} MB · En este paso NO se modifica ningún dato todavía.
                </p>
                {archivo && (
                  <div className="mod-xls-file-pill">
                    <span>📄 {archivo.name}</span>
                    <span>({(archivo.size / (1024 * 1024)).toFixed(2)} MB)</span>
                  </div>
                )}
              </div>
              <input
                ref={inputRef}
                type="file"
                accept=".xlsx"
                style={{ display: 'none' }}
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  if (f) validarYSubir(f);
                  e.target.value = '';
                }}
              />
            </>
          ) : preview ? (
            <>
              {/* Resumen de conteos */}
              <div className="mod-xls-kpis">
                <div className="mod-xls-kpi">
                  <span className="mod-xls-kpi-lbl">Total equipos</span>
                  <span className="mod-xls-kpi-val">
                    {Number(preview.resumen?.total_equipos || 0).toLocaleString('es-CO')}
                  </span>
                  <span className="mod-xls-kpi-sub">{preview.resumen?.hoja_leida}</span>
                </div>
                <div className="mod-xls-kpi">
                  <span className="mod-xls-kpi-lbl">En bodega</span>
                  <span className="mod-xls-kpi-val" style={{ color: '#059669' }}>
                    {Number(preview.resumen?.bodega || 0).toLocaleString('es-CO')}
                  </span>
                  {preview.resumen?.bodega_cyan > 0 && (
                    <span className="mod-xls-kpi-sub">
                      Incluye {preview.resumen.bodega_cyan} etiqueta cyan
                    </span>
                  )}
                </div>
                <div className="mod-xls-kpi">
                  <span className="mod-xls-kpi-lbl">Salidas</span>
                  <span className="mod-xls-kpi-val" style={{ color: '#2563eb' }}>
                    {Number(preview.resumen?.salidas || 0).toLocaleString('es-CO')}
                  </span>
                  <span className="mod-xls-kpi-sub">
                    {preview.resumen?.instaladas || 0} inst · {preview.resumen?.pendientes || 0} pend
                  </span>
                </div>
                {preview.resumen?.prestamos > 0 && (
                  <div className="mod-xls-kpi">
                    <span className="mod-xls-kpi-lbl">Préstamos</span>
                    <span className="mod-xls-kpi-val" style={{ color: '#7c3aed' }}>
                      {Number(preview.resumen.prestamos).toLocaleString('es-CO')}
                    </span>
                    <span className="mod-xls-kpi-sub">Aparte de bodega</span>
                  </div>
                )}
              </div>

              {/* Aviso informativo ÁMBAR si hay movimientos en app desde última carga */}
              {movsApp && movsApp.total_en_app > 0 && (
                <div className="mod-xls-aviso-ambar">
                  <div className="mod-xls-aviso-ambar-head">
                    <span>
                      ⚠ Este archivo reemplazará {movsApp.total_en_app} movimiento(s) registrados en la app desde la última carga
                      {movsApp.no_reflejados > 0 ? ` (${movsApp.no_reflejados} no están en este Excel)` : ''}.
                    </span>
                    <button
                      type="button"
                      className="mod-xls-aviso-toggle"
                      onClick={() => setVerMovsApp((v) => !v)}
                    >
                      {verMovsApp ? 'Ocultar detalle' : 'Ver movimientos'}
                    </button>
                  </div>
                  <p className="mod-xls-aviso-ambar-sub">
                    Aviso informativo: el Excel subido representa el inventario real de este momento y puedes confirmar cuando quieras.
                  </p>
                  {verMovsApp && (
                    <div className="mod-xls-detail-list" style={{ background: '#ffffff', marginTop: 10 }}>
                      {(movsApp.movimientos || []).map((m) => (
                        <div key={m.id} className="mod-xls-detail-row">
                          <div>
                            <strong>{m.tipo.toUpperCase()}</strong> · {m.resumen}
                            <div style={{ color: '#64748b', fontSize: 11 }}>
                              {m.usuario} · {m.fecha ? new Date(m.fecha).toLocaleString('es-CO') : ''}
                            </div>
                          </div>
                          <span className={`mod-xls-pill ${m.en_excel ? 'mod-xls-pill--green' : 'mod-xls-pill--amber'}`}>
                            {m.en_excel ? 'En Excel' : 'No en Excel'}
                          </span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}

              {/* Diferencias vs actual */}
              <div className="mod-xls-bloque">
                <h3 className="mod-xls-bloque-titulo">
                  <span>Diferencias vs inventario actual</span>
                  <span style={{ fontSize: 11.5, fontWeight: 500, color: '#64748b' }}>
                    {Number(preview.diff?.sin_cambios || 0).toLocaleString('es-CO')} sin cambios
                  </span>
                </h3>
                <div className="mod-xls-pills-row">
                  <button
                    type="button"
                    className={`mod-xls-pill mod-xls-pill--green ${tabDiff === 'nuevos' ? 'mod-xls-pill--activo' : ''}`}
                    onClick={() => setTabDiff((t) => (t === 'nuevos' ? '' : 'nuevos'))}
                  >
                    + {preview.diff?.nuevos || 0} nuevos
                  </button>
                  <button
                    type="button"
                    className={`mod-xls-pill mod-xls-pill--red ${tabDiff === 'eliminados' ? 'mod-xls-pill--activo' : ''}`}
                    onClick={() => setTabDiff((t) => (t === 'eliminados' ? '' : 'eliminados'))}
                  >
                    − {preview.diff?.eliminados || 0} ya no están
                  </button>
                  <button
                    type="button"
                    className={`mod-xls-pill mod-xls-pill--blue ${tabDiff === 'cambios_estado' ? 'mod-xls-pill--activo' : ''}`}
                    onClick={() => setTabDiff((t) => (t === 'cambios_estado' ? '' : 'cambios_estado'))}
                  >
                    ⇄ {preview.diff?.cambios_estado || 0} cambios de estado
                  </button>
                  <button
                    type="button"
                    className={`mod-xls-pill mod-xls-pill--amber ${tabDiff === 'cambios_datos' ? 'mod-xls-pill--activo' : ''}`}
                    onClick={() => setTabDiff((t) => (t === 'cambios_datos' ? '' : 'cambios_datos'))}
                  >
                    ✎ {preview.diff?.cambios_datos || 0} cambios de datos
                  </button>
                </div>
                {renderDetalleDiff()}
              </div>

              {/* Advertencias detectadas */}
              <div className="mod-xls-bloque">
                <h3 className="mod-xls-bloque-titulo">
                  <span>Advertencias del análisis</span>
                  <span style={{ fontSize: 11.5, fontWeight: 600, color: totalAdv > 0 ? '#b45309' : '#059669' }}>
                    {totalAdv > 0 ? `${totalAdv} observación(es)` : 'Sin advertencias'}
                  </span>
                </h3>
                <div className="mod-xls-pills-row">
                  <button
                    type="button"
                    className={`mod-xls-pill mod-xls-pill--amber ${tabAdv === 'seriales_duplicados' ? 'mod-xls-pill--activo' : ''}`}
                    onClick={() => setTabAdv((t) => (t === 'seriales_duplicados' ? '' : 'seriales_duplicados'))}
                  >
                    Seriales duplicados: {preview.advertencias?.seriales_duplicados_total || 0}
                  </button>
                  <button
                    type="button"
                    className={`mod-xls-pill ${tabAdv === 'sin_serial_gsb' ? 'mod-xls-pill--activo' : ''}`}
                    onClick={() => setTabAdv((t) => (t === 'sin_serial_gsb' ? '' : 'sin_serial_gsb'))}
                  >
                    Sin serial GSB: {preview.advertencias?.sin_serial_gsb_total || 0}
                  </button>
                  <button
                    type="button"
                    className={`mod-xls-pill ${tabAdv === 'salidas_sin_despacho' ? 'mod-xls-pill--activo' : ''}`}
                    onClick={() => setTabAdv((t) => (t === 'salidas_sin_despacho' ? '' : 'salidas_sin_despacho'))}
                  >
                    Salidas sin despacho: {preview.advertencias?.salidas_sin_despacho_total || 0}
                  </button>
                  <button
                    type="button"
                    className={`mod-xls-pill ${tabAdv === 'fechas_invalidas' ? 'mod-xls-pill--activo' : ''}`}
                    onClick={() => setTabAdv((t) => (t === 'fechas_invalidas' ? '' : 'fechas_invalidas'))}
                  >
                    Fechas inválidas: {preview.advertencias?.fechas_invalidas_total || 0}
                  </button>
                  <button
                    type="button"
                    className={`mod-xls-pill ${tabAdv === 'sin_descripcion' ? 'mod-xls-pill--activo' : ''}`}
                    onClick={() => setTabAdv((t) => (t === 'sin_descripcion' ? '' : 'sin_descripcion'))}
                  >
                    Sin descripción: {preview.advertencias?.sin_descripcion_total || 0}
                  </button>
                  {totalColores > 0 ? (
                    <button
                      type="button"
                      className={`mod-xls-pill mod-xls-pill--red ${tabAdv === 'colores_no_reconocidos' ? 'mod-xls-pill--activo' : ''}`}
                      onClick={() => setTabAdv((t) => (t === 'colores_no_reconocidos' ? '' : 'colores_no_reconocidos'))}
                      title="Se cargan como bodega con la marca sin_color y cuentan en E12"
                    >
                      {totalColores} fila{totalColores === 1 ? '' : 's'} con color no reconocido
                    </button>
                  ) : null}
                </div>
                {renderDetalleAdv()}
              </div>
            </>
          ) : null}
        </div>

        {/* Footer */}
        <div className="mod-xls-footer">
          {paso === 2 ? (
            <>
              <button
                type="button"
                className="mod-xls-btn"
                onClick={() => {
                  setPaso(1);
                  setPreview(null);
                  setError('');
                }}
                disabled={cargando}
              >
                ← Cambiar archivo
              </button>
              <button
                type="button"
                className="mod-xls-btn mod-xls-btn--primary"
                onClick={handleConfirmar}
                disabled={cargando}
              >
                Confirmar y reemplazar inventario
              </button>
            </>
          ) : (
            <>
              <span style={{ fontSize: 12, color: '#64748b' }}>
                El inventario actual de la planilla se reemplaza por el contenido del archivo.
              </span>
              <button type="button" className="mod-xls-btn" onClick={onClose} disabled={cargando}>
                Cerrar
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
