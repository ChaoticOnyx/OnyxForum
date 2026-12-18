"""Regression checks for importing Boosty during donation module startup.

Run: python tests/unit/test_boosty_bootstrap.py
No Flask startup, working database, scheduler or Discord connection is used.
"""
import importlib
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock

BOOSTY = Path(__file__).resolve().parents[2] / "modules/hub/hub/features/donations/boosty"


class BoostyBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.name = "_boosty_bootstrap_regression"
        self.saved = {name: module for name, module in sys.modules.items()
            if name == self.name or name.startswith(self.name + ".")}
        for name in self.saved:
            sys.modules.pop(name, None)

    def tearDown(self):
        for name in list(sys.modules):
            if name == self.name or name.startswith(self.name + "."):
                sys.modules.pop(name, None)
        sys.modules.update(self.saved)

    def package(self):
        spec = importlib.util.spec_from_file_location(self.name, BOOSTY / "__init__.py",
            submodule_search_locations=[str(BOOSTY)])
        package = importlib.util.module_from_spec(spec)
        sys.modules[self.name] = package
        spec.loader.exec_module(package)
        return package

    def test_policy_import_during_startup_does_not_load_services(self):
        package = self.package()
        policy = importlib.import_module(self.name + ".role_policy")
        self.assertTrue(callable(package.register_boosty_jobs))
        self.assertTrue(callable(policy.has_active_forum_subscription))
        for module in ("jobs", "sync", "service", "discord_roles"):
            self.assertNotIn(self.name + "." + module, sys.modules)

    def test_explicit_registration_delegates_to_job_registrar(self):
        package = self.package()
        jobs = types.ModuleType(self.name + ".jobs")
        jobs.register_boosty_jobs = Mock(return_value="registered")
        sys.modules[jobs.__name__] = jobs
        app = object()
        self.assertEqual(package.register_boosty_jobs(app), "registered")
        jobs.register_boosty_jobs.assert_called_once_with(app)


if __name__ == "__main__":
    unittest.main()
