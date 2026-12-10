"""
Modelos ORM para la gestión app-managed de inventario (Comware y futuras planillas).

inventario_registros: cada fila es una unidad física (estado: stock | pendiente | instalado).
inventario_historial_movimientos: log inmutable de cada operación (entrada, salida, instalación…).

Nota: las FKs a inventario_planillas y usuarios usan use_alter=True para evitar
problemas de orden de resolución en SQLAlchemy cuando los modelos se importan en
distintos módulos.
"""

from datetime import date, datetime
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
# Importar InventarioPlanilla para que su tabla quede en el mismo metadata
from app.models.inventario import InventarioPlanilla  # noqa: F401


class InventarioRegistro(Base):
    """Una unidad física dentro de una planilla app-managed.

    Estados:
      stock     → en bodega (hoja INVENTARIO GENERAL)
      pendiente → despachada, pendiente de instalación (hoja SALIDAS)
      instalado → ya instalada en sitio (hoja SALIDAS, con fecha y oficina)
      anulado   → anulada (soft-delete; anulado_en IS NOT NULL)
    """

    __tablename__ = "inventario_registros"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    planilla_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("inventario_planillas.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    hoja: Mapped[str] = mapped_column(
        String(60), nullable=False, server_default="INVENTARIO GENERAL"
    )
    estado: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="stock", index=True
    )  # stock | pendiente | instalado

    # ── Datos de compra / ingreso ─────────────────────────────────────────────
    fecha: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    numero_orden: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    codigo_barras: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    descripcion: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    cantidad: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1", default=1)
    id_equipo: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    serial: Mapped[Optional[str]] = mapped_column(String(120), nullable=True, index=True)
    concatenado: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)

    # ── Datos de despacho (hoja SALIDAS) ─────────────────────────────────────
    oficina: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    tecnico: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    fecha_despacho: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    observacion: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    numero_orden_despacho: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    # ── Datos de instalación ──────────────────────────────────────────────────
    oficina_instalada: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    fecha_instalacion: Mapped[Optional[date]] = mapped_column(Date, nullable=True)

    # ── Extra (columnas futuras del Excel sin campo propio) ───────────────────
    etiqueta_color: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    datos_extra: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    # ── Auditoría ─────────────────────────────────────────────────────────────
    creado_en: Mapped[datetime] = mapped_column(
        DateTime(timezone=False), nullable=False, server_default=func.now()
    )
    actualizado_en: Mapped[datetime] = mapped_column(
        DateTime(timezone=False), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    creado_por_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("usuarios.id", ondelete="SET NULL"), nullable=True
    )

    # ── Anulación (soft-delete) ───────────────────────────────────────────────
    motivo_devolucion: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    motivo_anulacion: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    anulado_en: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=False), nullable=True
    )
    anulado_por_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("usuarios.id", ondelete="SET NULL"), nullable=True
    )


class InventarioHistorialMovimiento(Base):
    """Log inmutable de cada operación sobre una planilla app-managed."""

    __tablename__ = "inventario_historial_movimientos"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    planilla_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("inventario_planillas.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    tipo: Mapped[str] = mapped_column(String(30), nullable=False)
    # entrada | salida | instalacion | devolucion | anulacion
    usuario_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("usuarios.id", ondelete="SET NULL"), nullable=True
    )
    fecha: Mapped[datetime] = mapped_column(
        DateTime(timezone=False), nullable=False, server_default=func.now(), index=True
    )
    detalle_items: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    datos_despacho: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    motivo: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    resumen_texto: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class InventarioPrevisualizacionExcel(Base):
    """Token de previsualización de carga Excel almacenado en BD con TTL de 15 minutos."""

    __tablename__ = "inventario_previsualizaciones_excel"

    token: Mapped[str] = mapped_column(String(64), primary_key=True)
    planilla_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("inventario_planillas.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    usuario_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("usuarios.id", ondelete="SET NULL"), nullable=True
    )
    creado_en: Mapped[datetime] = mapped_column(
        DateTime(timezone=False), nullable=False, server_default=func.now()
    )
    expira_en: Mapped[datetime] = mapped_column(
        DateTime(timezone=False), nullable=False, index=True
    )
    nombre_archivo: Mapped[str] = mapped_column(String(255), nullable=False)
    # Solo se usa en planillas con fuente='excel' (el archivo ES la fuente de datos).
    # En planillas app-managed (Comware) el Excel subido no se guarda en disco.
    ruta_archivo_tmp: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    resumen: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # Columnas pesadas (filas_parseadas ~5 MB para ~10.000 filas): diferidas para que
    # validar el token o consultar el estado no las descarguen; solo se leen al aplicar.
    diff: Mapped[dict] = mapped_column(JSONB, nullable=False, deferred=True)
    advertencias: Mapped[dict] = mapped_column(JSONB, nullable=False, deferred=True)
    movimientos_app: Mapped[dict] = mapped_column(JSONB, nullable=False, deferred=True)
    filas_parseadas: Mapped[list] = mapped_column(JSONB, nullable=False, deferred=True)
    usado: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false", default=False)
    # Estado de la aplicación en segundo plano: NULL | aplicando | aplicada | error
    estado_aplicacion: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    aplicacion_iniciada_en: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=False), nullable=True
    )
    mensaje_aplicacion: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    resultado_aplicacion: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)


class InventarioCargaExcel(Base):
    """Registro liviano de cada carga de Excel: quién, cuándo, qué archivo y contadores.

    No guarda respaldo de registros ni copia del archivo: el administrador conserva
    el Excel descargado como respaldo.
    """

    __tablename__ = "inventario_cargas_excel"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    planilla_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("inventario_planillas.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    usuario_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("usuarios.id", ondelete="SET NULL"), nullable=True
    )
    usuario_nombre: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    fecha: Mapped[datetime] = mapped_column(
        DateTime(timezone=False), nullable=False, server_default=func.now(), index=True
    )
    nombre_archivo: Mapped[str] = mapped_column(String(255), nullable=False)
    # Solo contadores: nuevos, eliminados, cambios_estado, cambios_datos, sin_cambios
    resumen_diff: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    total_equipos: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)
    bodega: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)
    salidas: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)
    pendientes: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)
    instaladas: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)
    prestamos: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)
    duracion_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    estado: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="aplicada", default="aplicada"
    )
