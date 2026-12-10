"""inventario_excel_cargas y etiqueta_color

Revision ID: 0027_inventario_excel_cargas
Revises: 0026_escuela_archivos
Create Date: 2026-12-09

Agrega:
- inventario_planillas.color_hex y excel_sync
- inventario_registros.etiqueta_color + indice (planilla_id, estado)
- inventario_previsualizaciones_excel (tokens persistidos con TTL de 15 min)
- inventario_cargas_excel (historial de cargas y respaldos automaticos)
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "0027_inventario_excel_cargas"
down_revision: Union[str, None] = "0026_escuela_archivos"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE inventario_planillas "
        "ADD COLUMN IF NOT EXISTS color_hex VARCHAR(20), "
        "ADD COLUMN IF NOT EXISTS excel_sync BOOLEAN NOT NULL DEFAULT FALSE;"
    )
    op.execute(
        """
        UPDATE inventario_planillas SET
            color_hex = CASE orden
                WHEN 1 THEN '#dc2626'
                WHEN 2 THEN '#2563eb'
                WHEN 3 THEN '#16a34a'
                WHEN 4 THEN '#d97706'
                WHEN 5 THEN '#4f46e5'
                ELSE '#2563eb'
            END
        WHERE color_hex IS NULL;
        """
    )
    op.execute(
        "UPDATE inventario_planillas SET excel_sync = TRUE WHERE fuente = 'app';"
    )

    op.execute(
        "ALTER TABLE inventario_registros "
        "ADD COLUMN IF NOT EXISTS etiqueta_color VARCHAR(20);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_inventario_registros_planilla_estado "
        "ON inventario_registros (planilla_id, estado) WHERE anulado_en IS NULL;"
    )

    op.create_table(
        "inventario_previsualizaciones_excel",
        sa.Column("token", sa.String(length=64), primary_key=True),
        sa.Column(
            "planilla_id",
            sa.Integer(),
            sa.ForeignKey("inventario_planillas.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "usuario_id",
            sa.Integer(),
            sa.ForeignKey("usuarios.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "creado_en",
            sa.DateTime(timezone=False),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("expira_en", sa.DateTime(timezone=False), nullable=False),
        sa.Column("nombre_archivo", sa.String(length=255), nullable=False),
        sa.Column("ruta_archivo_tmp", sa.String(length=500), nullable=False),
        sa.Column("resumen", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("diff", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("advertencias", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("movimientos_app", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("filas_parseadas", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("usado", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.create_index(
        "ix_inv_prev_excel_planilla_id",
        "inventario_previsualizaciones_excel",
        ["planilla_id"],
    )
    op.create_index(
        "ix_inv_prev_excel_expira_en",
        "inventario_previsualizaciones_excel",
        ["expira_en"],
    )

    op.create_table(
        "inventario_cargas_excel",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "planilla_id",
            sa.Integer(),
            sa.ForeignKey("inventario_planillas.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "usuario_id",
            sa.Integer(),
            sa.ForeignKey("usuarios.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("usuario_nombre", sa.String(length=120), nullable=True),
        sa.Column(
            "fecha",
            sa.DateTime(timezone=False),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("nombre_archivo", sa.String(length=255), nullable=False),
        sa.Column("ruta_archivo_original", sa.String(length=500), nullable=False),
        sa.Column("ruta_respaldo_excel", sa.String(length=500), nullable=True),
        sa.Column("respaldo_registros", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("resumen_diff", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("advertencias", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("total_equipos", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("bodega", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("salidas", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pendientes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("instaladas", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("prestamos", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("estado", sa.String(length=20), nullable=False, server_default="aplicada"),
        sa.Column(
            "revertida_por_id",
            sa.Integer(),
            sa.ForeignKey("usuarios.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("revertida_en", sa.DateTime(timezone=False), nullable=True),
    )
    op.create_index(
        "ix_inv_cargas_excel_planilla_id",
        "inventario_cargas_excel",
        ["planilla_id"],
    )
    op.create_index(
        "ix_inv_cargas_excel_fecha",
        "inventario_cargas_excel",
        ["fecha"],
    )


def downgrade() -> None:
    op.drop_index("ix_inv_cargas_excel_fecha", table_name="inventario_cargas_excel")
    op.drop_index("ix_inv_cargas_excel_planilla_id", table_name="inventario_cargas_excel")
    op.drop_table("inventario_cargas_excel")

    op.drop_index("ix_inv_prev_excel_expira_en", table_name="inventario_previsualizaciones_excel")
    op.drop_index("ix_inv_prev_excel_planilla_id", table_name="inventario_previsualizaciones_excel")
    op.drop_table("inventario_previsualizaciones_excel")

    op.execute("DROP INDEX IF EXISTS ix_inventario_registros_planilla_estado;")
    op.execute("ALTER TABLE inventario_registros DROP COLUMN IF EXISTS etiqueta_color;")
    op.execute("ALTER TABLE inventario_planillas DROP COLUMN IF EXISTS excel_sync;")
    op.execute("ALTER TABLE inventario_planillas DROP COLUMN IF EXISTS color_hex;")
