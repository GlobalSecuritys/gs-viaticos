"""
Utilidades transversales para concurrencia (PostgreSQL advisory locks) e
invalidación de cachés del módulo Inventario.
"""

from typing import Callable, List
from sqlalchemy import text
from sqlalchemy.orm import Session

# Offset fijo para no colisionar con otros advisory locks de la plataforma
_ADVISORY_LOCK_OFFSET = 710_000

_cache_invalidators: List[Callable[[int], None]] = []


def advisory_lock_planilla(db: Session, planilla_id: int) -> None:
    """Adquiere pg_advisory_xact_lock exclusivo para esta planilla dentro de la transacción actual.

    Se libera automáticamente al hacer commit() o rollback() y funciona entre
    múltiples workers y tras reinicios sin usar threading.Lock.
    """
    lock_key = _ADVISORY_LOCK_OFFSET + int(planilla_id)
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})


def registrar_invalidador_cache(fn: Callable[[int], None]) -> None:
    """Registra una función callback(planilla_id) para invalidar cachés tras escrituras."""
    if fn not in _cache_invalidators:
        _cache_invalidators.append(fn)


def invalidar_caches_planilla(planilla_id: int) -> None:
    """Invalida todas las cachés registradas para una planilla tras mutaciones."""
    for fn in list(_cache_invalidators):
        try:
            fn(planilla_id)
        except Exception:
            pass
