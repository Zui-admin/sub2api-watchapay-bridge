"""Offline-friendly unit tests for sub2api-watchapay-bridge (stdlib unittest).

Run:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge import easypay  # noqa: E402
from bridge.config import AdminMailConfig, ConfigError, Mode, Settings, Tier, dumps_public, parse_tier_entitlements  # noqa: E402
from bridge.mailer import (  # noqa: E402
    AdminMailer,
    OrphanQuotaAlert,
    PaymentNotice,
    build_orphan_alert_email,
    build_payment_email,
    build_payment_email_html,
)
from bridge.orders import Bridge, BridgeError, format_cny, parse_money_to_cents, wp_user_id  # noqa: E402
from bridge.store import (  # noqa: E402
    STATUS_CONSUMED,
    STATUS_EXPIRED,
    STATUS_NOTIFIED,
    STATUS_NOTIFYING,
    STATUS_PENDING,
    Order,
    Store,
)
from bridge.sub2 import _redact_dsn_secret  # noqa: E402
from bridge.watchapay import WatchapayError, alipay_qr_payload, purchase_link, quota_remaining  # noqa: E402

PKEY = "test-pkey-0123456789"


def make_mode(name="sandbox", pid="wp_sandbox"):
    return Mode(
        name=name,
        pid=pid,
        pkey=PKEY,
        api_key="if-you-see-this-in-a-log-the-test-failed",
        api_base="https://pay.example.test",
        entitlement_id="ent_test",
        tiers_cents=(100, 500, 1000, 5000, 10000),
    )


def make_plan_b_mode(name="sandbox", pid="wp_sandbox"):
    return Mode(
        name=name,
        pid=pid,
        pkey=PKEY,
        api_key="if-you-see-this-in-a-log-the-test-failed",
        api_base="https://pay.example.test",
        tiers=(
            Tier(amount_cents=100, entitlement_id="ent_1", quota_units=1),
            Tier(amount_cents=500, entitlement_id="ent_5", quota_units=5),
            Tier(amount_cents=1000, entitlement_id="ent_10", quota_units=10),
            Tier(amount_cents=5000, entitlement_id="ent_50", quota_units=1),
        ),
    )


class ConfigTests(unittest.TestCase):
    def test_parse_tier_entitlements_default_and_explicit_units(self):
        tiers = parse_tier_entitlements("10:ent_10, 50:ent_50:1, 9.9:ent_990:1")
        self.assertEqual(len(tiers), 3)
        self.assertEqual((tiers[0].amount_cents, tiers[0].entitlement_id, tiers[0].quota_units), (990, "ent_990", 1))
        self.assertEqual((tiers[1].amount_cents, tiers[1].entitlement_id, tiers[1].quota_units), (1000, "ent_10", 10))
        self.assertEqual((tiers[2].amount_cents, tiers[2].entitlement_id, tiers[2].quota_units), (5000, "ent_50", 1))

    def test_parse_tier_entitlements_rejects_fractional_without_units(self):
        with self.assertRaises(ConfigError):
            parse_tier_entitlements("9.9:ent_990")

    def test_parse_tier_entitlements_rejects_duplicates(self):
        with self.assertRaises(ConfigError):
            parse_tier_entitlements("10:ent_a,10.00:ent_b")

    def test_plan_mode_detection(self):
        self.assertEqual(make_plan_b_mode().plan_mode, "per_tier")
        self.assertEqual(make_mode().plan_mode, "shared")

    def test_redact_dsn_secret(self):
        dsn = "postgresql://reader:MyS3cret!Pass@db:5432/sub2api"
        msg = _redact_dsn_secret("connection failed for MyS3cret!Pass on db", dsn)
        self.assertNotIn("MyS3cret!Pass", msg)
        self.assertIn("<REDACTED>", msg)


class SignTests(unittest.TestCase):
    def test_sign_matches_sub2api_algorithm(self):
        params = {"pid": "1001", "type": "alipay", "money": "1.00", "empty": "", "name": "充值"}
        expected = easypay.sign(params, PKEY)
        self.assertEqual(
            expected,
            __import__("hashlib").md5(f"money=1.00&name=充值&pid=1001&type=alipay{PKEY}".encode()).hexdigest(),
        )
        params["sign"] = expected
        params["sign_type"] = easypay.SIGN_TYPE_MD5
        self.assertTrue(easypay.verify(params, PKEY))
        # Upper-case hex sign is also accepted cleanly
        params["sign"] = expected.upper()
        self.assertTrue(easypay.verify(params, PKEY))
        params["money"] = "2.00"
        self.assertFalse(easypay.verify(params, PKEY))

    def test_empty_signature_rejected(self):
        self.assertFalse(easypay.verify({"pid": "x"}, PKEY))
        self.assertFalse(easypay.verify({"pid": "x", "sign": ""}, PKEY))


class MoneyTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_money_to_cents("10"), 1000)
        self.assertEqual(parse_money_to_cents("10.5"), 1050)
        self.assertEqual(parse_money_to_cents("10.00"), 1000)
        self.assertEqual(parse_money_to_cents("0.01"), 1)
        for bad in ("", "abc", "1.234", "1.2.3", "-1"):
            with self.assertRaises(BridgeError):
                parse_money_to_cents(bad)

    def test_format(self):
        self.assertEqual(format_cny(1000), "10.00")
        self.assertEqual(format_cny(1), "0.01")

    def test_wp_user_id(self):
        self.assertEqual(wp_user_id("sub2", 42), "sub2-42")
        self.assertEqual(wp_user_id("sub2", "42"), "sub2-42")


class WatchapayHelperTests(unittest.TestCase):
    def test_quota_remaining(self):
        self.assertEqual(quota_remaining({"entitlement": {"type": "quota", "remaining": 10}}), 10)
        self.assertEqual(quota_remaining({"entitlement": {"type": "quota", "remaining": "7"}}), 7)
        self.assertIsNone(quota_remaining({"entitlement": {"type": "permanent"}}))
        self.assertIsNone(quota_remaining({}))

    def test_purchase_link_allows_http_https_alipays_only(self):
        url, qr = purchase_link(
            {"purchase": {"url": "alipays://x", "qr_code_url": "https://mobilecodec.alipay.com/show.htm?code=abc123"}}
        )
        self.assertEqual(url, "alipays://x")
        self.assertEqual(alipay_qr_payload(qr), "https://qr.alipay.com/abc123")
        bad_url, _ = purchase_link({"purchase": {"url": "javascript:alert(1)"}})
        self.assertEqual(bad_url, "")

    def test_qr_payload_rejects_junk(self):
        self.assertEqual(alipay_qr_payload(""), "")
        self.assertEqual(alipay_qr_payload("https://mobilecodec.alipay.com/show.htm?x=1"), "")
        self.assertEqual(alipay_qr_payload("https://mobilecodec.alipay.com/show.htm?code=a%2Fb"), "")


class StoreTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        self.store = Store(self.path)

    def tearDown(self):
        self.store.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.path + suffix)
            except OSError:
                pass

    def test_status_roundtrip_and_notified_never_dropped(self):
        now = time.time()
        self.store.insert(
            Order(
                out_trade_no="sub2_x",
                mode="sandbox",
                user_id="sub2-1",
                amount_cents=1000,
                status=STATUS_PENDING,
                trade_no="WPsub2_x",
                pay_url="alipays://y",
                qr_code="https://qr.alipay.com/z",
                pay_type="alipay",
                subject="充值",
                notify_url="http://sub2api:8080/api/v1/payment/webhook/easypay",
                created_at=now - 100000,
                updated_at=now,
                attempts=0,
                note="",
                entitlement_id="ent_10",
                quota_units=10,
            )
        )
        self.store.set_status("sub2_x", STATUS_NOTIFIED)
        self.assertEqual(self.store.expire_old(now), 0)
        self.assertEqual(self.store.get("sub2_x").status, STATUS_NOTIFIED)
        self.assertEqual(self.store.active_targets("sandbox", now), [("sub2-1", "ent_10")])
        self.assertEqual(len(self.store.open_orders("sandbox", "sub2-1", now, entitlement_id="ent_10")), 1)
        self.assertEqual(self.store.status_counts(), {STATUS_NOTIFIED: 1})

    def test_kv_prefix_and_migration(self):
        self.store.kv_set("orphan:live:ent_10:sub2-1", "10")
        self.store.kv_set("admin_mail:sub2_1", "sent:123:sent")
        orphans = self.store.kv_prefix("orphan:")
        self.assertIn("orphan:live:ent_10:sub2-1", orphans)
        self.assertNotIn("admin_mail:sub2_1", orphans)

        fd, old_path = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        try:
            conn = sqlite3.connect(old_path)
            conn.executescript(
                """
                CREATE TABLE orders (
                    out_trade_no TEXT PRIMARY KEY,
                    mode TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    trade_no TEXT NOT NULL DEFAULT '',
                    pay_url TEXT NOT NULL DEFAULT '',
                    qr_code TEXT NOT NULL DEFAULT '',
                    pay_type TEXT NOT NULL DEFAULT '',
                    subject TEXT NOT NULL DEFAULT '',
                    notify_url TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    note TEXT NOT NULL DEFAULT ''
                );
                INSERT INTO orders VALUES ('sub2_old','live','sub2-9',500,'pending','WPsub2_old','','','alipay','充值','',100,100,0,'');
                """
            )
            conn.commit()
            conn.close()
            migrated = Store(old_path)
            row = migrated.get("sub2_old")
            self.assertIsNotNone(row)
            self.assertEqual(row.entitlement_id, "")
            self.assertEqual(row.quota_units, 0)
            migrated.close()
        finally:
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(old_path + suffix)
                except OSError:
                    pass


class FakeWatchapay:
    def __init__(self, remaining=0, purchase=True):
        self._remaining_by_ent: dict[str, int] = {}
        self.default_remaining = remaining
        self.purchase = purchase
        self.consumed: list[tuple[str, str, int, str]] = []
        self.access_calls: list[tuple[str, str]] = []
        self.consume_error: WatchapayError | None = None
        self.override_access: dict | None = None

    def set_remaining(self, ent_id: str, value: int) -> None:
        self._remaining_by_ent[ent_id] = value

    def get_remaining(self, ent_id: str) -> int:
        return self._remaining_by_ent.get(ent_id, self.default_remaining)

    def access(self, mode, user_id, entitlement_id=""):
        ent_id = entitlement_id or mode.entitlement_id
        self.access_calls.append((user_id, ent_id))
        if self.override_access is not None:
            return self.override_access
        rem = self.get_remaining(ent_id)
        payload = {
            "access": "granted" if rem > 0 else "purchase_required",
            "entitlement": {"type": "quota", "remaining": rem},
        }
        if self.purchase:
            payload["purchase"] = {
                "url": f"alipays://platformapi/startapp?appId=1&ent={ent_id}",
                "qr_code_url": f"https://mobilecodec.alipay.com/show.htm?code=qr_{ent_id}",
            }
        return payload

    def consume(self, mode, user_id, amount, key, entitlement_id=""):
        ent_id = entitlement_id or mode.entitlement_id
        if self.consume_error is not None:
            raise self.consume_error
        rem = self.get_remaining(ent_id)
        if rem < amount:
            raise WatchapayError("insufficient", status=409, code="insufficient_quota")
        self._remaining_by_ent[ent_id] = rem - amount
        self.consumed.append((user_id, ent_id, amount, key))
        return {"consumed": amount, "entitlement": {"type": "quota", "remaining": rem - amount}}


class FakeLookup:
    def __init__(self):
        self.rows = {}

    def add(self, out_trade_no, user_id=1, pay_amount="10.00", status="PENDING", updated=None, user_email="", user_name=""):
        self.rows[out_trade_no] = {
            "user_id": user_id,
            "user_email": user_email,
            "user_name": user_name,
            "amount": float(pay_amount),
            "pay_amount": float(pay_amount),
            "payment_type": "alipay",
            "status": status,
            "order_type": "balance",
            "updated_at": updated or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

    def order(self, out_trade_no):
        return self.rows.get(out_trade_no)


class FakeNotifier:
    def __init__(self, accept=True, on_notify=None):
        self.accept = accept
        self.on_notify = on_notify
        self.sent = []

    def notify(self, url, params, pkey):
        self.sent.append((url, dict(params)))
        if self.on_notify is not None:
            return self.on_notify(url, params, pkey)
        if self.accept:
            return True, "success"
        return False, "HTTP 502: confirm failed"


class FakeAdminMailer:
    def __init__(self, fail=False):
        self.fail = fail
        self.notices: list[PaymentNotice] = []
        self.orphans: list[OrphanQuotaAlert] = []
        self.test_calls = 0

    def notify_payment(self, notice: PaymentNotice) -> bool:
        if self.fail:
            raise RuntimeError("smtp exploded")
        self.notices.append(notice)
        return True

    def notify_orphan_quota(self, alert: OrphanQuotaAlert) -> bool:
        if self.fail:
            raise RuntimeError("smtp exploded")
        self.orphans.append(alert)
        return True

    def send_test(self) -> tuple[str, str]:
        self.test_calls += 1
        if self.fail:
            raise RuntimeError("smtp exploded")
        return "[Sub2API 通知测试] 管理员收款邮件通知已启用", "test body"


def make_settings(tmpdir, mode=None, modes=None, admin_mail=None, force_notify_url=False, expired_grace_minutes=0.0):
    return Settings(
        modes=modes if modes is not None else {"sandbox": mode or make_mode()},
        sub2_dsn="postgresql://ignored",
        sub2_notify_url="http://sub2api:8080/api/v1/payment/webhook/easypay",
        sqlite_path=os.path.join(tmpdir, "b.sqlite3"),
        work_interval=8,
        order_ttl_hours=24,
        http_timeout=5,
        admin_token="admin-token",
        user_id_prefix="sub2",
        admin_mail=admin_mail or AdminMailConfig(),
        sub2_force_notify_url=force_notify_url,
        sub2_expired_grace_minutes=expired_grace_minutes,
    )


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.settings = make_settings(self.tmp, mode=make_plan_b_mode())
        self.store = Store(self.settings.sqlite_path)
        self.lookup = FakeLookup()
        self.notifier = FakeNotifier()
        self.wp = FakeWatchapay()
        self.bridge = Bridge(self.settings, self.store, watchapay=self.wp, lookup=self.lookup, notifier=self.notifier)
        self.mode = self.settings.modes["sandbox"]

    def tearDown(self):
        self.store.close()

    def _form(self, out_trade_no, money, pid="wp_sandbox", notify_url="http://sub2api:8080/api/v1/payment/webhook/easypay"):
        form = {
            "pid": pid,
            "type": "alipay",
            "out_trade_no": out_trade_no,
            "notify_url": notify_url,
            "return_url": "https://demo.example.com/payment/result",
            "name": "余额充值",
            "money": money,
            "clientip": "1.2.3.4",
        }
        form["sign"] = easypay.sign(form, PKEY)
        form["sign_type"] = "MD5"
        return form

    def test_plan_b_routes_each_tier_to_its_own_entitlement(self):
        self.lookup.add("sub2_10", pay_amount="10.00")
        self.lookup.add("sub2_50", pay_amount="50.00")
        r10 = self.bridge.create_order(self.mode, self._form("sub2_10", "10.00"))
        r50 = self.bridge.create_order(self.mode, self._form("sub2_50", "50.00"))
        self.assertEqual(r10["qrcode"], "https://qr.alipay.com/qr_ent_10")
        self.assertEqual(r50["qrcode"], "https://qr.alipay.com/qr_ent_50")
        self.assertEqual(self.store.get("sub2_10").entitlement_id, "ent_10")
        self.assertEqual(self.store.get("sub2_10").quota_units, 10)
        self.assertEqual(self.store.get("sub2_50").entitlement_id, "ent_50")
        self.assertEqual(self.store.get("sub2_50").quota_units, 1)

        self.wp.set_remaining("ent_50", 1)
        stats = self.bridge.reconcile()
        self.assertEqual((stats.claimed, stats.consumed), (1, 1))
        self.assertEqual(self.store.get("sub2_50").status, STATUS_CONSUMED)
        self.assertEqual(self.store.get("sub2_10").status, STATUS_PENDING)
        self.assertEqual(self.wp.consumed, [("sub2-1", "ent_50", 1, "wp-sub2_50")])

    def test_force_notify_url_overrides_external_form_url(self):
        tmp = tempfile.mkdtemp()
        settings = make_settings(tmp, mode=make_plan_b_mode(), force_notify_url=True)
        store = Store(settings.sqlite_path)
        try:
            lookup = FakeLookup()
            notifier = FakeNotifier()
            wp = FakeWatchapay()
            bridge = Bridge(settings, store, watchapay=wp, lookup=lookup, notifier=notifier)
            lookup.add("sub2_force", pay_amount="10.00")
            bridge.create_order(
                settings.modes["sandbox"],
                self._form("sub2_force", "10.00", notify_url="https://public.example.com/webhook"),
            )
            wp.set_remaining("ent_10", 10)
            bridge.reconcile()
            self.assertEqual(notifier.sent[0][0], "http://sub2api:8080/api/v1/payment/webhook/easypay")
        finally:
            store.close()

    def test_confirm_notification_sees_paid_while_webhook_in_flight(self):
        self.lookup.add("sub2_confirm", pay_amount="10.00")
        self.bridge.create_order(self.mode, self._form("sub2_confirm", "10.00"))
        self.assertEqual(self.bridge.query_order(self.mode, "sub2_confirm")["trade_status"], "WAIT_BUYER_PAY")
        self.assertEqual(self.bridge.query_order(self.mode, "sub2_confirm")["status"], 0)

        observed_during_notify = {}

        def fake_sub2_webhook(url, params, pkey):
            q = self.bridge.query_order(self.mode, params["out_trade_no"])
            observed_during_notify.update(q)
            if q.get("trade_status") != "TRADE_SUCCESS" or q.get("status") != 1:
                return False, "HTTP 502: confirm failed"
            return True, "success"

        self.notifier.on_notify = fake_sub2_webhook
        self.wp.set_remaining("ent_10", 10)
        stats = self.bridge.reconcile()
        self.assertEqual(observed_during_notify.get("trade_status"), "TRADE_SUCCESS")
        self.assertEqual(observed_during_notify.get("status"), 1)
        self.assertEqual((stats.claimed, stats.consumed, stats.errors), (1, 1, 0))
        self.assertEqual(self.store.get("sub2_confirm").status, STATUS_CONSUMED)

    def test_failed_notify_reverts_notifying_to_pending_and_keeps_quota(self):
        self.lookup.add("sub2_fail", pay_amount="10.00")
        self.bridge.create_order(self.mode, self._form("sub2_fail", "10.00"))
        self.wp.set_remaining("ent_10", 10)
        self.notifier.accept = False

        stats = self.bridge.reconcile()
        self.assertEqual((stats.claimed, stats.consumed), (0, 0))
        self.assertEqual(self.store.get("sub2_fail").status, STATUS_PENDING)
        self.assertEqual(self.bridge.query_order(self.mode, "sub2_fail")["trade_status"], "WAIT_BUYER_PAY")
        self.assertEqual(self.wp.get_remaining("ent_10"), 10)

        self.notifier.accept = True
        stats = self.bridge.reconcile()
        self.assertEqual((stats.claimed, stats.consumed), (1, 1))
        self.assertEqual(self.store.get("sub2_fail").status, STATUS_CONSUMED)
        self.assertEqual(self.wp.get_remaining("ent_10"), 0)

    def test_consume_failure_retries_without_pending_and_blocks_double_credit(self):
        self.lookup.add("sub2_c1", pay_amount="10.00")
        self.bridge.create_order(self.mode, self._form("sub2_c1", "10.00"))
        self.wp.set_remaining("ent_10", 10)
        self.wp.consume_error = WatchapayError("HTTP 503", status=503)

        stats = self.bridge.reconcile()
        self.assertEqual((stats.claimed, stats.consumed, stats.errors), (1, 0, 1))
        self.assertEqual(self.store.get("sub2_c1").status, STATUS_NOTIFIED)
        self.assertEqual(self.wp.get_remaining("ent_10"), 10)

        self.lookup.add("sub2_c2", pay_amount="10.00")
        self.bridge.create_order(self.mode, self._form("sub2_c2", "10.00"))
        stats = self.bridge.reconcile()
        self.assertEqual(stats.claimed, 0)
        self.assertEqual(self.store.get("sub2_c2").status, STATUS_PENDING)
        self.assertEqual(len(self.notifier.sent), 1)

        self.store.set_status("sub2_c2", STATUS_EXPIRED)
        self.wp.consume_error = None
        stats = self.bridge.reconcile()
        self.assertEqual((stats.claimed, stats.consumed, stats.errors), (0, 1, 0))
        self.assertEqual(self.store.get("sub2_c1").status, STATUS_CONSUMED)
        self.assertEqual(self.wp.get_remaining("ent_10"), 0)
        self.assertEqual(self.wp.consumed, [("sub2-1", "ent_10", 10, "wp-sub2_c1")])

    def test_idempotency_conflict_does_not_falsely_mark_consumed(self):
        self.lookup.add("sub2_idem", pay_amount="10.00")
        self.bridge.create_order(self.mode, self._form("sub2_idem", "10.00"))
        self.wp.set_remaining("ent_10", 10)
        self.wp.consume_error = WatchapayError("HTTP 409 idempotency_conflict", status=409, code="idempotency_conflict")

        stats = self.bridge.reconcile()
        self.assertEqual(stats.errors, 1)
        self.assertEqual(self.store.get("sub2_idem").status, STATUS_NOTIFIED)

    def test_crash_recovery_from_notifying_status(self):
        self.lookup.add("sub2_crash", pay_amount="10.00", status="PENDING")
        self.bridge.create_order(self.mode, self._form("sub2_crash", "10.00"))
        self.lookup.rows["sub2_crash"]["status"] = "COMPLETED"
        self.store.set_status("sub2_crash", STATUS_NOTIFYING)
        self.wp.set_remaining("ent_10", 10)

        stats = self.bridge.reconcile()
        self.assertEqual(len(self.notifier.sent), 0)
        self.assertEqual(stats.consumed, 1)
        self.assertEqual(self.store.get("sub2_crash").status, STATUS_CONSUMED)
        self.assertEqual(self.wp.get_remaining("ent_10"), 0)

    def test_create_fails_closed_when_watcha_unavailable(self):
        self.lookup.add("sub2_unavail", pay_amount="10.00")
        self.wp.override_access = {
            "access": "unavailable",
            "reason": {"code": "configuration_action_required", "message": "商品配置尚未完成"},
        }
        with self.assertRaises(BridgeError) as ctx:
            self.bridge.create_order(self.mode, self._form("sub2_unavail", "10.00"))
        self.assertEqual(ctx.exception.code, "configuration_action_required")

    def test_create_rejects_unsupported_amount_and_tampering(self):
        self.lookup.add("sub2_b", pay_amount="3.00")
        with self.assertRaises(BridgeError):
            self.bridge.create_order(self.mode, self._form("sub2_b", "3.00"))

        self.lookup.add("sub2_c", pay_amount="10.00")
        with self.assertRaises(BridgeError):
            self.bridge.create_order(self.mode, self._form("sub2_c", "50.00"))

    def test_expired_sub2_order_swallowed_by_legacy_sub2_records_orphan_without_consuming(self):
        """Legacy Sub2API (< 0.2.28) returns 'success' without crediting expired orders.
        Post-callback DB check must detect status is still EXPIRED and keep quota intact."""
        self.lookup.add("sub2_i", pay_amount="10.00")
        self.bridge.create_order(self.mode, self._form("sub2_i", "10.00"))
        self.lookup.rows["sub2_i"]["status"] = "EXPIRED"
        self.lookup.rows["sub2_i"]["updated_at"] = "2020-01-01T00:00:00Z"
        self.wp.set_remaining("ent_10", 10)
        stats = self.bridge.reconcile()
        self.assertEqual((stats.claimed, stats.consumed), (0, 0))
        self.assertEqual(self.store.get("sub2_i").status, "unmatched")
        self.assertEqual(self.wp.get_remaining("ent_10"), 10)
        self.assertEqual(len(self.notifier.sent), 1)
        status = self.bridge.status()
        self.assertEqual(len(status["orphans"]), 1)
        self.assertEqual(status["orphans"][0]["leftover_units"], 10)
        self.assertEqual(status["summary"].get("unmatched"), 1)

    def test_expired_sub2_order_recovered_on_sub2_0228_and_verified_in_db(self):
        """Sub2API v0.2.28+ (PR #9258) recovers EXPIRED orders to PAID/COMPLETED on verified webhook."""
        self.lookup.add("sub2_rec", pay_amount="10.00")
        self.bridge.create_order(self.mode, self._form("sub2_rec", "10.00"))
        self.lookup.rows["sub2_rec"]["status"] = "EXPIRED"
        self.lookup.rows["sub2_rec"]["updated_at"] = "2020-01-01T00:00:00Z"

        def sub2_0228_webhook(url, params, pkey):
            self.lookup.rows[params["out_trade_no"]]["status"] = "COMPLETED"
            return True, "success"

        self.notifier.on_notify = sub2_0228_webhook
        self.wp.set_remaining("ent_10", 10)
        stats = self.bridge.reconcile()
        self.assertEqual((stats.claimed, stats.consumed, stats.errors), (1, 1, 0))
        self.assertEqual(self.store.get("sub2_rec").status, STATUS_CONSUMED)
        self.assertEqual(self.wp.get_remaining("ent_10"), 0)

    def test_expired_grace_minutes_positive_enforces_strict_precheck(self):
        tmp = tempfile.mkdtemp()
        settings = make_settings(tmp, mode=make_plan_b_mode(), expired_grace_minutes=5.0)
        store = Store(settings.sqlite_path)
        try:
            lookup = FakeLookup()
            notifier = FakeNotifier()
            wp = FakeWatchapay()
            bridge = Bridge(settings, store, watchapay=wp, lookup=lookup, notifier=notifier)
            mode = settings.modes["sandbox"]
            lookup.add("sub2_strict", pay_amount="10.00")
            bridge.create_order(mode, self._form("sub2_strict", "10.00"))
            lookup.rows["sub2_strict"]["status"] = "EXPIRED"
            lookup.rows["sub2_strict"]["updated_at"] = "2020-01-01T00:00:00Z"
            wp.set_remaining("ent_10", 10)
            bridge.reconcile()
            self.assertEqual(store.get("sub2_strict").status, "unmatched")
            self.assertEqual(notifier.sent, [])
            self.assertEqual(wp.get_remaining("ent_10"), 10)
        finally:
            store.close()

    def test_expired_verify_db_transient_error_reserves_units_against_sibling_order(self):
        """Regression: if post-notify DB verify hits a transient DB error, units
        must stay reserved for the rest of the cycle so no sibling pending order
        can claim them."""
        self.lookup.add("sub2_exp1", pay_amount="10.00")
        self.lookup.add("sub2_exp2", pay_amount="10.00")
        self.bridge.create_order(self.mode, self._form("sub2_exp1", "10.00"))
        self.bridge.create_order(self.mode, self._form("sub2_exp2", "10.00"))
        self.lookup.rows["sub2_exp1"]["status"] = "EXPIRED"
        self.lookup.rows["sub2_exp1"]["updated_at"] = "2020-01-01T00:00:00Z"

        orig_order = self.lookup.order
        calls = {"exp1": 0}

        def flaky_order(oid):
            if oid == "sub2_exp1":
                calls["exp1"] += 1
                if calls["exp1"] == 2:
                    raise RuntimeError("transient PG timeout")
            return orig_order(oid)

        self.lookup.order = flaky_order
        self.wp.set_remaining("ent_10", 10)
        stats = self.bridge.reconcile()
        # First expired order stays notifying; second pending order MUST NOT be notified!
        self.assertEqual(self.store.get("sub2_exp1").status, STATUS_NOTIFYING)
        self.assertEqual(self.store.get("sub2_exp2").status, STATUS_PENDING)
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertEqual((stats.claimed, stats.consumed), (0, 0))

    def test_cancelled_order_still_notified(self):
        self.lookup.add("sub2_j", pay_amount="10.00")
        self.bridge.create_order(self.mode, self._form("sub2_j", "10.00"))
        self.lookup.rows["sub2_j"]["status"] = "CANCELLED"
        self.wp.set_remaining("ent_10", 10)
        self.bridge.reconcile()
        self.assertEqual(self.store.get("sub2_j").status, STATUS_CONSUMED)


class AdminMailTests(unittest.TestCase):
    def _mail_cfg(self, modes=("live",), html_enabled=True, alert_orphan=True):
        return AdminMailConfig(
            recipients=("admin@example.com",),
            smtp_host="smtp.qq.com",
            smtp_port=465,
            smtp_username="sender@example.com",
            smtp_password="SUPER-SECRET-SMTP-PASSWORD",
            smtp_from="sender@example.com",
            smtp_from_name="Sub2API",
            smtp_tls_mode="ssl",
            modes=modes,
            site_name="Sub2API",
            timeout=5.0,
            html_enabled=html_enabled,
            alert_orphan=alert_orphan,
            max_attempts=2,
        )

    def test_dumps_public_never_leaks_smtp_secrets_or_emails(self):
        tmp = tempfile.mkdtemp()
        settings = make_settings(tmp, admin_mail=self._mail_cfg())
        dumped = dumps_public(settings)
        self.assertNotIn("SUPER-SECRET-SMTP-PASSWORD", dumped)
        self.assertNotIn("admin@example.com", dumped)
        self.assertNotIn("sender@example.com", dumped)
        self.assertIn('"enabled": true', dumped)
        self.assertIn('"html_enabled": true', dumped)
        self.assertIn('"alert_orphan": true', dumped)
        self.assertIn('"recipient_count": 1', dumped)

    def test_html_card_escapes_untrusted_fields(self):
        cfg = self._mail_cfg()
        notice = PaymentNotice(
            out_trade_no="sub2_xss_1",
            trade_no="WPsub2_xss_1",
            mode="live",
            user_id="sub2-7",
            amount_cents=1000,
            user_email="buyer@example.com",
            user_name='<script>alert("xss")</script>',
            subject="<b>充值</b>",
            consumed=True,
            paid_at=1765070000.0,
        )
        subj, plain = build_payment_email(cfg, notice)
        html_doc = build_payment_email_html(cfg, notice)
        self.assertIn("¥10.00", subj)
        self.assertIn("buyer@example.com", plain)
        self.assertNotIn("<script>", html_doc)
        self.assertIn("&lt;script&gt;", html_doc)
        self.assertIn("¥10.00", html_doc)

    def test_orphan_alert_email_builder(self):
        cfg = self._mail_cfg()
        subj, txt, html_doc = build_orphan_alert_email(
            cfg,
            OrphanQuotaAlert(mode="live", user_id="sub2-42", entitlement_id="ent_50", leftover_units=50, detected_at=1765070000.0),
        )
        self.assertIn("异常告警", subj)
        self.assertIn("sub2-42", txt)
        self.assertIn("ent_50", html_doc)

    def test_async_mailer_retries_sends_html_and_sanitizes_secret(self):
        cfg = self._mail_cfg()
        sent = []
        results = []
        attempts = {"n": 0}

        def flaky_transport(c, subject, body, html_body=""):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("auth failed for SUPER-SECRET-SMTP-PASSWORD")
            sent.append((subject, body, html_body))

        mailer = AdminMailer(
            cfg,
            transport=flaky_transport,
            on_result=lambda oid, ok, detail: results.append((oid, ok, detail)),
            retry_delay=0.01,
            max_attempts=2,
        )
        notice = PaymentNotice(
            out_trade_no="sub2_live_1",
            trade_no="WPsub2_live_1",
            mode="live",
            user_id="sub2-129",
            amount_cents=5000,
            user_email="customer@example.com",
            user_name="Alice",
            subject="余额充值",
            consumed=True,
            paid_at=1765070000.0,
        )
        self.assertTrue(mailer.notify_payment(notice))
        mailer.close(timeout=3.0)
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(len(sent), 1)
        self.assertIn("¥50.00", sent[0][0])
        self.assertIn("Alice", sent[0][1])
        self.assertIn("<!DOCTYPE html>", sent[0][2])
        self.assertEqual(results, [("sub2_live_1", True, "sent")])

        fail_results = []
        bad_mailer = AdminMailer(
            cfg,
            transport=lambda c, s, b, h="": (_ for _ in ()).throw(RuntimeError("bad SUPER-SECRET-SMTP-PASSWORD")),
            on_result=lambda oid, ok, detail: fail_results.append((oid, ok, detail)),
            retry_delay=0.01,
            max_attempts=1,
        )
        bad_mailer.notify_payment(notice)
        bad_mailer.close(timeout=3.0)
        self.assertEqual(len(fail_results), 1)
        self.assertFalse(fail_results[0][1])
        self.assertNotIn("SUPER-SECRET-SMTP-PASSWORD", fail_results[0][2])
        self.assertIn("<REDACTED>", fail_results[0][2])

    def test_bridge_triggers_admin_mail_and_orphan_alert_once_and_isolates_errors(self):
        tmp = tempfile.mkdtemp()
        live_mode = make_plan_b_mode(name="live", pid="wp_live")
        sandbox_mode = make_plan_b_mode(name="sandbox", pid="wp_sandbox")
        settings = make_settings(
            tmp,
            modes={"live": live_mode, "sandbox": sandbox_mode},
            admin_mail=self._mail_cfg(modes=("live",), alert_orphan=True),
        )
        store = Store(settings.sqlite_path)
        try:
            lookup = FakeLookup()
            notifier = FakeNotifier()
            wp = FakeWatchapay()
            mailer = FakeAdminMailer()
            bridge = Bridge(
                settings,
                store,
                watchapay=wp,
                lookup=lookup,
                notifier=notifier,
                admin_mailer=mailer,
            )

            def make_form(oid, money, pid):
                f = {
                    "pid": pid,
                    "type": "alipay",
                    "out_trade_no": oid,
                    "notify_url": "http://sub2api:8080/api/v1/payment/webhook/easypay",
                    "return_url": "https://demo.example.com/payment/result",
                    "name": "余额充值",
                    "money": money,
                }
                return easypay.sign_form(f, PKEY)

            # 1. Sandbox order must NOT trigger admin email when modes=('live',)
            lookup.add("sub2_sbx", user_id=2, pay_amount="10.00", user_email="sbx@example.com")
            bridge.create_order(sandbox_mode, make_form("sub2_sbx", "10.00", "wp_sandbox"))
            wp.set_remaining("ent_10", 10)
            stats = bridge.reconcile()
            self.assertEqual((stats.claimed, stats.consumed), (1, 1))
            self.assertEqual(mailer.notices, [])

            # 2. Live order with temporary consume failure triggers ONCE
            lookup.add("sub2_lv1", user_id=129, pay_amount="50.00", user_email="buyer@example.com", user_name="客户A")
            bridge.create_order(live_mode, make_form("sub2_lv1", "50.00", "wp_live"))
            wp.set_remaining("ent_50", 1)
            wp.consume_error = WatchapayError("HTTP 503", status=503)
            stats = bridge.reconcile()
            self.assertEqual((stats.claimed, stats.consumed, stats.errors), (1, 0, 1))
            self.assertEqual(len(mailer.notices), 1)
            self.assertFalse(mailer.notices[0].consumed)

            wp.consume_error = None
            stats = bridge.reconcile()
            self.assertEqual((stats.claimed, stats.consumed, stats.errors), (0, 1, 0))
            self.assertEqual(len(mailer.notices), 1)

            # 3. Broken mailer exception must NEVER block order crediting or consume
            mailer.fail = True
            lookup.add("sub2_lv2", user_id=134, pay_amount="10.00", user_email="buyer2@example.com")
            bridge.create_order(live_mode, make_form("sub2_lv2", "10.00", "wp_live"))
            wp.set_remaining("ent_10", 10)
            stats = bridge.reconcile()
            self.assertEqual((stats.claimed, stats.consumed, stats.errors), (1, 1, 0))
            self.assertEqual(store.get("sub2_lv2").status, STATUS_CONSUMED)

            # 4. Expired order with paid quota triggers deduplicated orphan alert email
            mailer.fail = False
            lookup.add("sub2_orphan", user_id=200, pay_amount="10.00", user_email="late@example.com")
            bridge.create_order(live_mode, make_form("sub2_orphan", "10.00", "wp_live"))
            lookup.rows["sub2_orphan"]["status"] = "EXPIRED"
            lookup.rows["sub2_orphan"]["updated_at"] = "2020-01-01T00:00:00Z"
            wp.set_remaining("ent_10", 10)
            bridge.reconcile()
            self.assertEqual(len(mailer.orphans), 1)
            self.assertEqual(mailer.orphans[0].user_id, "sub2-200")
            self.assertEqual(mailer.orphans[0].leftover_units, 10)

            # Second reconcile with same leftover should NOT send duplicate alert
            lookup.add("sub2_orphan_2", user_id=200, pay_amount="10.00", user_email="late@example.com")
            bridge.create_order(live_mode, make_form("sub2_orphan_2", "10.00", "wp_live"))
            lookup.rows["sub2_orphan_2"]["status"] = "EXPIRED"
            lookup.rows["sub2_orphan_2"]["updated_at"] = "2020-01-01T00:00:00Z"
            bridge.reconcile()
            self.assertEqual(len(mailer.orphans), 1)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
