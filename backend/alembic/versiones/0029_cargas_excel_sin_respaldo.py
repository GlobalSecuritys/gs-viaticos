"""cargas_excel_sin_respaldo

Revision ID: 0029_cargas_excel_sin_respaldo
Revises: 0028_inventario_indices_busqueda
Create Date: 2026-12-10

Decisión del administrador: la carga de Excel ya no guarda respaldo (él conserva
el Excel descargado).

- inventario_cargas_excel: elimina columnas de respaldo/reversión
  (respaldo_registros, ruta_respaldo_excel, ruta_archivo_original, advertencias,
  revertida_por_id, revertida_en), deja resumen_diff solo con contadores y agrega
  duracion_ms.
- inventario_previsualizaciones_excel: ruta_archivo_tmp pasa a NULL-able y se
  agregan columnas para seguir la aplicación en segundo plano.

El mismo SQL (idempotente) se ejecuta al arrancar la API en
app.services.inventario_excel_carga.asegurar_esquema_cargas_excel.
"""

from typing import Sequence, Union

from alembic import op


revision: str = "0029_cargas_excel_sin_respaldo"
down_revision: Union[str, None] = "0028_inventario_indices_busqueda"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


SQL_UPGRADE = [
    "ALTER TABLE inventario_cargas_excel "
    "DROP COLUMN IF EXISTS respaldo_registros, "
    "DROP COLUMN IF EXISTS ruta_respaldo_excel, "
    "DROP COLUMN IF EXISTS ruta_archivo_original, "
    "DROP COLUMN IF EXISTS advertencias, "
    "DROP COLUMN IF EXISTS revertida_por_id, "
    "DROP COLUMN IF EXISTS revertida_en, "
    "ADD COLUMN IF NOT EXISTS duracion_ms INTEGER;",
    # resumen_diff: conservar solo los contadores (sin listas de filas)
    "UPDATE inventario_cargas_excel SET resumen_diff = ("
    "  SELECT COALESCE(jsonb_object_agg(k, v), '{}'::jsonb) FROM jsonb_each(resumen_diff) AS e(k, v) "
    "  WHERE k IN ('nuevos', 'eliminados', 'cambios_estado', 'cambios_datos', 'sin_cambios')"
    ") WHERE resumen_diff ? 'detalles';",
    "UPDATE inventario_cargas_excel SET estado = 'aplicada' WHERE estado <> 'aplicada';",
    "ALTER TABLE inventario_previsualizaciones_excel "
    "ALTER COLUMN ruta_archivo_tmp DROP NOT NULL, "
    "ADD COLUMN IF NOT EXISTS estado_aplicacion VARCHAR(20), "
    "ADD COLUMN IF NOT EXISTS aplicacion_iniciada_en TIMESTAMP WITHOUT TIME ZONE, "
    "ADD COLUMN IF NOT EXISTS mensaje_aplicacion TEXT, "
    "ADD COLUMN IF NOT EXISTS resultado_aplicacion JSONB;",
]


def upgrade() -> None:
    for sql in SQL_UPGRADE:
        op.execute(sql)


def downgrade() -> None:
    op.execute(
        "ALTER TABLE inventario_previsualizaciones_excel "
        "DROP COLUMN IF EXISTS resultado_aplicacion, "
        "DROP COLUMN IF EXISTS mensaje_aplicacion, "
        "DROP COLUMN IF EXISTS aplicacion_iniciada_en, "
        "DROP COLUMN IF EXISTS estado_aplicacion;"
    )
    op.execute(
        "ALTER TABLE inventario_cargas_excel "
        "DROP COLUMN IF EXISTS duracion_ms, "
        "ADD COLUMN IF NOT EXISTS ruta_archivo_original VARCHAR(500), "
        "ADD COLUMN IF NOT EXISTS ruta_respaldo_excel VARCHAR(500), "
        "ADD COLUMN IF NOT EXISTS respaldo_registros JSONB, "
        "ADD COLUMN IF NOT EXISTS advertencias JSONB, "
        "ADD COLUMN IF NOT EXISTS revertida_por_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL, "
        "ADD COLUMN IF NOT EXISTS revertida_en TIMESTAMP WITHOUT TIME ZONE;"
    )
