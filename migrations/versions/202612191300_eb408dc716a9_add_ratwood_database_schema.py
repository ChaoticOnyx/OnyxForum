"""Select the game database schema for each server."""

import sqlalchemy as sa
from alembic import op


revision = "eb408dc716a9"
down_revision = "6f04d97b85e2"
branch_labels = None
depends_on = None


def upgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("servers")}
    if "database_schema" not in columns:
        op.add_column("servers", sa.Column("database_schema", sa.String(16), nullable=False, server_default="erro"))
    if "tg_base" in columns:
        op.execute("""
            UPDATE servers
            SET database_schema = CASE
                WHEN id = 'ratwood' THEN 'ratwood'
                WHEN tg_base THEN 'tg'
                ELSE 'erro'
            END
        """)
        op.drop_column("servers", "tg_base")


def downgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("servers")}
    if "tg_base" not in columns:
        op.add_column("servers", sa.Column("tg_base", sa.Boolean(), nullable=False, server_default=sa.false()))
    if "database_schema" in columns:
        op.execute("UPDATE servers SET tg_base = CASE WHEN database_schema IN ('tg', 'ratwood') THEN 1 ELSE 0 END")
        op.drop_column("servers", "database_schema")
