"""Separate automatic renewal from the paid forum subscription.

Revision ID: c72ad18e05f4
Revises: e8a7c2b61f09
"""
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import current_app
from flaskbb.extensions import db_hub

revision = "c72ad18e05f4"
down_revision = "e8a7c2b61f09"
branch_labels = None
depends_on = None


def upgrade_connection(connection):
    columns = {column["name"] for column in sa.inspect(connection).get_columns("players")}
    if "patron_auto_renew" not in columns:
        operations = Operations(MigrationContext.configure(connection))
        operations.add_column("players", sa.Column("patron_auto_renew", sa.Boolean,
            nullable=False, server_default=sa.text("1")))


def upgrade():
    with db_hub.get_engine(current_app, bind="hub").begin() as connection:
        upgrade_connection(connection)


def downgrade():
    # Retain cancellation choices if application code is reverted.
    pass
