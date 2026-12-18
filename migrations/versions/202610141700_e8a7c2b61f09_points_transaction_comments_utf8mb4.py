"""Allow emoji in subscription charge comments.

Revision ID: e8a7c2b61f09
Revises: d32a19c74b60
"""
import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import current_app
from flaskbb.extensions import db_hub

revision = "e8a7c2b61f09"
down_revision = "d32a19c74b60"
branch_labels = None
depends_on = None


def upgrade_comment_charset(connection):
    if connection.dialect.name not in ("mysql", "mariadb"):
        return
    columns = sa.inspect(connection).get_columns("points_transactions")
    column = next(item for item in columns if item["name"] == "comment")
    existing_type = column["type"]
    if (getattr(existing_type, "charset", None) == "utf8mb4"
            or str(getattr(existing_type, "collation", "")).startswith("utf8mb4_")):
        return
    if not isinstance(existing_type, (mysql.TEXT, mysql.TINYTEXT, mysql.MEDIUMTEXT, mysql.LONGTEXT)):
        raise RuntimeError("Expected a MySQL TEXT comment column")
    # Preserve the TEXT size, nullability, default and SQL column comment.
    target_type = existing_type.copy()
    target_type.charset = "utf8mb4"
    target_type.collation = "utf8mb4_unicode_ci"
    operations = Operations(MigrationContext.configure(connection))
    operations.alter_column("points_transactions", "comment", type_=target_type,
        existing_type=existing_type, existing_nullable=column["nullable"],
        existing_server_default=column.get("default"), existing_comment=column.get("comment"))


def upgrade():
    with db_hub.get_engine(current_app, bind="hub").begin() as connection:
        upgrade_comment_charset(connection)


def downgrade():
    # Keep utf8mb4: reverting to utf8 would reject or lose stored emoji.
    pass
