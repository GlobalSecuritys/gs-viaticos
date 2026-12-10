"""Hora de Bogotá (UTC-5, sin horario de verano).

Convención de la BD: las fechas-hora se guardan en UTC sin zona (como en Render).
Para mostrarlas se convierten aquí a hora de Bogotá.
"""

from datetime import datetime, timedelta, timezone
from typing import Optional

BOGOTA = timezone(timedelta(hours=-5), "America/Bogota")


def ahora_utc() -> datetime:
    """Fecha-hora actual en UTC, sin zona (para guardar en la BD)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def ahora_bogota() -> datetime:
    return datetime.now(BOGOTA)


def a_bogota(dt_utc: Optional[datetime]) -> Optional[datetime]:
    if dt_utc is None:
        return None
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    return dt_utc.astimezone(BOGOTA)


def fmt_bogota(dt_utc: Optional[datetime]) -> Optional[str]:
    """dd/mm/aaaa hh:mm en hora de Bogotá."""
    d = a_bogota(dt_utc)
    return d.strftime("%d/%m/%Y %H:%M") if d else None
