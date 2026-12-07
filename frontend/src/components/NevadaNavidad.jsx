import { useMemo } from 'react';
import './NevadaNavidad.css';

// Nevada sutil de temporada: solo del 1 de diciembre al 6 de enero.
function esTemporadaNavidad(fecha = new Date()) {
  const mes = fecha.getMonth(); // 0 = enero, 11 = diciembre
  return mes === 11 || (mes === 0 && fecha.getDate() <= 6);
}

const CANTIDAD_COPOS = 16;

export default function NevadaNavidad() {
  const copos = useMemo(
    () =>
      Array.from({ length: CANTIDAD_COPOS }, (_, i) => ({
        id: i,
        left: `${Math.random() * 100}%`,
        top: `${4 + Math.random() * 90}%`, // posición fija si se reduce el movimiento
        size: `${14 + Math.random() * 9}px`,
        duration: `${14 + Math.random() * 12}s`,
        delay: `${-Math.random() * 26}s`,
        drift: `${(Math.random() - 0.5) * 80}px`,
        opacity: 0.55 + Math.random() * 0.35,
      })),
    []
  );

  if (!esTemporadaNavidad()) return null;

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
            opacity: c.opacity,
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
