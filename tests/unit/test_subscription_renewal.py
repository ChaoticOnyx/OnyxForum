"""Standalone SQLite checks for cancelling only automatic renewal.

Run: python tests/unit/test_subscription_renewal.py
No working database or Discord connection is used.
"""
import ast
import copy
import datetime
import importlib.util
import math
import sys
import types
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import Mock, patch

import sqlalchemy as sa
from sqlalchemy.orm import deferred, relationship
from dateutil import relativedelta
from flask import Flask, abort, flash, redirect, request, render_template, url_for
from flask.views import MethodView
from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader

ROOT = Path(__file__).resolve().parents[2]
DONATIONS = ROOT / "modules/hub/hub/features/donations"
fixture_spec = importlib.util.spec_from_file_location("_subscription_db_fixture", Path(__file__).with_name("test_donation_transaction_errors.py"))
fixture_module = importlib.util.module_from_spec(fixture_spec)
fixture_spec.loader.exec_module(fixture_module)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    obj = importlib.util.module_from_spec(spec)
    sys.modules[name] = obj
    spec.loader.exec_module(obj)
    return obj


class SubscriptionRenewalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture_module.DonationTransactionErrorTests.setUpClass.__func__(cls)
        cls.Base.query = cls.session.query_property()
        class PatronType(cls.Base):
            __tablename__ = "patron_types"
            id = sa.Column(sa.Integer, primary_key=True)
            type = sa.Column(sa.String)
            discord_role = sa.Column(sa.String)
            cost_dollars = sa.Column(sa.Float, default=0)
        cls.PatronType = PatronType
        cls.Player.patron_type_id = sa.Column("patron_type", sa.Integer, sa.ForeignKey("patron_types.id"))
        cls.Player.patron_type_charged_id = sa.Column("patron_type_charged", sa.Integer, sa.ForeignKey("patron_types.id"))
        cls.Player.patron_until_date = sa.Column(sa.Date)
        tree = ast.parse((ROOT / "modules/hub/hub/models.py").read_text(encoding="utf-8"))
        player_class = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Player")
        flag = next(node.value for node in player_class.body if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "patron_auto_renew" for target in node.targets))
        cls.Player.patron_auto_renew = eval(compile(ast.Expression(body=flag), "models.py", "eval"),
            dict(Column=sa.Column, Boolean=sa.Boolean, deferred=deferred, text=sa.text))
        cls.Player.patron_type = relationship(PatronType, foreign_keys=[cls.Player.patron_type_id], lazy="immediate")
        cls.Player.patron_type_charged = relationship(PatronType, foreign_keys=[cls.Player.patron_type_charged_id], lazy="immediate")
        cls.db.get_engine = lambda *args, **kwargs:cls.session().get_bind()
        cls.notification = Mock()
        cls.report = Mock()
        cls.role_update = Mock()
        cls.discord_sync = Mock()
        cls.points_notification = Mock()
        def module(name, **values):
            cls.saved_modules[name] = sys.modules.get(name)
            obj = types.ModuleType(name)
            obj.__dict__.update(values)
            sys.modules[name] = obj
            return obj
        module("_subscription_regression", __path__=[str(DONATIONS)])
        cls.saved_modules["_subscription_regression.boosty"] = sys.modules.get("_subscription_regression.boosty")
        load("_subscription_regression.boosty", DONATIONS / "boosty/__init__.py")
        module("_subscription_regression.boosty.discord_roles", notify_player_role_change=cls.discord_sync)
        module("_subscription_regression.hub", __path__=[])
        module("_subscription_regression.hub.notifications", report_patron_tier_update=cls.report,
            notify_user_about_patron_tier_update=cls.notification)
        module("_subscription_regression.discord_tasks", update_patron_role=cls.role_update)
        cls.tier_enabled = True
        def tier(tier_id):
            return dict(id=tier_id, type="cargo", title="\U0001f3d8\ufe0f Cargo", price_opyxes=5,
                description="Perks", image="", enabled=cls.tier_enabled) if tier_id else None
        module("_subscription_regression.tiers", get_patron_tier=tier)
        cls.actions = module("_subscription_regression.actions", Player=cls.Player, PointsTransaction=cls.Points,
            User=object, Optional=Optional, money=cls.money, dispatch_points_transaction_notifications=cls.points_notification,
            math=math, func=sa.func, db_hub=cls.db)
        utils_tree = ast.parse((DONATIONS / "utils.py").read_text(encoding="utf-8"))
        get_balance = next(node for node in utils_tree.body if isinstance(node, ast.FunctionDef) and node.name == "get_player_points_sum")
        exec(compile(ast.Module(body=[get_balance], type_ignores=[]), str(DONATIONS / "utils.py"), "exec"), cls.actions.__dict__)
        actions_tree = ast.parse((DONATIONS / "actions.py").read_text(encoding="utf-8"))
        charge_functions = [node for node in actions_tree.body if isinstance(node, ast.FunctionDef)
            and node.name in ("add_points_transaction_and_notify", "try_charge_points_transaction_and_notify")]
        exec(compile(ast.Module(body=charge_functions, type_ignores=[]), str(DONATIONS / "actions.py"), "exec"), cls.actions.__dict__)
        cls.scheduler = types.SimpleNamespace()
        def task(*args, **kwargs):
            cls.task_options = kwargs
            return lambda func:func
        cls.scheduler.task = task
        sys.modules["flaskbb.extensions"].scheduler = cls.scheduler
        cls.renewal = load("_subscription_regression.renewal", DONATIONS / "renewal.py")
        cls.patron = load("_subscription_regression.patron", DONATIONS / "patron.py")
        cls.migration = load("_subscription_renewal_migration", ROOT / "migrations/versions/202610141800_c72ad18e05f4_subscription_auto_renew.py")
        class UserDonationsView(MethodView):
            def get_args(self):return {}
        cls.view_namespace = dict(UserDonationsView=UserDonationsView, login_required=lambda func:func,
            current_user=types.SimpleNamespace(discord="999"), db_hub=cls.db, change_auto_renew=cls.renewal.change_auto_renew,
            auto_renew_enabled=cls.renewal.auto_renew_enabled, flash=flash, redirect=redirect, url_for=url_for, abort=abort,
            datetime=datetime, copy=copy, relativedelta=relativedelta, request=request,
            render_template=render_template, get_patron_tier=tier, get_patron_tiers=lambda:[tier(17)],
            Player=cls.Player, PatronType=cls.PatronType, catalogue_ready=lambda:False,
            subscription_renewal_ready=cls.renewal.subscription_renewal_ready, actions=cls.actions,
            get_player_points_sum=cls.actions.get_player_points_sum, _=lambda value:value,
            notify_player_role_change=cls.discord_sync, update_patron_role=cls.role_update,
            has_active_forum_subscription=cls.renewal.has_active_forum_subscription,
            notify_user_about_patron_tier_update=cls.notification, report_patron_tier_update=cls.report,
            get_player_by_discord=lambda value:cls.Player.query.filter_by(discord_user_id=value).first())
        views_tree = ast.parse((DONATIONS / "views.py").read_text(encoding="utf-8"))
        selected = [node for node in views_tree.body
            if (isinstance(node, ast.ClassDef) and node.name in
                ("PatronView", "PatronChooseTierView", "PatronRevokeTierView", "PatronResumeTierView"))
            or (isinstance(node, ast.FunctionDef) and node.name == "_evaluate_charge_amount")]
        exec(compile(ast.Module(body=selected, type_ignores=[]), str(DONATIONS / "views.py"), "exec"), cls.view_namespace)

    @classmethod
    def tearDownClass(cls):
        fixture_module.DonationTransactionErrorTests.tearDownClass.__func__(cls)
        for name in list(sys.modules):
            if name.startswith("_subscription_regression") or name == "_subscription_renewal_migration":
                sys.modules.pop(name, None)

    def setUp(self):
        fixture_module.DonationTransactionErrorTests.setUp(self)
        self.app = Flask(__name__)
        self.app.config["SECRET_KEY"] = "subscription-test"
        self.context = self.app.app_context()
        self.context.push()
        self.scheduler.app = self.app
        for mock in (self.notification, self.report, self.role_update, self.discord_sync, self.points_notification):
            mock.reset_mock()
        type(self).tier_enabled = True
        patron_type = self.PatronType(id=17, type="cargo", discord_role="77", cost_dollars=0)
        self.session.add(patron_type)
        self.player.patron_type = patron_type
        self.player.patron_type_charged = patron_type
        self.player.patron_until_date = datetime.datetime.utcnow().date() + datetime.timedelta(days=3)
        self.session.commit()
        self.player_id = self.player.id
        self.end_date = self.player.patron_until_date
        self.app.jinja_loader = ChoiceLoader([DictLoader({"features/donations/index.html":
            "<html><body>{% block donations_content %}{% endblock %}</body></html>"}),
            FileSystemLoader(str(ROOT / "modules/hub/hub/templates"))])
        self.app.jinja_env.add_extension("jinja2.ext.i18n")
        self.app.jinja_env.install_null_translations()
        self.app.jinja_env.globals.update(theme=lambda path:path, csrf_token=lambda:"test")
        self.app.jinja_env.filters.update(format_date=lambda value:value.strftime("%d.%m.%Y"), markup=lambda value:value)
        for path, endpoint, name in [("/revoke_tier", "donations.revoke_tier", "PatronRevokeTierView"),
                ("/resume_tier", "donations.resume_tier", "PatronResumeTierView"),
                ("/patron", "donations.patron", "PatronView")]:
            self.app.add_url_rule(path, endpoint, self.view_namespace[name].as_view(name),
                methods=["GET"] if name == "PatronView" else ["POST"])
        self.app.add_url_rule("/choose_tier", "donations.choose_tier",
            self.view_namespace["PatronChooseTierView"].as_view("PatronChooseTierView"), methods=["GET", "POST"])

    def tearDown(self):
        self.context.pop()
        fixture_module.DonationTransactionErrorTests.tearDown(self)

    def balance(self):
        return self.session.query(sa.func.sum(self.Points.change)).scalar()

    def test_cancel_keeps_paid_tier_perks_date_and_role_until_expiry(self):
        response = self.app.test_client().post("/revoke_tier")
        self.assertEqual(response.status_code, 302)
        player = self.Player.query.get(self.player_id)
        self.assertFalse(player.patron_auto_renew)
        self.assertEqual((player.patron_type_id, player.patron_type_charged_id), (17, 17))
        self.assertEqual(player.patron_until_date, self.end_date)
        self.assertEqual(self.balance(), 100)
        self.assertTrue(self.renewal.has_active_forum_subscription(player.patron_type_id, player.patron_until_date))
        self.role_update.assert_not_called()
        self.discord_sync.assert_not_called()
        self.notification.assert_called_once()
        self.assertFalse(self.notification.call_args[0][0].patron_auto_renew)

    def test_cancelled_subscription_expires_without_charging_positive_balance(self):
        self.app.test_client().post("/revoke_tier")
        self.assertIsNone(self.patron.update_expired_subscription(self.player_id, self.end_date-datetime.timedelta(days=1)))
        self.assertEqual(self.Player.query.get(self.player_id).patron_type_id, 17)
        result = self.patron.update_expired_subscription(self.player_id, self.end_date)
        player, transaction = result
        self.assertIsNone(transaction)
        self.assertIsNone(player.patron_type_id)
        self.assertIsNone(player.patron_type_charged_id)
        self.assertIsNone(player.patron_until_date)
        self.assertEqual(self.balance(), 100)
        self.assertIsNone(self.patron.update_expired_subscription(self.player_id, self.end_date))

    def test_expiry_job_clears_bonus_tier_and_queues_role_removal(self):
        self.renewal.change_auto_renew(self.player_id, False)
        player = self.Player.query.get(self.player_id)
        player.patron_until_date = datetime.datetime.utcnow().date()
        self.session.commit()
        self.patron.daily_patron_tiers_update()
        self.assertIsNone(self.Player.query.get(self.player_id).patron_type_id)
        self.assertEqual(self.balance(), 100)
        self.role_update.assert_called_once()
        self.assertIsNone(self.role_update.call_args[0][0].patron_type_id)
        self.discord_sync.assert_called_once_with(self.player_id)
        self.assertEqual(self.task_options["minutes"], 2)

    def test_resume_has_no_extra_charge_and_preserves_paid_end_date(self):
        client = self.app.test_client()
        client.post("/revoke_tier")
        response = client.post("/resume_tier")
        self.assertEqual(response.status_code, 302)
        player = self.Player.query.get(self.player_id)
        self.assertTrue(player.patron_auto_renew)
        self.assertEqual(player.patron_until_date, self.end_date)
        self.assertEqual(player.patron_type_id, 17)
        self.assertEqual(self.balance(), 100)
        self.role_update.assert_not_called()

    def test_enabled_renewal_charges_once_and_updates_period_atomically(self):
        result = self.patron.update_expired_subscription(self.player_id, self.end_date)
        player, transaction = result
        self.assertEqual(transaction.change, -5)
        self.assertEqual(player.patron_type_id, 17)
        self.assertGreater(player.patron_until_date, self.end_date)
        self.assertEqual(self.balance(), 95)
        self.assertIsNone(self.patron.update_expired_subscription(self.player_id, self.end_date))
        self.assertEqual(self.balance(), 95)

    def test_failed_renewal_preserves_balance_and_original_paid_state(self):
        self.reject_emoji = True
        with self.assertRaises(sa.exc.DataError):
            self.patron.update_expired_subscription(self.player_id, self.end_date)
        player = self.Player.query.get(self.player_id)
        self.assertEqual(player.patron_type_id, 17)
        self.assertEqual(player.patron_until_date, self.end_date)
        self.assertEqual(self.balance(), 100)
        self.assertTrue(self.session().is_active)
        self.discord_sync.assert_not_called()

    def test_insufficient_balance_ends_subscription_without_negative_charge(self):
        self.session.query(self.Points).update({"change":0})
        self.session.commit()
        player, transaction = self.patron.update_expired_subscription(self.player_id, self.end_date)
        self.assertIsNone(transaction)
        self.assertIsNone(player.patron_type_id)
        self.assertEqual(self.balance(), 0)

    def test_cancelled_page_shows_access_deadline_and_resume_control(self):
        self.app.test_client().post("/revoke_tier")
        response = self.app.test_client().get("/patron")
        self.assertEqual(response.status_code, 200)
        content = response.data.decode("utf-8")
        self.assertIn("/resume_tier", content)
        self.assertIn(self.end_date.strftime("%d.%m.%Y"), content)
        self.assertIn("\u0410\u0432\u0442\u043e\u043f\u0440\u043e\u0434\u043b\u0435\u043d\u0438\u0435 \u043e\u0442\u043a\u043b\u044e\u0447\u0435\u043d\u043e", content)
        self.assertNotIn("/revoke_tier", content)

    def test_tier_list_recognizes_active_tier_despite_availability_fields(self):
        current = self.view_namespace["get_patron_tier"](17)
        row = dict(current, available=True, charge_amount=0)
        with self.app.test_request_context("/"):
            content = render_template("features/donations/choose_patron_tier.html", tiers=[row],
                current_tier=current, auto_renew=False, until_date=self.end_date)
        self.assertIn("/resume_tier", content)
        self.assertNotIn("tier_type=cargo", content)

    def test_cancellation_requires_migration_instead_of_revoking_paid_tier(self):
        with patch.object(self.renewal, "subscription_renewal_ready", return_value=False):
            self.assertTrue(self.renewal.auto_renew_enabled(types.SimpleNamespace()))
            response = self.app.test_client().post("/revoke_tier")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.Player.query.get(self.player_id).patron_type_id, 17)
        self.assertEqual(self.balance(), 100)
        self.notification.assert_not_called()

    def test_changing_paid_level_does_not_silently_reenable_cancelled_renewal(self):
        self.app.test_client().post("/revoke_tier")
        response = self.app.test_client().post("/choose_tier?tier_type=cargo")
        self.assertEqual(response.status_code, 302)
        player = self.Player.query.get(self.player_id)
        self.assertFalse(player.patron_auto_renew)
        self.assertEqual(player.patron_type_id, 17)
        self.assertEqual(player.patron_until_date, self.end_date)
        self.assertEqual(self.balance(), 100)

    def test_purchasing_new_period_enables_renewal_after_previous_period_ended(self):
        self.renewal.change_auto_renew(self.player_id, False)
        player = self.Player.query.get(self.player_id)
        player.patron_until_date = datetime.datetime.utcnow().date()
        self.session.commit()
        response = self.app.test_client().post("/choose_tier?tier_type=cargo")
        self.assertEqual(response.status_code, 302)
        player = self.Player.query.get(self.player_id)
        self.assertTrue(player.patron_auto_renew)
        self.assertEqual(player.patron_type_id, 17)
        self.assertGreater(player.patron_until_date, datetime.datetime.utcnow().date())
        self.assertEqual(self.balance(), 95)

    def test_flag_migration_preserves_subscriptions_and_defaults_existing_rows(self):
        engine = sa.create_engine("sqlite:///:memory:")
        metadata = sa.MetaData()
        players = sa.Table("players", metadata, sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("patron_type", sa.Integer), sa.Column("patron_until_date", sa.Date))
        metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(players.insert().values(id=1, patron_type=17, patron_until_date=self.end_date))
            self.migration.upgrade_connection(connection)
            self.migration.upgrade_connection(connection)
            row = connection.execute(sa.text("SELECT patron_type, patron_until_date, patron_auto_renew FROM players WHERE id=1")).fetchone()
            self.assertEqual(row[0], 17)
            self.assertEqual(str(row[1]), str(self.end_date))
            self.assertEqual(row[2], 1)
        engine.dispose()


if __name__ == "__main__":
    unittest.main(defaultTest="SubscriptionRenewalTests")
