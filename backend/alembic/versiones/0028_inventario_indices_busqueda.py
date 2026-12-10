"""inventario_indices_busqueda

Revision ID: 0028_inventario_indices_busqueda
Revises: 0027_inventario_excel_cargas
Create Date: 2026-12-10

Agrega extension pg_trgm e indices parciales sobre inventario_registros para
acelerar paginacion (planilla_id, id) y busquedas (serial, descripcion, tecnico,
estado) sin traer todas las filas al navegador.
"""

from typing import Sequence, Union

from alembic import op


revision: str = "0028_inventario_indices_busqueda"
down_revision: Union[str, None] = "0027_inventario_excel_cargas"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")

    # Paginacion ordenada por id dentro de cada planilla (solo registros activos)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_inv_reg_planilla_id_activo "
        "ON inventario_registros (planilla_id, id) WHERE anulado_en IS NULL;"
    )
    # Busquedas exactas/prefijo por serial, descripcion normalizada y tecnico
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_inv_reg_planilla_serial_upper "
        "ON inventario_registros (planilla_id, UPPER(serial)) WHERE anulado_en IS NULL;"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_inv_reg_planilla_desc_upper "
        "ON inventario_registros (planilla_id, UPPER(descripcion)) WHERE anulado_en IS NULL;"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_inv_reg_planilla_tecnico_upper "
        "ON inventario_registros (planilla_id, UPPER(tecnico)) WHERE anulado_en IS NULL;"
    )
    # Trigramas GIN para busquedas parciales LIKE '%...%' rapidas sobre ~10k filas
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_inv_reg_serial_trgm "
        "ON inventario_registros USING gin (UPPER(COALESCE(serial, '')) gin_trgm_ops) "
        "WHERE anulado_en IS NULL;"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_inv_reg_desc_trgm "
        "ON inventario_registros USING gin (UPPER(COALESCE(descripcion, '')) gin_trgm_ops) "
        "WHERE anulado_en IS NULL;"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_inv_reg_tecnico_trgm "
        "ON inventario_registros USING gin (UPPER(COALESCE(tecnico, '')) gin_trgm_ops) "
        "WHERE anulado_en IS NULL;"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_inv_reg_tecnico_trgm;")
    op.execute("DROP INDEX IF EXISTS ix_inv_reg_desc_trgm;")
    op.execute("DROP INDEX IF EXISTS ix_inv_reg_serial_trgm;")
    op.execute("DROP INDEX IF EXISTS ix_inv_reg_planilla_tecnico_upper;")
    op.execute("DROP INDEX IF EXISTS ix_inv_reg_planilla_desc_upper;")
    op.execute("DROP INDEX IF EXISTS ix_inv_reg_planilla_serial_upper;")
    op.execute("DROP INDEX IF EXISTS ix_inv_reg_planilla_id_activo;")
