"""Move subscription tiers and donor role rules into the hub database.

Revision ID: d32a19c74b60
Revises: 748ed765d2b1
"""
import json
from pathlib import Path
from flask import current_app
from flaskbb.extensions import db_hub
from hub.features.donations.tier_import import import_catalogue, read_legacy_tiers
from hub.features.donations.boosty.settings import get_settings
from hub.features.donations.boosty.role_policy import donator_rules

revision = "d32a19c74b60"
down_revision = "748ed765d2b1"
branch_labels = None
depends_on = None


def upgrade():
    root = Path(__file__).resolve().parents[2]
    source = root / "modules/hub/hub/configs/patron_tiers.cfg"
    seed = read_legacy_tiers(source) if source.exists() else json.loads((root / "migrations/data/donation_tiers.json").read_text(encoding="utf-8"))
    settings = get_settings()
    overrides = json.loads(settings.get("boosty_patron_tiers") or "{}")
    with db_hub.get_engine(current_app, bind="hub").begin() as connection:
        import_catalogue(connection, seed, overrides, donator_rules(settings))


def downgrade():
    # Retain catalogue data and stable player IDs when reverting application
    # code. Dropping the catalogue would discard administrator-created tiers.
    pass
