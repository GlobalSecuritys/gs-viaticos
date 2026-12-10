"""inventario_planillas.config_excel: estructura y colores aceptados del Excel

Revision ID: 0030_planilla_config_excel
Revises: 0029_cargas_excel_sin_respaldo
"""
import json

from alembic import op

revision = "0030_planilla_config_excel"
down_revision = "0029_cargas_excel_sin_respaldo"
branch_labels = None
depends_on = None


def upgrade() -> None:
    from app.services.inventario_excel_carga import CONFIG_EXCEL_COMWARE, PLANILLA_COMWARE_ID

    op.execute("ALTER TABLE inventario_planillas ADD COLUMN IF NOT EXISTS config_excel JSONB")
    cfg = json.dumps(CONFIG_EXCEL_COMWARE, ensure_ascii=False).replace("'", "''")
    op.execute(
        f"UPDATE inventario_planillas SET config_excel = '{cfg}'::jsonb "
        f"WHERE id = {int(PLANILLA_COMWARE_ID)} AND (config_excel IS NULL OR NOT config_excel ? 'formato_principal')"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE inventario_planillas DROP COLUMN IF EXISTS config_excel")
