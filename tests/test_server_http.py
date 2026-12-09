"""HTTP-level tests: real ThreadingHTTPServer, real form/query parsing,
Header admin auth, /admin/reconcile, /admin/test-mail, log redaction,
and synchronous Sub2API ConfirmNotification reentry over localhost HTTP."""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge import easypay  # noqa: E402
from bridge.config import AdminMailConfig  # noqa: E402
from bridge.orders import Bridge  # noqa: E402
from bridge.server import BridgeApp, build_server, sanitize_log_text  # noqa: E402
from bridge.store import STATUS_CONSUMED, Store  # noqa: E402

from test_bridge import (  # noqa: E402
    PKEY,
    FakeAdminMailer,
    FakeLookup,
    FakeNotifier,
    FakeWatchapay,
    make_plan_b_mode,
    make_settings,
)


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        mail_cfg = AdminMailConfig(
            recipients=("admin@example.com",),
            smtp_host="smtp.example.com",
            smtp_port=465,
            smtp_username="bot@example.com",
            smtp_password="secret",
            smtp_from="bot@example.com",
            smtp_tls_mode="ssl",
            modes=("sandbox", "live"),
        )
        cls.settings = make_settings(cls.tmp, mode=make_plan_b_mode(), admin_mail=mail_cfg)
        cls.store = Store(cls.settings.sqlite_path)
        cls.lookup = FakeLookup()
        cls.notifier = FakeNotifier()
        cls.wp = FakeWatchapay()
        cls.mailer = FakeAdminMailer()
        cls.bridge = Bridge(
            cls.settings,
            cls.store,
            watchapay=cls.wp,
            lookup=cls.lookup,
            notifier=cls.notifier,
            admin_mailer=cls.mailer,
        )
        app = BridgeApp(cls.settings, cls.store, cls.bridge)
        cls.server = build_server(app, host="127.0.0.1", port=0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.store.close()

    def url(self, path: str, query: dict | None = None) -> str:
        base = f"http://127.0.0.1:{self.port}{path}"
        return base + ("?" + urllib.parse.urlencode(query) if query else "")

    def form(self, path: str, params: dict, query: dict | None = None, headers: dict | None = None) -> dict:
        data = urllib.parse.urlencode(params).encode()
        request = urllib.request.Request(self.url(path, query), data=data, method="POST", headers=headers or {})
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode())

    def get(self, path: str, query: dict | None = None, headers: dict | None = None) -> dict:
        request = urllib.request.Request(self.url(path, query), method="GET", headers=headers or {})
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode())

    def signed(self, out_trade_no: str, money: str) -> dict:
        params = {
            "pid": "wp_sandbox",
            "type": "alipay",
            "out_trade_no": out_trade_no,
            "notify_url": "http://sub2api:8080/api/v1/payment/webhook/easypay",
            "return_url": "https://demo.example.com/payment/result",
            "name": "余额充值",
            "money": money,
            "clientip": "1.2.3.4",
        }
        return easypay.sign_form(params, PKEY)

    def test_health_and_tiers(self):
        health = self.get("/health")
        self.assertEqual(health["status"], "ok")
        self.assertIn("version", health)
        tiers = self.get("/tiers")
        self.assertEqual(tiers["modes"]["sandbox"]["plan_mode"], "per_tier")
        self.assertEqual(tiers["modes"]["sandbox"]["tiers_cny"], [1.0, 5.0, 10.0, 50.0])

    def test_create_payment_returns_tier_specific_qr(self):
        self.lookup.add("sub2_http_a", pay_amount="10.00")
        resp = self.form("/mapi.php", self.signed("sub2_http_a", "10.00"))
        self.assertEqual(resp["code"], 1, resp)
        self.assertEqual(resp["qrcode"], "https://qr.alipay.com/qr_ent_10")

    def test_create_payment_rejects_bad_signature(self):
        self.lookup.add("sub2_http_b", pay_amount="10.00")
        params = self.signed("sub2_http_b", "10.00")
        params["money"] = "50.00"
        resp = self.form("/mapi.php", params)
        self.assertEqual(resp["code"], 0)
        self.assertIn("签名", resp["msg"])

    def test_create_payment_rejects_unknown_pid(self):
        params = self.signed("sub2_http_c", "10.00")
        params["pid"] = "nope"
        resp = self.form("/mapi.php", params)
        self.assertEqual(resp["code"], 0)

    def test_order_query(self):
        self.lookup.add("sub2_http_d", pay_amount="10.00")
        self.form("/mapi.php", self.signed("sub2_http_d", "10.00"))
        resp = self.get("/api.php", {"act": "order", "pid": "wp_sandbox", "key": PKEY, "out_trade_no": "sub2_http_d"})
        self.assertEqual(resp["code"], 1)
        self.assertEqual(resp["status"], 0)
        self.assertEqual(resp["trade_status"], "WAIT_BUYER_PAY")
        self.assertEqual(resp["money"], "10.00")

    def test_real_http_confirm_notification_reentry(self):
        self.lookup.add("sub2_http_reentry", pay_amount="5.00")
        self.form("/mapi.php", self.signed("sub2_http_reentry", "5.00"))

        def sub2_confirm_over_http(url, params, pkey):
            qparams = {
                "act": "order",
                "pid": params["pid"],
                "key": pkey,
                "out_trade_no": params["out_trade_no"],
            }
            resp = self.form("/api.php", qparams, query=qparams)
            if resp.get("code") == 1 and resp.get("trade_status") == "TRADE_SUCCESS" and resp.get("status") == 1:
                if resp.get("money") == params["money"] and resp.get("trade_no") == params["trade_no"]:
                    return True, "success"
            return False, f"HTTP 502: confirm failed ({resp})"

        prev = self.notifier.on_notify
        self.notifier.on_notify = sub2_confirm_over_http
        try:
            self.wp.set_remaining("ent_5", 5)
            stats = self.bridge.reconcile()
            self.assertEqual((stats.claimed, stats.consumed, stats.errors), (1, 1, 0))
            self.assertEqual(self.store.get("sub2_http_reentry").status, STATUS_CONSUMED)
        finally:
            self.notifier.on_notify = prev

    def test_order_query_wrong_key(self):
        resp = self.get("/api.php", {"act": "order", "pid": "wp_sandbox", "key": "bad", "out_trade_no": "sub2_http_d"})
        self.assertEqual(resp["code"], 0)

    def test_refund_is_explicitly_unsupported(self):
        resp = self.get("/api.php", {"act": "refund", "pid": "wp_sandbox", "key": PKEY, "out_trade_no": "x"})
        self.assertEqual(resp["code"], 0)
        self.assertIn("不支持", resp["msg"])

    def test_admin_auth_headers_and_endpoints(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/admin/state")
        self.assertEqual(ctx.exception.code, 403)

        # Bearer header auth
        payload = self.get("/admin/state", headers={"Authorization": "Bearer admin-token"})
        self.assertIn("orders", payload)
        self.assertIn("summary", payload)
        self.assertIn("orphans", payload)
        self.assertEqual(payload["config"]["modes"]["sandbox"]["pid"], "wp_sandbox")

        # X-Admin-Token header auth
        payload2 = self.get("/admin/state", headers={"X-Admin-Token": "admin-token"})
        self.assertEqual(payload2["config"]["modes"]["sandbox"]["pid"], "wp_sandbox")

        # POST /admin/reconcile
        rec = self.form("/admin/reconcile", {}, headers={"Authorization": "Bearer admin-token"})
        self.assertTrue(rec["ok"])

        # GET /admin/reconcile rejected with 405
        with self.assertRaises(urllib.error.HTTPError) as ctx405:
            self.get("/admin/reconcile", headers={"Authorization": "Bearer admin-token"})
        self.assertEqual(ctx405.exception.code, 405)

        # POST /admin/test-mail
        prev_calls = self.mailer.test_calls
        mail_resp = self.form("/admin/test-mail", {}, headers={"Authorization": "Bearer admin-token"})
        self.assertTrue(mail_resp["ok"])
        self.assertEqual(self.mailer.test_calls, prev_calls + 1)

    def test_query_string_secrets_never_logged_even_at_debug(self):
        redacted = sanitize_log_text('"GET /api.php?act=order&pid=wp&key=TOPSECRET123&token=ADM456 HTTP/1.1" 200 -')
        self.assertNotIn("TOPSECRET123", redacted)
        self.assertNotIn("ADM456", redacted)
        self.assertIn("key=<REDACTED>", redacted)
        self.assertIn("token=<REDACTED>", redacted)

        # Capture real server debug logs during /api.php?key=... call
        records: list[str] = []

        class ListHandler(logging.Handler):
            def emit(self, record):
                records.append(self.format(record))

        srv_logger = logging.getLogger("bridge.server")
        old_level = srv_logger.level
        handler = ListHandler()
        srv_logger.addHandler(handler)
        srv_logger.setLevel(logging.DEBUG)
        try:
            self.get("/api.php", {"act": "order", "pid": "wp_sandbox", "key": PKEY, "out_trade_no": "missing"})
        finally:
            srv_logger.removeHandler(handler)
            srv_logger.setLevel(old_level)

        joined = "\n".join(records)
        self.assertNotIn(PKEY, joined)
        self.assertIn("/api.php", joined)


if __name__ == "__main__":
    unittest.main()
