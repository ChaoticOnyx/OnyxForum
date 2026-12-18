"""Run with python -m unittest tests.unit.hub.test_ratwood_schema."""

import datetime
import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import sqlalchemy as sa
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import scoped_session, sessionmaker


ROOT = Path(__file__).resolve().parents[3]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RatwoodSchemaTests(unittest.TestCase):
    def setUp(self):
        self.engine = sa.create_engine("sqlite://")
        self.session = scoped_session(sessionmaker(bind=self.engine))
        base = declarative_base()
        base.query = self.session.query_property()
        extensions = SimpleNamespace(db=SimpleNamespace(Model=base))
        with patch.dict(sys.modules, {"flaskbb.extensions": extensions}):
            self.module = load_module("ratwood_models", "modules/hub/hub/gameserver_models.py")
        self.server = SimpleNamespace(id="ratwood", database_schema="ratwood")
        self.models = self.module.get_game_models(self.server)
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.session.remove)

    def test_selects_saved_schema_even_after_models_have_been_cached(self):
        self.server.database_schema = "tg"
        tg = self.module.get_game_models(self.server)
        self.assertNotIn("AdminRank", tg)
        self.assertIsNot(tg["ErroBan"].__table__, self.models["ErroBan"].__table__)
        self.server.database_schema = "erro"
        self.assertEqual(self.module.get_game_models(self.server)["ErroBan"].__tablename__, "erro_ban")
        self.server.database_schema = "ratwood"
        self.assertIs(self.module.get_game_models(self.server), self.models)

    def test_server_and_job_bans_retain_expiration_and_unban(self):
        ban = self.models["ErroBan"]
        expired = datetime.datetime(2020, 1, 2)
        server_ban = ban(role="Server", expiration_time=expired).get_ban_record()
        self.assertEqual(server_ban.bantype, "tempban")
        self.assertIsNone(server_ban.role)
        self.assertTrue(server_ban.expired)
        job_ban = ban(role="Blacksmith", unbanned_datetime=expired).get_ban_record()
        self.assertEqual(job_ban.bantype, "job_permaban")
        self.assertEqual(job_ban.role, "Blacksmith")
        self.assertTrue(job_ban.unbanned)

    def test_connections_match_dotted_ip_and_display_unsigned_ipv4(self):
        connection = self.models["Connection"]
        connection.__table__.create(self.engine)
        self.session.add(connection(
            server_ip=0, server_port=60000, round_id=1, ckey="player", ip=4294967294,
        ))
        self.session.commit()
        record = connection.query.filter(connection.filter_ip("255.255.255.254")).one().get_record()
        self.assertEqual(record.ip, "255.255.255.254")
        self.assertIsNone(record.datetime)
        self.assertEqual(connection.query.filter(connection.filter_ip("4294967294")).count(), 1)
        self.assertEqual(connection.query.filter(connection.filter_ip("invalid")).count(), 0)

    def test_admin_rank_flags_subtract_excluded_permissions(self):
        admin, rank = self.models["ErroAdmin"], self.models["AdminRank"]
        admin.__table__.create(self.engine)
        rank.__table__.create(self.engine)
        self.session.add_all([
            rank(rank="Admin", flags=6, exclude_flags=2, can_edit_flags=0),
            rank(rank="Retired", flags=2, exclude_flags=2, can_edit_flags=0),
            admin(ckey="admin", rank="Admin"),
            admin(ckey="retired", rank="Retired"),
        ])
        self.session.commit()
        self.assertEqual(self.module.get_admins_by_rank(self.server), {"Admin": ["admin"], "Retired": []})

    def test_migration_selects_ratwood_and_preserves_other_servers(self):
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        migration = load_module(
            "ratwood_migration", "migrations/versions/202612191300_eb408dc716a9_add_ratwood_database_schema.py",
        )
        with self.engine.begin() as connection:
            connection.execute(sa.text("CREATE TABLE servers (id VARCHAR(64) PRIMARY KEY, tg_base BOOLEAN NOT NULL)"))
            connection.execute(sa.text("INSERT INTO servers VALUES ('ratwood', 0), ('tg', 1), ('erro', 0)"))
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                migration.upgrade()
                schemas = connection.execute(sa.text("SELECT id, database_schema FROM servers")).fetchall()
                self.assertEqual(dict(tuple(row) for row in schemas), {"ratwood": "ratwood", "tg": "tg", "erro": "erro"})
                migration.downgrade()
            legacy = connection.execute(sa.text("SELECT id, tg_base FROM servers")).fetchall()
            self.assertEqual(dict(tuple(row) for row in legacy), {"ratwood": 1, "tg": 1, "erro": 0})
