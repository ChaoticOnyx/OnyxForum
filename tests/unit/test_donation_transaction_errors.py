"""Standalone regressions for emoji subscription charges and failed sessions.

Run: python tests/unit/test_donation_transaction_errors.py
Uses SQLite and mocked MySQL errors; never connects to the working database.
"""
import ast
import importlib.util
import io
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship, scoped_session, sessionmaker
from alembic.migration import MigrationContext
from flask import Flask

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations/versions/202610141700_e8a7c2b61f09_points_transaction_comments_utf8mb4.py"


def comment_column():
    tree = ast.parse((ROOT / "modules/hub/hub/models.py").read_text(encoding="utf-8"))
    model = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "PointsTransaction")
    assignment = next(node for node in model.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "comment" for target in node.targets))
    return eval(compile(ast.Expression(body=assignment.value), str(ROOT / "modules/hub/hub/models.py"), "eval"),
        {"Column": sa.Column, "Text": sa.Text, "MySQLText": mysql.TEXT})


class DonationTransactionErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.saved_modules = {}
        def module(name, **values):
            cls.saved_modules[name] = sys.modules.get(name)
            obj = types.ModuleType(name)
            obj.__dict__.update(values)
            sys.modules[name] = obj
            return obj
        cls.Base = declarative_base()
        cls.session = scoped_session(sessionmaker(expire_on_commit=False))
        class Player(cls.Base):
            __tablename__ = "players"
            id = sa.Column(sa.Integer, primary_key=True)
            discord_user_id = sa.Column(sa.String)
        class PointsTransactionType(cls.Base):
            __tablename__ = "points_transactions_types"
            id = sa.Column(sa.Integer, primary_key=True)
            type = sa.Column(sa.String, nullable=False)
        class PointsTransaction(cls.Base):
            __tablename__ = "points_transactions"
            id = sa.Column(sa.Integer, primary_key=True)
            player_id = sa.Column(sa.Integer, sa.ForeignKey("players.id"), nullable=False)
            type_id = sa.Column(sa.Integer, sa.ForeignKey("points_transactions_types.id"), nullable=False)
            change = sa.Column(sa.Float, nullable=False)
            comment = comment_column()
            player = relationship(Player, lazy="immediate")
            type = relationship(PointsTransactionType, lazy="immediate")
        cls.Player, cls.Points, cls.PointsType = Player, PointsTransaction, PointsTransactionType
        cls.db = types.SimpleNamespace(session=cls.session)
        module("flaskbb.extensions", db_hub=cls.db)
        module("hub.models", Player=Player, PointsTransaction=PointsTransaction,
            PointsTransactionType=PointsTransactionType, Issue=object, MoneyTransaction=object,
            MoneyCurrency=object, DonationType=object)
        module("hub.utils", get_player_by_ckey=lambda value:None)
        def load(name, path):
            spec = importlib.util.spec_from_file_location(name, path)
            obj = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(obj)
            return obj
        cls.money = load("_donations_money_regression", ROOT / "modules/hub/hub/features/donations/money.py")
        cls.migration = load("_donations_comment_migration", MIGRATION)

    @classmethod
    def tearDownClass(cls):
        cls.session.remove()
        for name, previous in cls.saved_modules.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous

    def setUp(self):
        self.engine = sa.create_engine("sqlite:///:memory:")
        self.session.remove()
        self.session.configure(bind=self.engine)
        self.Base.metadata.create_all(self.engine)
        self.reject_emoji = False
        def reject_legacy_comment(connection, cursor, statement, parameters, context, executemany):
            if self.reject_emoji and statement.startswith("INSERT INTO points_transactions "):
                if any(isinstance(value, str) and any(ord(char) > 0xFFFF for char in value) for value in parameters):
                    raise sa.exc.DataError(statement, parameters, ValueError("1366: Incorrect string value for comment"))
        sa.event.listen(self.engine, "before_cursor_execute", reject_legacy_comment)
        self.player = self.Player(discord_user_id="999")
        deposit_type = self.PointsType(type="donation")
        self.session.add_all([self.player, deposit_type])
        self.session.flush()
        self.session.add(self.Points(player=self.player, change=100, comment="Deposit", type=deposit_type))
        self.session.commit()

    def tearDown(self):
        self.session.remove()
        self.engine.dispose()

    def reason(self):
        return "\u041f\u043e\u0434\u043f\u0438\u0441\u043a\u0430 \u043f\u0430\u0442\u0440\u043e\u043d\u0430 \u0443\u0440\u043e\u0432\u043d\u044f \U0001f3d8\ufe0f \u0413\u043e\u0440\u043e\u0436\u0430\u043d\u0438\u043d"

    def test_successful_charge_keeps_complete_emoji_title(self):
        transaction = self.money.add_points_transaction(self.player, -5, self.reason())
        self.assertEqual(transaction.comment, self.reason())
        self.assertEqual(self.session.query(sa.func.sum(self.Points.change)).scalar(), 95)
        self.assertEqual(self.session.query(self.Points).filter_by(change=-5).one().comment, self.reason())

    def test_failed_charge_rolls_back_balance_and_recovers_session(self):
        self.reject_emoji = True
        with self.assertRaises(sa.exc.DataError):
            self.money.add_points_transaction(self.player, -5, self.reason())
        self.assertTrue(self.session().is_active)
        self.assertEqual(self.session.query(sa.func.sum(self.Points.change)).scalar(), 100)
        self.assertEqual(self.session.query(self.Points).count(), 1)
        self.assertEqual(self.session.query(self.PointsType).filter_by(type="other").count(), 0)

    def test_flush_only_write_leaves_rollback_to_transaction_owner(self):
        self.reject_emoji = True
        with self.assertRaises(sa.exc.DataError):
            self.money.add_points_transaction(self.player, -5, self.reason(), commit=False)
        self.assertFalse(self.session().is_active)
        self.session.rollback()
        self.assertEqual(self.session.query(sa.func.sum(self.Points.change)).scalar(), 100)

    def test_error_page_recovers_sessions_before_navigation_queries(self):
        app = Flask(__name__)
        app.config["PROPAGATE_EXCEPTIONS"] = False
        app.pluggy = types.SimpleNamespace(hook=types.SimpleNamespace(flaskbb_errorhandlers=Mock()))
        other_databases = [types.SimpleNamespace(session=Mock()) for _ in range(3)]
        def render(template):
            self.assertTrue(self.session().is_active)
            self.assertEqual(self.session.query(sa.func.sum(self.Points.change)).scalar(), 100)
            return "Original server error page"
        source = ast.parse((ROOT / "flaskbb/app.py").read_text(encoding="utf-8"))
        function = next(node for node in source.body if isinstance(node, ast.FunctionDef) and node.name == "configure_errorhandlers")
        namespace = dict(db_hub=self.db, db=other_databases[0], db_onyx=other_databases[1],
            db_openkeep=other_databases[2], render_template=render)
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(ROOT / "flaskbb/app.py"), "exec"), namespace)
        namespace["configure_errorhandlers"](app)
        @app.route("/choose_tier")
        def fail_charge():
            self.reject_emoji = True
            self.money.add_points_transaction(self.player, -5, self.reason(), commit=False)
            return "unreachable"
        with self.assertLogs(app.logger, level="ERROR"):
            response = app.test_client().get("/choose_tier")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.data, b"Original server error page")
        for database in other_databases:
            database.session.rollback.assert_called_once()

    def test_mysql_model_uses_utf8mb4_only_for_comment(self):
        table = sa.Table("points_transactions", sa.MetaData(), sa.Column("id", sa.Integer), comment_column())
        sql = str(sa.schema.CreateTable(table).compile(dialect=mysql.dialect()))
        self.assertIn("CHARACTER SET utf8mb4", sql)
        self.assertIn("COLLATE utf8mb4_unicode_ci", sql)
        self.assertNotIn("CONVERT TO", sql)

    def test_migration_changes_only_comment_and_preserves_text_size(self):
        buffer = io.StringIO()
        context = MigrationContext.configure(dialect_name="mysql", opts={"as_sql":True,"output_buffer":buffer})
        connection = types.SimpleNamespace(dialect=mysql.dialect())
        inspector = Mock()
        inspector.get_columns.return_value = [dict(name="comment", type=mysql.MEDIUMTEXT(charset="utf8"),
            nullable=True, default=None, comment="Existing annotation")]
        with patch.object(self.migration.sa, "inspect", return_value=inspector), \
                patch.object(self.migration.MigrationContext, "configure", return_value=context):
            self.migration.upgrade_comment_charset(connection)
        sql = buffer.getvalue()
        self.assertIn("ALTER TABLE points_transactions MODIFY comment MEDIUMTEXT", sql)
        self.assertIn("CHARACTER SET utf8mb4", sql)
        self.assertIn("COLLATE utf8mb4_unicode_ci", sql)
        self.assertIn("COMMENT 'Existing annotation'", sql)
        self.assertNotIn("NOT NULL", sql)
        self.assertEqual(sql.count("ALTER TABLE"), 1)

    def test_migration_skips_already_converted_columns_and_sqlite(self):
        inspector = Mock()
        inspector.get_columns.return_value = [dict(name="comment", type=mysql.TEXT(charset="utf8mb4"))]
        with patch.object(self.migration.sa, "inspect", return_value=inspector), \
                patch.object(self.migration.MigrationContext, "configure") as configure:
            self.migration.upgrade_comment_charset(types.SimpleNamespace(dialect=mysql.dialect()))
            self.migration.upgrade_comment_charset(self.engine.connect())
            configure.assert_not_called()
            inspector.get_columns.assert_called_once_with("points_transactions")


if __name__ == "__main__":
    unittest.main()
