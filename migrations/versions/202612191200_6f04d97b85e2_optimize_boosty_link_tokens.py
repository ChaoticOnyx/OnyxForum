"""Index link token lookups and store the next eligible delivery attempt."""

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import current_app

from flaskbb.extensions import db_hub


revision = "6f04d97b85e2"
down_revision = "c72ad18e05f4"
branch_labels = None
depends_on = None

TOKEN_TABLE = "boosty_link_tokens"
ACCOUNT_TABLE = "boosty_accounts"
INDEXES = (
    ("ix_boosty_link_tokens_account_created", ["account_id", "created_at", "id"]),
    ("ix_boosty_link_tokens_account_delivery", ["account_id", "used_at", "message_sent_at"]),
    ("ix_boosty_link_tokens_cleanup", ["used_at", "message_sent_at", "expires_at", "id"]),
)


def upgrade():
    with db_hub.get_engine(current_app, bind="hub").begin() as connection:
        inspector = sa.inspect(connection)
        operations = Operations(MigrationContext.configure(connection))
        if "link_message_retry_at" not in {column["name"] for column in inspector.get_columns(ACCOUNT_TABLE)}:
            operations.add_column(ACCOUNT_TABLE, sa.Column("link_message_retry_at", sa.DateTime(timezone=True)))
        existing = {index["name"] for index in inspector.get_indexes(TOKEN_TABLE)}
        for name, columns in INDEXES:
            if name not in existing:
                operations.create_index(name, TOKEN_TABLE, columns)


def downgrade():
    with db_hub.get_engine(current_app, bind="hub").begin() as connection:
        operations = Operations(MigrationContext.configure(connection))
        for name, _ in reversed(INDEXES):
            operations.drop_index(name, table_name=TOKEN_TABLE)
        operations.drop_column(ACCOUNT_TABLE, "link_message_retry_at")
