from flask import current_app
from sqlalchemy import inspect
from flaskbb.extensions import db_hub


def catalogue_ready():
    """Keep old runtime reads until all new schema objects exist."""
    app = current_app._get_current_object()
    if getattr(app, "_donation_catalogue_ready", False):
        return True
    inspector = inspect(db_hub.get_engine(current_app, bind="hub"))
    names = set(inspector.get_table_names())
    ready = {"donation_tiers", "boosty_donator_role_rules", "boosty_discord_guilds"}.issubset(names)
    if ready and "boosty_discord_role_mappings" in names:
        ready = "donation_tier_id" in {column["name"] for column in inspector.get_columns("boosty_discord_role_mappings")}
    if ready and "boosty_discord_actions" in names:
        columns = {column["name"]: column for column in inspector.get_columns("boosty_discord_actions")}
        ready = "player_id" in columns and columns["account_id"]["nullable"]
    if ready:
        app._donation_catalogue_ready = True
    return ready


def subscription_renewal_ready():
    app = current_app._get_current_object()
    if getattr(app, "_subscription_renewal_ready", False):
        return True
    inspector = inspect(db_hub.get_engine(current_app, bind="hub"))
    ready = "patron_auto_renew" in {column["name"] for column in inspector.get_columns("players")}
    if ready:
        app._subscription_renewal_ready = True
    return ready
