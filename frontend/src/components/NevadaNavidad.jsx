import { useEffect, useMemo, useState } from 'react';
import './NevadaNavidad.css';

// Nevada sutil de temporada: solo del 1 de diciembre al 6 de enero.
function esTemporadaNavidad(fecha = new Date()) {
  const mes = fecha.getMonth(); // 0 = enero, 11 = diciembre
  return mes === 11 || (mes === 0 && fecha.getDate() <= 6);
}

const CANTIDAD_COPOS = 16;
const CLAVE_SESION = 'gs_nevada_vista';
// Duración total de la nevada (máx. retraso + máx. caída) antes de quitarla.
const DURACION_TOTAL_MS = 16000;

function yaSeMostro() {
  try {
    return sessionStorage.getItem(CLAVE_SESION) === '1';
  } catch {
    return false;
  }
}

export default function NevadaNavidad() {
  // Solo una vez por sesión: al abrir la plataforma cae una vez y desaparece.
  const [visible] = useState(() => esTemporadaNavidad() && !yaSeMostro());
  const [terminada, setTerminada] = useState(false);

  const copos = useMemo(
    () =>
      Array.from({ length: CANTIDAD_COPOS }, (_, i) => ({
        id: i,
        left: `${Math.random() * 100}%`,
        top: `${4 + Math.random() * 90}%`, // posición fija si se reduce el movimiento
        size: `${14 + Math.random() * 9}px`,
        duration: `${8 + Math.random() * 4}s`,
        delay: `${Math.random() * 4}s`,
        drift: `${(Math.random() - 0.5) * 80}px`,
        opacity: 0.55 + Math.random() * 0.35,
      })),
    []
  );

  useEffect(() => {
    if (!visible) return undefined;
    try {
      sessionStorage.setItem(CLAVE_SESION, '1');
    } catch {
      /* sin sessionStorage: se muestra igual, una vez por carga */
    }
    const t = setTimeout(() => setTerminada(true), DURACION_TOTAL_MS);
    return () => clearTimeout(t);
  }, [visible]);

  if (!visible || terminada) return null;

  return (
    <div className="nevada-navidad" aria-hidden="true">
      {copos.map((c) => (
        <span
          key={c.id}
          className="nevada-copo"
          style={{
            left: c.left,
            fontSize: c.size,
            animationDuration: c.duration,
            animationDelay: c.delay,
            '--opacidad': c.opacity,
            '--deriva': c.drift,
            '--top-quieto': c.top,
          }}
        >
          ❄
        </span>
      ))}
    </div>
  );
}
