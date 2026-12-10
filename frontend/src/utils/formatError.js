export function formatApiError(err, fallback = 'Ha ocurrido un error') {
    const detail = err.response?.data?.detail;
    if (!detail) return fallback;
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail)) {
        return detail
            .map((item) => {
                if (typeof item === 'string') return item;
                if (item?.msg) return item.msg.replace(/^Value error,\s*/, '');
                return JSON.stringify(item);
            })
            .join('. ');
    }
    if (typeof detail === 'object') {
        if (detail.msg) return detail.msg.replace(/^Value error,\s*/, '');
        return JSON.stringify(detail);
    }
    return fallback;
}

/**
 * Motivo corto y concreto de un error de API para mostrar en pantalla
 * (el detalle técnico queda en el log del backend).
 * `sujeto` nombra lo que tardó, p. ej. 'El dashboard'.
 */
export function motivoErrorApi(err, fallback = 'Ha ocurrido un error', sujeto = 'El servidor') {
    if (err?.response?.data?.detail) return formatApiError(err, fallback);
    if (err?.code === 'ECONNABORTED') return `${sujeto} tardó demasiado en responder. Intenta de nuevo con ↻.`;
    if (!err?.response) return 'No hay conexión con el servidor. Revisa tu internet e intenta de nuevo.';
    const st = err.response.status;
    if (st === 401) return 'Tu sesión expiró. Vuelve a iniciar sesión.';
    if (st === 403) return 'No tienes permiso para ver esta información.';
    if (st === 404) return 'No se encontró la planilla solicitada.';
    if (st >= 500) return `El servidor tuvo un error (código ${st}). Intenta de nuevo en unos segundos.`;
    return fallback;
}
