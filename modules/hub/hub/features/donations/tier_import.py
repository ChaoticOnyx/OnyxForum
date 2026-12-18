"""One-time import of the legacy cfg into the subscription catalogue."""
import ast
import datetime
import inspect
import json
from pathlib import Path
import sqlalchemy as sa


def read_legacy_tiers(path):
    tree = ast.parse(Path(path).read_text(encoding="utf-8-sig"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "PATRON_TIERS" for target in node.targets):
            tiers = ast.literal_eval(node.value)
            return [dict(tier, description=inspect.cleandoc(tier.get("description") or "")) for tier in tiers]
    raise ValueError("PATRON_TIERS was not found in the import source")


def catalogue_tables(metadata):
    tiers = sa.Table("donation_tiers", metadata,
        sa.Column("id", sa.Integer, sa.ForeignKey("patron_types.id", ondelete="RESTRICT"), primary_key=True, autoincrement=False),
        sa.Column("type", sa.String(32), nullable=False, index=True),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("image", sa.String(2048), nullable=False),
        sa.Column("price_opyxes", sa.Integer, nullable=False),
        sa.Column("discord_role", sa.String(50), nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.text("1")),
        sa.Column("deleted_at", sa.DateTime, nullable=True, index=True),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False))
    rules = sa.Table("boosty_donator_role_rules", metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("guild_id", sa.String(64), nullable=False, index=True),
        sa.Column("role_id", sa.String(64), nullable=False),
        sa.Column("mode", sa.String(32), nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.text("1")),
        sa.UniqueConstraint("guild_id", "role_id", name="uq_boosty_donator_guild_role"))
    return tiers, rules


def _rows(connection, table):
    return [dict(row._mapping) if hasattr(row, "_mapping") else dict(row) for row in connection.execute(table.select()).fetchall()]


def _name(value):
    return str(value or "").strip().casefold().replace("ё", "е")


def import_catalogue(connection, seed, overrides=None, donor_rules=None):
    """Idempotent import preserving player IDs and administrator edits."""
    metadata = sa.MetaData()
    legacy = sa.Table("patron_types", metadata, autoload_with=connection)
    tiers, rules = catalogue_tables(metadata)
    guilds = sa.Table("boosty_discord_guilds", metadata, sa.Column("guild_id", sa.String(64), primary_key=True))
    guilds.create(connection, checkfirst=True)
    tiers.create(connection, checkfirst=True)
    rules.create(connection, checkfirst=True)
    old_rows = _rows(connection, legacy)
    by_type = {row["type"]: row for row in old_rows}
    seeds = {tier["type"]: dict(tier, **(overrides or {}).get(tier["type"], {})) for tier in seed}
    next_id = max([row["id"] for row in old_rows] + [0]) + 1
    for tier_type in seeds:
        if tier_type not in by_type:
            row = {"id": next_id, "type": tier_type, "cost_dollars": 0, "discord_role": ""}
            connection.execute(legacy.insert().values(**row))
            by_type[tier_type] = row
            next_id += 1
    existing_ids = {row["id"] for row in _rows(connection, tiers)}
    now = datetime.datetime.utcnow()
    order = {tier["type"]: index for index, tier in enumerate(seed)}
    all_legacy = {row["id"]: row for row in old_rows}
    all_legacy.update({row["id"]: row for row in by_type.values()})
    for row in all_legacy.values():
        if row["id"] in existing_ids:
            continue
        tier = seeds.get(row["type"])
        connection.execute(tiers.insert().values(
            id=row["id"], type=row["type"], title=tier["title"] if tier else row["type"],
            description=tier.get("description", "") if tier else "",
            image=tier.get("image", "") if tier else "",
            price_opyxes=int(tier["price_opyxes"]) if tier else max(int(row.get("cost_dollars") or 0), 1),
            discord_role=str(row.get("discord_role") or ""),
            position=order.get(row["type"], len(seed)), enabled=bool(tier and by_type[row["type"]]["id"] == row["id"]),
            created_at=now, updated_at=now))
    if not _rows(connection, rules):
        seen = set()
        for rule in donor_rules or []:
            key = (str(rule["guild_id"]), str(rule["role_id"]))
            if key in seen:
                continue
            seen.add(key)
            connection.execute(rules.insert().values(guild_id=key[0], role_id=key[1],
                mode=rule.get("mode", "Permanent"), enabled=rule.get("enabled", True)))
    inspector = sa.inspect(connection)
    if "boosty_discord_role_mappings" in inspector.get_table_names():
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        operations = Operations(MigrationContext.configure(connection))
        if "donation_tier_id" not in {column["name"] for column in inspector.get_columns("boosty_discord_role_mappings")}:
            operations.add_column("boosty_discord_role_mappings", sa.Column("donation_tier_id", sa.Integer, nullable=True))
            operations.create_index("ix_boosty_mapping_donation_tier", "boosty_discord_role_mappings", ["donation_tier_id"])
            if connection.dialect.name != "sqlite":
                operations.create_foreign_key("fk_boosty_mapping_donation_tier", "boosty_discord_role_mappings",
                    "donation_tiers", ["donation_tier_id"], ["id"], ondelete="RESTRICT")
        mappings = sa.Table("boosty_discord_role_mappings", sa.MetaData(), autoload_with=connection)
        catalogue = _rows(connection, tiers)
        for mapping in _rows(connection, mappings):
            if mapping.get("donation_tier_id"):
                continue
            matches = [tier for tier in catalogue if tier["enabled"] and
                ((_name(mapping.get("tier_name")) and _name(tier["title"]) == _name(mapping["tier_name"])) or
                 (tier["discord_role"] and tier["discord_role"] == mapping["role_id"]))]
            if len(matches) == 1:
                tier = matches[0]
                connection.execute(mappings.update().where(mappings.c.id == mapping["id"]).values(donation_tier_id=tier["id"], tier_name=tier["title"]))
    if "boosty_discord_actions" in inspector.get_table_names():
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        operations = Operations(MigrationContext.configure(connection))
        columns = {column["name"]: column for column in sa.inspect(connection).get_columns("boosty_discord_actions")}
        if "player_id" not in columns:
            operations.add_column("boosty_discord_actions", sa.Column("player_id", sa.Integer, nullable=True))
            if connection.dialect.name != "sqlite":
                operations.create_foreign_key("fk_boosty_discord_action_player", "boosty_discord_actions", "players", ["player_id"], ["id"], ondelete="SET NULL")
        if not columns["account_id"]["nullable"]:
            if connection.dialect.name == "sqlite":
                with operations.batch_alter_table("boosty_discord_actions") as batch:
                    batch.alter_column("account_id", existing_type=sa.Integer(), nullable=True)
            else:
                operations.alter_column("boosty_discord_actions", "account_id", existing_type=sa.Integer(), nullable=True)
    known_guilds = {row["guild_id"] for row in _rows(connection, guilds)}
    role_guilds = {row["guild_id"] for row in _rows(connection, rules)}
    if "boosty_discord_role_mappings" in inspector.get_table_names():
        role_guilds.update(row["guild_id"] for row in _rows(connection, mappings))
    for guild_id in role_guilds - known_guilds:
        connection.execute(guilds.insert().values(guild_id=guild_id))
    return {"tiers": len(_rows(connection, tiers)), "donator_rules": len(_rows(connection, rules))}
