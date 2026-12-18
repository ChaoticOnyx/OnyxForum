"""Standalone regression tests using SQLite and mocked external services.

Run: python tests/unit/test_boosty_workflows.py
No application startup, production database, Boosty or Discord connection.
"""
import asyncio
import datetime
import importlib
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa
from flask import Flask
from sqlalchemy.orm import relationship, scoped_session, sessionmaker
from sqlalchemy.ext.declarative import declarative_base

ROOT = Path(__file__).resolve().parents[2]
BOOSTY = ROOT / "modules/hub/hub/features/donations/boosty"


def now():
    return datetime.datetime.now(datetime.timezone.utc)


class UTCDateTime(sa.TypeDecorator):
    impl = sa.DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return value.replace(tzinfo=None) if value else value

    def process_result_value(self, value, dialect):
        return value.replace(tzinfo=datetime.timezone.utc) if value else value


class BoostyWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.previous_modules = {}
        def module(name, **values):
            cls.previous_modules[name] = sys.modules.get(name)
            obj = types.ModuleType(name)
            obj.__dict__.update(values)
            sys.modules[name] = obj
            return obj
        cls.module = staticmethod(module)
        cls.session = scoped_session(sessionmaker())
        cls.Base = declarative_base()
        cls.Base.query = cls.session.query_property()
        class PatronType(cls.Base):
            __tablename__ = "patron_types"
            id = sa.Column(sa.Integer, primary_key=True)
            type = sa.Column(sa.String(32))
            cost_dollars = sa.Column(sa.Float, default=0)
            discord_role = sa.Column(sa.String(50), default="")
        cls.PatronType = PatronType
        class Player(cls.Base):
            __tablename__ = "players"
            id = sa.Column(sa.Integer, primary_key=True)
            discord_user_id = sa.Column(sa.String)
            patron_type_id = sa.Column(sa.Integer)
            patron_until_date = sa.Column(sa.Date)
        class PointsTransaction(cls.Base):
            __tablename__ = "points_transactions"
            id = sa.Column(sa.Integer, primary_key=True)
            player_id = sa.Column(sa.Integer, sa.ForeignKey("players.id"))
            change = sa.Column(sa.Float)
            player = relationship(Player)
        cls.Player, cls.Points = Player, PointsTransaction
        cls.db = types.SimpleNamespace(Model=cls.Base, session=cls.session, get_engine=lambda *args, **kwargs: cls.session().get_bind())
        for name in ("Integer", "String", "Text", "Numeric", "Boolean", "JSON"):
            setattr(cls.db, name, getattr(sa, name))
        cls.discord = types.SimpleNamespace()
        module("flaskbb.extensions", db=cls.db, db_hub=cls.db, discordClient=cls.discord)
        module("flaskbb.utils.helpers", time_utcnow=now)
        module("flaskbb.utils.database", UTCDateTime=UTCDateTime)
        module("hub.models", Player=Player, PatronType=PatronType, PointsTransaction=PointsTransaction, DiscordUser=object, HubLog=object)
        module("_boosty_regression", __path__=[str(BOOSTY.parent)])
        module("_boosty_regression.boosty", __path__=[str(BOOSTY)])
        cls.values = {"boosty_integration_enabled": True, "boosty_automatic_linking_enabled": True,
            "boosty_automatic_opyx_enabled": True, "boosty_discord_sync_enabled": False,
            "boosty_opyx_rate": "2", "boosty_rounding": "floor", "boosty_minimum_donation": "0",
            "boosty_maximum_opyx_enabled": False, "boosty_bonus_enabled": False,
            "boosty_message_token": "Code {token}, until {expiresAt}", "boosty_message_opyx_credited": "{opix}"}
        module("_boosty_regression.boosty.settings", get_settings=lambda: cls.values)
        cls.events = []
        module("_boosty_regression.boosty.webhooks", queue_event=lambda *args, **kwargs: cls.events.append(args))
        def add_points(player, amount, **kwargs):
            points = PointsTransaction(player=player, change=amount)
            cls.session.add(points)
            cls.session.flush()
            return points
        module("_boosty_regression.actions", add_points_transaction_and_notify=add_points,
               dispatch_points_transaction_notifications=lambda *args: cls.session.expunge_all())
        def load(name):
            fullname = "_boosty_regression.boosty." + name
            spec = importlib.util.spec_from_file_location(fullname, BOOSTY / (name + ".py"))
            obj = importlib.util.module_from_spec(spec)
            cls.previous_modules[fullname] = sys.modules.get(fullname)
            sys.modules[fullname] = obj
            spec.loader.exec_module(obj)
            return obj
        parent_spec = importlib.util.spec_from_file_location("_boosty_regression.models", BOOSTY.parent / "models.py")
        parent_models = importlib.util.module_from_spec(parent_spec)
        cls.previous_modules["_boosty_regression.models"] = sys.modules.get("_boosty_regression.models")
        sys.modules["_boosty_regression.models"] = parent_models
        parent_spec.loader.exec_module(parent_models)
        cls.DonationTier = parent_models.DonationTier
        for name in ("api", "constants", "opyx", "formatting", "models", "role_policy", "service", "discord_roles"):
            setattr(cls, name, load(name))
        cls.management = importlib.import_module("_boosty_regression.management")
        cls.tier_import = importlib.import_module("_boosty_regression.tier_import")

    @classmethod
    def tearDownClass(cls):
        cls.session.remove()
        for name, previous in cls.previous_modules.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous

    def setUp(self):
        self.engine = sa.create_engine("sqlite:///:memory:")
        self.session.remove()
        self.session.configure(bind=self.engine)
        self.Base.metadata.create_all(self.engine)
        self.app = Flask(__name__)
        self.app.config["BOOSTY_LINK_MESSAGE_RETRY_SECONDS"] = 15
        self.context = self.app.app_context()
        self.context.push()
        self.values["boosty_discord_sync_enabled"] = False
        self.values["boosty_donator_roles"] = "[]"
        self.events.clear()
        self.sent = []
        testcase = self
        class Client:
            timeout = 30
            retries = 3
            def __init__(self, *args):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def ensure_authenticated(self):
                pass
            def find_dialog_id(self, user_id, *args):
                return str(user_id)
            def send_dialog_message(self, dialog_id, message):
                testcase.sent.append((dialog_id, message))
        self.client_patch = patch.object(self.service, "BoostyApiClient", Client)
        self.client_patch.start()

    def tearDown(self):
        self.client_patch.stop()
        self.session.remove()
        self.context.pop()
        self.engine.dispose()

    def set_rules(self, values):
        self.models.BoostyDonatorRoleRule.query.delete()
        for value in values:
            self.session.add(self.models.BoostyDonatorRoleRule(**value))
        self.session.commit()

    def event(self, event_type="get_gift", user=123):
        return {"eventType": event_type, "amount": "500", "createdAt": int(now().timestamp()),
            "levelId": 44, "user": {"id": user, "name": "Donator", "email": "gift@example.com"}}

    def link(self, account, balance=0, active=False):
        player = self.Player(discord_user_id="999", patron_type_id=1 if active else None,
            patron_until_date=now().date() + datetime.timedelta(days=10) if active else None)
        self.session.add(player)
        self.session.flush()
        self.session.add(self.models.BoostyAccountLink(account=account, player=player, forum_user_id=100))
        if balance:
            self.session.add(self.Points(player=player, change=balance))
        self.session.commit()
        return player

    def create_tier(self, title="Грузчик", tier_type="cargo", price=5):
        legacy = self.PatronType(type=tier_type, cost_dollars=0, discord_role="77")
        self.session.add(legacy)
        self.session.flush()
        tier = self.DonationTier(id=legacy.id, type=tier_type, title=title,
            description="Описание", image="", price_opyxes=price, discord_role="77", enabled=True, position=legacy.id)
        self.session.add(tier)
        self.session.commit()
        return tier

    def test_cfg_import_preserves_ids_values_and_saved_edits(self):
        seed = self.tier_import.read_legacy_tiers(ROOT / "modules/hub/hub/configs/patron_tiers.cfg")
        self.assertEqual(len(seed), 8)
        self.session.add(self.PatronType(id=17, type="cargo", cost_dollars=5, discord_role="77"))
        self.session.add(self.PatronType(id=3, type="engineer", cost_dollars=15, discord_role="88"))
        self.session.commit()
        with self.engine.begin() as connection:
            result = self.tier_import.import_catalogue(connection, seed)
        self.assertEqual(result["tiers"], 8)
        cargo = self.DonationTier.query.get(17)
        self.assertEqual(cargo.title, seed[0]["title"])
        self.assertEqual(cargo.price_opyxes, seed[0]["price_opyxes"])
        self.assertEqual(cargo.discord_role, "77")
        cargo.title = "Изменённое название"
        self.session.commit()
        with self.engine.begin() as connection:
            self.tier_import.import_catalogue(connection, seed)
        self.session.expire_all()
        self.assertEqual(self.DonationTier.query.get(17).title, "Изменённое название")
        self.assertEqual(self.DonationTier.query.count(), 8)

    def test_migration_upgrades_old_mapping_and_action_schema(self):
        engine = sa.create_engine("sqlite:///:memory:")
        metadata = sa.MetaData()
        legacy = sa.Table("patron_types", metadata, sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("type", sa.String), sa.Column("cost_dollars", sa.Float), sa.Column("discord_role", sa.String))
        players = sa.Table("players", metadata, sa.Column("id", sa.Integer, primary_key=True))
        accounts = sa.Table("boosty_accounts", metadata, sa.Column("id", sa.Integer, primary_key=True))
        mappings = sa.Table("boosty_discord_role_mappings", metadata, sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("guild_id", sa.String), sa.Column("tier_id", sa.String), sa.Column("tier_name", sa.String),
            sa.Column("role_id", sa.String), sa.Column("enabled", sa.Boolean))
        actions = sa.Table("boosty_discord_actions", metadata, sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("account_id", sa.Integer, sa.ForeignKey("boosty_accounts.id"), nullable=False),
            sa.Column("action", sa.String), sa.Column("status", sa.String))
        metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(legacy.insert().values(id=17, type="cargo", cost_dollars=5, discord_role="77"))
            connection.execute(accounts.insert().values(id=1))
            connection.execute(actions.insert().values(id=1, account_id=1, action="Assign", status="Processed"))
            connection.execute(mappings.insert().values(id=1, guild_id="1", tier_id="44", tier_name="Грузчик", role_id="77", enabled=True))
            self.tier_import.import_catalogue(connection, [dict(type="cargo", title="Грузчик", description="", image="", price_opyxes=5)])
        inspector = sa.inspect(engine)
        self.assertIn("donation_tier_id", {column["name"] for column in inspector.get_columns("boosty_discord_role_mappings")})
        self.assertIn("player_id", {column["name"] for column in inspector.get_columns("boosty_discord_actions")})
        self.assertTrue(next(column for column in inspector.get_columns("boosty_discord_actions") if column["name"] == "account_id")["nullable"])
        with engine.connect() as connection:
            self.assertEqual(connection.execute(sa.text("SELECT donation_tier_id FROM boosty_discord_role_mappings WHERE id=1")).scalar(), 17)
            self.assertEqual(connection.execute(sa.text("SELECT COUNT(*) FROM boosty_discord_actions")).scalar(), 1)
        engine.dispose()

    def test_tier_crud_common_save_and_revision_conflict(self):
        tier = self.create_tier()
        rows = self.management.tier_payload()
        revision = self.management.editor_revision(rows)
        rows[0]["title"] = "Новое название"
        rows.append(dict(id=None, type="new_tier", title="Новый уровень", description="", image="", price_opyxes=15, discord_role="", enabled=True))
        self.management.save_tiers(rows, revision)
        self.assertEqual(self.DonationTier.query.count(), 2)
        self.assertEqual(self.DonationTier.query.get(tier.id).title, "Новое название")
        with self.assertRaises(ValueError):
            self.management.save_tiers(rows, revision)
        self.session.rollback()
        rows = self.management.tier_payload()
        rows[0]["price_opyxes"] = -1
        with self.assertRaises(ValueError):
            self.management.save_tiers(rows)
        self.session.rollback()
        self.assertEqual(self.DonationTier.query.get(tier.id).price_opyxes, 5)
        self.management.save_tiers([])
        self.assertEqual(self.DonationTier.query.filter_by(deleted_at=None).count(), 0)
        self.assertIsNotNone(self.DonationTier.query.get(tier.id))

    def test_common_discord_save_preserves_unchanged_rule_ids(self):
        tier = self.create_tier()
        payload = [{"guild_id": "1", "donator_rules": [dict(role_id="11", mode="BalanceBased", enabled=True),
            dict(role_id="12", mode="Permanent", enabled=True)], "mappings": [dict(id=None, role_id="77", tier_id=str(tier.id), enabled=True)]}]
        self.management.save_discord(payload)
        original_ids = {rule.role_id: rule.id for rule in self.models.BoostyDonatorRoleRule.query.all()}
        mapping_id = self.models.BoostyDiscordRoleMapping.query.one().id
        payload = self.management.discord_payload()
        revision = self.management.editor_revision(payload)
        self.management.save_discord(payload, revision)
        self.assertEqual(original_ids, {rule.role_id: rule.id for rule in self.models.BoostyDonatorRoleRule.query.all()})
        self.assertEqual(self.models.BoostyDiscordRoleMapping.query.one().id, mapping_id)
        self.assertEqual(self.models.BoostyDiscordGuild.query.count(), 1)
        payload[0]["donator_rules"][1]["role_id"] = "11"
        with self.assertRaises(ValueError):
            self.management.save_discord(payload)
        self.session.rollback()
        self.assertEqual(self.models.BoostyDonatorRoleRule.query.count(), 2)

    def test_persisted_rule_deletes_immediately_without_other_edits(self):
        self.management.save_discord([dict(guild_id="1", donator_rules=[dict(role_id="11", mode="BalanceBased", enabled=True),
            dict(role_id="12", mode="Permanent", enabled=True)], mappings=[])])
        before = self.management.discord_payload()
        rule_id = before[0]["donator_rules"][0]["id"]
        revision = self.management.delete_discord_rule("donator", rule_id, self.management.editor_revision(before))
        self.assertIsNone(self.models.BoostyDonatorRoleRule.query.get(rule_id))
        self.assertEqual(self.models.BoostyDonatorRoleRule.query.one().role_id, "12")
        self.assertEqual(revision, self.management.editor_revision(self.management.discord_payload()))
        self.management.delete_discord_rule("donator", self.models.BoostyDonatorRoleRule.query.one().id, revision)
        self.assertEqual(self.models.BoostyDonatorRoleRule.query.count(), 0)
        self.assertEqual(self.discord_roles.donator_rules(), [])

    def test_rule_delete_queues_each_recorded_forum_member_once(self):
        self.management.save_discord([dict(guild_id="1", donator_rules=[
            dict(role_id="11", mode="BalanceBased", enabled=True)], mappings=[])])
        for user_id in ("999", "998"):
            player = self.Player(discord_user_id=user_id)
            self.session.add(player)
            self.session.flush()
            self.session.add(self.models.BoostyDiscordAction(player_id=player.id, discord_user_id=user_id,
                guild_id="1", role_id="11", action="Assign", status="Processed"))
        self.session.commit()
        rule_id = self.models.BoostyDonatorRoleRule.query.one().id
        self.management.delete_discord_rule("donator", rule_id,
            self.management.editor_revision(self.management.discord_payload()))
        removals = self.models.BoostyDiscordAction.query.filter_by(action="RemoveRole").all()
        self.assertEqual({row.discord_user_id for row in removals}, {"999", "998"})
        self.assertTrue(all(row.player_id for row in removals))
        self.management.queue_recorded_role_removal("1", "11")
        self.session.commit()
        self.assertEqual(self.models.BoostyDiscordAction.query.filter_by(action="RemoveRole").count(), 2)

    def test_periodic_check_covers_tracked_forum_roles_without_boosty_link(self):
        tier = self.create_tier()
        player = self.Player(discord_user_id="999", patron_type_id=tier.id,
            patron_until_date=now().date()+datetime.timedelta(days=2))
        untracked = self.Player(discord_user_id="998", patron_type_id=tier.id,
            patron_until_date=now().date()+datetime.timedelta(days=2))
        self.session.add_all([player, untracked])
        self.session.flush()
        self.session.add(self.models.BoostyDiscordRoleMapping(guild_id="1", tier_id="forum:{}".format(tier.id),
            donation_tier_id=tier.id, role_id="77", enabled=True))
        self.session.add(self.models.BoostyDiscordAction(player_id=player.id, discord_user_id="999",
            guild_id="1", role_id="77", action="Assign", status="Processed"))
        self.session.commit()
        player_id = player.id
        self.values["boosty_discord_sync_enabled"] = True
        with patch.object(self.discord_roles, "_synchronize_roles") as dispatch:
            self.assertEqual(self.discord_roles.queue_changed_balance_roles(), 0)
            dispatch.assert_not_called()
            player.patron_until_date = now().date()
            self.session.commit()
            self.assertEqual(self.discord_roles.queue_changed_balance_roles(), 1)
            queued = self.models.BoostyDiscordAction.query.filter_by(action="Sync", status="Pending").all()
            self.assertEqual([row.player_id for row in queued], [player_id])
            self.discord_roles.queue_changed_balance_roles()
            self.assertEqual(dispatch.call_count, 1)

    def test_forum_tier_role_works_without_boosty_link_and_ignores_boosty_status(self):
        tier = self.create_tier()
        player = self.Player(discord_user_id="999", patron_type_id=tier.id,
            patron_until_date=now().date()+datetime.timedelta(days=2))
        self.session.add(player)
        self.session.add(self.models.BoostyDiscordRoleMapping(guild_id="1", tier_id="forum:{}".format(tier.id),
            donation_tier_id=tier.id, role_id="77", enabled=True))
        self.session.commit()
        player_id = player.id
        self.values["boosty_discord_sync_enabled"] = True
        role = types.SimpleNamespace(id=77)
        changes = []
        class Member:
            roles = []
            async def add_roles(self, value):
                self.roles.append(value); changes.append("Assign")
            async def remove_roles(self, value):
                self.roles.remove(value); changes.append("Remove")
        member = Member()
        class Guild:
            async def fetch_member(self, user):return member
            async def fetch_roles(self):return [role]
        async def fetch_guild(guild_id):return Guild()
        self.discord.fetch_guild = fetch_guild
        def synchronize():
            with patch.object(self.discord_roles, "_synchronize_roles"):
                ids = self.discord_roles.queue_forum_player_role_sync(player_id)
            self.assertEqual(len(ids), 1)
            asyncio.run(self.discord_roles._run_role_sync(ids[0]))
            self.assertEqual(self.models.BoostyDiscordAction.query.get(ids[0]).status, "Processed")
        synchronize()
        self.assertEqual(changes, ["Assign"])
        player = self.Player.query.get(player_id)
        player.patron_until_date = now().date()
        self.session.commit()
        synchronize()
        self.assertEqual(changes, ["Assign", "Remove"])

    def test_gift_receipt_credits_once_and_purchase_never_credits(self):
        account = self.models.BoostyAccount(external_id="123")
        self.session.add(account)
        self.session.flush()
        self.link(account)
        payload = self.event()
        operation, created = self.service.ingest_event(payload)
        self.assertTrue(created)
        self.assertEqual(operation.operation_type, "GiftReceived")
        self.session.commit()
        operation_id = operation.id
        self.assertEqual(self.service.process_operation(operation_id).status, "Processed")
        self.assertEqual(self.service.process_operation(operation_id).status, "Processed")
        self.assertEqual(self.Points.query.count(), 1)
        self.assertEqual(self.Points.query.one().change, 1000)
        self.assertFalse(self.service.ingest_event(payload)[1])
        purchase, _ = self.service.ingest_event(self.event("buy_gift"))
        self.assertEqual(purchase.status, "Ignored")
        self.session.commit()
        self.assertEqual(self.Points.query.count(), 1)

    def test_code_delivery_is_independent_of_sync_and_attempt_exhaustion(self):
        operation, _ = self.service.ingest_event(self.event())
        operation.processing_attempts = 99
        self.session.commit()
        self.assertEqual(operation.status, "PendingLink")
        self.assertEqual(self.service.send_pending_link_tokens(), 1)
        self.assertEqual(len(self.sent), 1)
        token = self.models.BoostyLinkToken.query.one()
        self.assertIsNotNone(token.message_sent_at)
        self.assertEqual(self.service.send_pending_link_tokens(), 0)
        self.assertEqual(len(self.sent), 1)

    def test_failed_delivery_gets_replacement_without_reissuing_delivered_code(self):
        operation, _ = self.service.ingest_event(self.event())
        self.session.commit()
        token, raw = self.service.ensure_link_token(operation.account)
        self.assertTrue(raw)
        token.send_error = "Temporary transport failure"
        token.expires_at = now() - datetime.timedelta(seconds=60)
        token.created_at = now() - datetime.timedelta(seconds=60)
        self.session.commit()
        self.assertEqual(self.service.send_pending_link_tokens(), 1)
        self.assertEqual(self.models.BoostyLinkToken.query.count(), 2)
        for item in self.models.BoostyLinkToken.query.all():
            item.expires_at = now() - datetime.timedelta(seconds=60)
            item.created_at = now() - datetime.timedelta(seconds=60)
        self.session.commit()
        self.assertEqual(self.service.send_pending_link_tokens(), 0)
        self.assertEqual(len(self.sent), 1)

    def test_existing_delivered_code_is_found_behind_newer_unsent_codes(self):
        account = self.models.BoostyAccount(external_id="123")
        self.session.add(account)
        self.session.flush()
        delivered, _ = self.service.ensure_link_token(account)
        earlier = now() - datetime.timedelta(days=1)
        delivered.created_at = delivered.expires_at = delivered.message_sent_at = earlier
        self.session.flush()
        newer, _ = self.service.ensure_link_token(account, allow_reissue=True)
        self.session.commit()
        token, raw = self.service.ensure_link_token(account)
        self.assertEqual(token.id, delivered.id)
        self.assertIsNone(raw)
        self.assertGreater(newer.expires_at, now())
        self.assertEqual(self.models.BoostyLinkToken.query.count(), 2)

    def test_reissue_expires_active_unused_codes_with_one_update(self):
        account = self.models.BoostyAccount(external_id="123")
        self.session.add(account)
        self.session.flush()
        table = self.models.BoostyLinkToken
        future = now() + datetime.timedelta(hours=1)
        self.session.add_all([
            table(account=account, token_hash="old-{}".format(i), token_hint="old", expires_at=future)
            for i in range(10)
        ])
        self.session.commit()
        statements = []

        def capture(conn, cursor, statement, params, context, executemany):
            statements.append(statement)

        sa.event.listen(self.engine, "before_cursor_execute", capture)
        replacement, raw = self.service.ensure_link_token(account, allow_reissue=True)
        sa.event.remove(self.engine, "before_cursor_execute", capture)
        self.assertTrue(raw)
        self.assertEqual(len([s for s in statements if s.startswith("UPDATE boosty_link_tokens")]), 1)
        self.assertFalse(any(s.startswith("SELECT") and "boosty_link_tokens" in s for s in statements))
        self.session.commit()
        self.assertEqual(table.query.filter(table.expires_at > now()).one().id, replacement.id)

    def test_cleanup_keeps_sent_used_and_in_flight_tokens(self):
        account = self.models.BoostyAccount(external_id="123")
        table = self.models.BoostyLinkToken
        old = now() - datetime.timedelta(days=1)
        self.session.add_all([
            table(account=account, token_hash="expired", token_hint="old", expires_at=old),
            table(account=account, token_hash="expired2", token_hint="old", expires_at=old),
            table(account=account, token_hash="used", token_hint="old", expires_at=old, used_at=old),
            table(account=account, token_hash="sent", token_hint="old", expires_at=old, message_sent_at=old),
            table(account=account, token_hash="in-flight", token_hint="new", expires_at=now() + datetime.timedelta(minutes=5)),
        ])
        self.session.commit()
        self.assertEqual(self.service.cleanup_unsent_link_tokens(batch_size=1, max_batches=1), 1)
        self.assertEqual(self.service.cleanup_unsent_link_tokens(batch_size=1), 1)
        self.assertEqual({row.token_hash for row in table.query.all()}, {"used", "sent", "in-flight"})
        self.assertEqual(self.service.cleanup_unsent_link_tokens(all_unsent=True, max_batches=None), 1)
        self.assertEqual({row.token_hash for row in table.query.all()}, {"used", "sent"})

    def test_missing_dialog_backs_off_without_issuing_a_token(self):
        operation, _ = self.service.ingest_event(self.event())
        self.session.commit()
        index = self.service._link_job_dialog_index()
        index.completed_at = self.api.time.monotonic()
        with patch.object(self.service.BoostyApiClient, "find_dialog_id", return_value=None) as lookup:
            self.assertEqual(self.service.send_pending_link_tokens(), 0)
            self.assertEqual(self.service.send_pending_link_tokens(), 0)
            lookup.assert_called_once()
        self.assertEqual(self.models.BoostyLinkToken.query.count(), 0)
        self.assertGreater(operation.account.link_message_retry_at, now())

    def test_oauth_failure_stops_delivery_before_issuing_tokens(self):
        self.service.ingest_event(self.event(user=1))
        self.service.ingest_event(self.event(user=2))
        self.session.commit()
        with patch.object(self.service.BoostyApiClient, "ensure_authenticated", side_effect=self.api.BoostyOAuthError("invalid_grant")) as auth:
            with self.assertRaises(self.api.BoostyOAuthError):
                self.service.send_pending_link_tokens()
            auth.assert_called_once()
        self.assertEqual(self.models.BoostyLinkToken.query.count(), 0)

    def test_ignored_gift_recovery_is_idempotent(self):
        account = self.models.BoostyAccount(external_id="123")
        operation = self.models.BoostyOperation(account=account, external_id="old-gift", amount=500,
            currency="RUB", status="Ignored", operation_type="Unknown", source_created_at=now(),
            description="Boosty event (get_gift)", ignored_reason="Unsupported Boosty event type: get_gift",
            raw_payload=self.event())
        self.session.add(operation)
        self.session.commit()
        self.assertEqual(self.service.requeue_ignored_gifts(), 1)
        self.session.commit()
        self.assertEqual(self.service.requeue_ignored_gifts(), 0)
        self.assertEqual(operation.status, "New")
        self.assertTrue(operation.account.is_paid_subscriber)
        self.assertEqual(operation.account.tier_id, "44")

    def test_historical_gift_recovery_does_not_revive_ended_subscription(self):
        account = self.models.BoostyAccount(external_id="123", subscription_status="inactive", is_paid_subscriber=False)
        operation = self.models.BoostyOperation(account=account, external_id="expired-gift", amount=500,
            currency="RUB", status="Ignored", operation_type="Unknown", source_created_at=now(),
            description="Boosty event (get_gift)", ignored_reason="Unsupported Boosty event type: get_gift",
            raw_payload=self.event())
        self.session.add(operation)
        self.session.commit()
        self.assertEqual(self.service.requeue_ignored_gifts(), 1)
        self.session.commit()
        self.assertFalse(operation.account.is_paid_subscriber)
        self.assertEqual(operation.account.subscription_status, "inactive")

    def test_multi_guild_queue_and_deduplication(self):
        account = self.models.BoostyAccount(external_id="123")
        self.session.add(account)
        self.session.commit()
        self.values["boosty_discord_sync_enabled"] = True
        self.set_rules([
            {"guild_id": "1", "role_id": "11", "mode": "BalanceBased", "enabled": True},
            {"guild_id": "2", "role_id": "22", "mode": "Permanent", "enabled": True}])
        with patch.object(self.discord_roles, "_synchronize_roles") as dispatch:
            self.assertEqual(len(self.discord_roles.queue_account_role_sync(account.id)), 2)
            self.assertEqual(self.discord_roles.queue_account_role_sync(account.id), [])
            self.assertEqual(dispatch.call_count, 2)
        self.assertEqual({item.guild_id for item in self.models.BoostyDiscordAction.query.all()}, {"1", "2"})

    def test_game_balance_drift_only_queues_changed_tracked_players(self):
        account = self.models.BoostyAccount(external_id="123")
        self.session.add(account)
        self.session.flush()
        player = self.link(account, active=True)
        self.values["boosty_discord_sync_enabled"] = True
        self.set_rules([
            {"guild_id": "1", "role_id": "11", "mode": "BalanceBased", "enabled": True}])
        self.session.add(self.models.BoostyDiscordAction(account_id=account.id, guild_id="1",
            role_id="11", action="Assign", status="Processed"))
        self.session.commit()
        with patch.object(self.discord_roles, "_synchronize_roles") as dispatch:
            self.assertEqual(self.discord_roles.queue_changed_balance_roles(), 0)
            dispatch.assert_not_called()
            player.patron_until_date = now().date()
            self.session.commit()
            self.assertEqual(self.discord_roles.queue_changed_balance_roles(), 1)
            self.assertEqual(dispatch.call_count, 1)
            self.discord_roles.queue_changed_balance_roles()
            self.assertEqual(dispatch.call_count, 1)

    def test_discord_survives_expunge_during_await_and_keeps_active_subscription(self):
        account = self.models.BoostyAccount(external_id="123")
        self.session.add(account)
        self.session.flush()
        player = self.link(account, active=True)
        player_id = player.id
        account_id = account.id
        self.values["boosty_discord_sync_enabled"] = True
        self.set_rules([
            {"guild_id": "1", "role_id": "11", "mode": "BalanceBased", "enabled": True}])
        role = types.SimpleNamespace(id=11)
        assigned, removed = [], []
        testcase = self
        class Member:
            roles = []
            async def add_roles(self, role):
                assigned.append(role.id)
                self.roles.append(role)
            async def remove_roles(self, role):
                removed.append(role.id)
                self.roles.remove(role)
        member = Member()
        class Guild:
            async def fetch_member(self, user):
                testcase.session.expunge_all()
                await asyncio.sleep(0)
                return member
            async def fetch_roles(self):
                testcase.session.expunge_all()
                await asyncio.sleep(0)
                return [role]
        async def fetch_guild(guild_id):
            testcase.session.expunge_all()
            await asyncio.sleep(0)
            return Guild()
        self.discord.fetch_guild = fetch_guild
        def sync():
            action = self.models.BoostyDiscordAction(account_id=account_id, guild_id="1", action="Sync", status="Pending")
            self.session.add(action)
            self.session.commit()
            action_id = action.id
            asyncio.run(self.discord_roles._run_role_sync(action_id))
            self.assertEqual(self.models.BoostyDiscordAction.query.get(action_id).status, "Processed")
        sync()
        self.assertEqual(assigned, [11])
        self.assertEqual(removed, [])
        player = self.Player.query.get(player_id)
        player.patron_type_id = None
        player.patron_until_date = None
        self.session.commit()
        sync()
        self.assertEqual(removed, [11])


if __name__ == "__main__":
    unittest.main()
