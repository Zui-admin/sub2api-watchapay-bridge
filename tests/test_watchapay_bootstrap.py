"""Offline unit tests for scripts/watchapay_bootstrap.py."""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.watchapay_bootstrap import bootstrap, read_env_map, upsert_env_values  # noqa: E402


class FakeConsoleClient:
    def __init__(self, *, apps=None, skus=None, states=None, activation="ready"):
        self.api_base = "https://pay.watcha.cn"
        self.apps = list(apps or [])
        self.skus = dict(skus or {})  # (app_id, env) -> list[dict]
        self.states = dict(states or {})  # (sku_id, env) -> dict
        self.activation = activation
        self.created_apps = []
        self.created_skus = []
        self.created_keys = []
        self.url_updates = []
        self.activated_calls = 0

    def integration_overview(self):
        return {"applications_total": len(self.apps), "applications": list(self.apps)}

    def create_application(self, name, *, description="", application_url=""):
        app = {"id": f"app_{len(self.apps) + 1}", "name": name, "application_url": application_url}
        self.apps.append(app)
        self.created_apps.append(app)
        return app

    def get_application(self, app_id):
        for a in self.apps:
            if a["id"] == app_id:
                return a
        raise RuntimeError("app not found")

    def set_application_url(self, app_id, application_url):
        self.url_updates.append((app_id, application_url))
        for a in self.apps:
            if a["id"] == app_id:
                a["application_url"] = application_url
        return {"application_url": application_url}

    def get_activation(self, app_id):
        return {"state": self.activation}

    def activate_live(self, app_id):
        self.activated_calls += 1
        self.activation = "activated"
        return {"state": "activated"}

    def list_skus(self, app_id, environment):
        return list(self.skus.get((app_id, environment), []))

    def create_sku(self, app_id, name, environment):
        arr = self.skus.setdefault((app_id, environment), [])
        idx = len(arr) + 1
        sku = {
            "id": f"sku_{environment}_{idx}",
            "application_id": app_id,
            "name": name,
            "environment": environment,
            "entitlement": {"id": f"ent_{environment}_{idx}"},
        }
        arr.append(sku)
        self.created_skus.append(sku)
        return sku

    def sku_state(self, app_id, sku_id, environment):
        return self.states.get((sku_id, environment), {"status": "not_configured", "charging_options": []})

    def configuration_link(self, app_id, sku_id, environment, **kwargs):
        return {
            "state": {"status": "configuring", "charging_options": []},
            "action": {"type": "configure", "url": f"https://pay.watcha.cn/config/{sku_id}"},
        }

    def create_api_key(self, app_id, name, environment):
        token = f"wp_{environment}_SUPER_SECRET_RUNTIME_KEY"
        self.created_keys.append((app_id, name, environment))
        return {"api_key": {"id": "key_1", "environment": environment, "token": token}}


class WatchapayBootstrapTests(unittest.TestCase):
    def test_creates_app_skus_and_silently_writes_env_without_echoing_secret(self):
        client = FakeConsoleClient()
        with tempfile.TemporaryDirectory() as tmp:
            env_path = pathlib.Path(tmp) / ".env"
            env_path.write_text("# comment\nWP_SANDBOX_API_KEY=CHANGE_ME\n", encoding="utf-8")

            report = bootstrap(
                client,
                environment="sandbox",
                tiers=[1, 5, 10],
                app_name="Sub2API 充值",
                app_url="https://api.example.com",
                env_file=env_path,
            )

            self.assertTrue(report["created_app"])
            self.assertTrue(report["api_key_written"])
            self.assertFalse(report["all_active"])
            self.assertEqual(len(report["tiers"]), 3)
            self.assertEqual(
                report["tier_entitlements"],
                "1:ent_sandbox_1:1,5:ent_sandbox_2:5,10:ent_sandbox_3:10",
            )
            # Runtime API key must NEVER appear in the returned report JSON
            self.assertNotIn("SUPER_SECRET_RUNTIME_KEY", json.dumps(report))

            # But .env must receive the secret silently and preserve comments
            env_text = env_path.read_text(encoding="utf-8")
            self.assertIn("# comment", env_text)
            env_map = read_env_map(env_path)
            self.assertEqual(env_map["WP_SANDBOX_API_KEY"], "wp_sandbox_SUPER_SECRET_RUNTIME_KEY")
            self.assertEqual(
                env_map["WP_SANDBOX_TIER_ENTITLEMENTS"],
                "1:ent_sandbox_1:1,5:ent_sandbox_2:5,10:ent_sandbox_3:10",
            )

    def test_live_environment_requires_explicit_activate_live_confirmation(self):
        client = FakeConsoleClient(
            apps=[{"id": "app_1", "name": "Sub2API 余额充值", "application_url": ""}],
            activation="ready",
        )
        report = bootstrap(client, environment="live", tiers=[10, 50], activate_live=False)
        self.assertTrue(report["needs_live_activation"])
        self.assertEqual(client.activated_calls, 0)
        self.assertEqual(client.created_skus, [])

        # With explicit activate_live=True, proceeds to activate & create live SKUs
        report2 = bootstrap(
            client,
            environment="live",
            tiers=[10, 50],
            app_url="https://api.example.com",
            activate_live=True,
        )
        self.assertFalse(report2["needs_live_activation"])
        self.assertEqual(client.activated_calls, 1)
        self.assertEqual(len(report2["tiers"]), 2)
        self.assertEqual(client.url_updates, [("app_1", "https://api.example.com")])

    def test_reuses_active_skus_and_sync_only_never_creates_resources(self):
        client = FakeConsoleClient(
            apps=[{"id": "app_1", "name": "Sub2API 余额充值"}],
            skus={
                ("app_1", "sandbox"): [
                    {"id": "sku_1", "name": "余额充值 ¥1", "entitlement": {"id": "ent_a"}},
                    {"id": "sku_5", "name": "余额充值 ¥5", "entitlement": {"id": "ent_b"}},
                ]
            },
            states={
                ("sku_1", "sandbox"): {"status": "active", "charging_options": [{"price": "1.00"}]},
                ("sku_5", "sandbox"): {"status": "active", "charging_options": [{"price": "5.00"}]},
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            env_path = pathlib.Path(tmp) / ".env"
            upsert_env_values(env_path, {"WP_SANDBOX_API_KEY": "existing-real-key"})
            report = bootstrap(
                client,
                environment="sandbox",
                tiers=[1, 5],
                env_file=env_path,
                sync_only=True,
            )
            self.assertTrue(report["all_active"])
            self.assertFalse(report["api_key_written"])
            self.assertEqual(client.created_skus, [])
            self.assertEqual(client.created_keys, [])
            env_map = read_env_map(env_path)
            self.assertEqual(env_map["WP_SANDBOX_API_KEY"], "existing-real-key")
            self.assertEqual(env_map["WP_SANDBOX_TIER_ENTITLEMENTS"], "1:ent_a:1,5:ent_b:5")


if __name__ == "__main__":
    unittest.main()
