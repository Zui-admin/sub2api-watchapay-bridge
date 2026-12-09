"""Core bridge logic: order creation, EasyPay queries, and reconciliation.

Supports Plan B (one single-tier quota SKU per fixed recharge amount, where
each amount maps to its own ``entitlement_id`` so the buyer can never pick a
mismatched tier on Alipay) as well as legacy shared multi-tier quota SKUs.

Reconciliation contract with Sub2API v0.2.25+:

1. ``access`` returns ``entitlement.remaining`` (paid but not yet consumed
   quota units for that ``(user_id, entitlement_id)``).
2. Existing ``notified`` orders (already credited in Sub2API) retry ``consume``
   first; any still-unconsumed ``notified`` units stay strictly reserved so
   they can never credit another order twice.
3. Before POSTing the EasyPay webhook to Sub2API, the bridge transitions the
   chosen ``pending`` order to ``notifying`` so that Sub2API's synchronous
   ``ConfirmNotification`` check (``api.php?act=order``) sees ``TRADE_SUCCESS``
   and ``status: 1``. If the webhook is rejected, the order reverts to
   ``pending`` (no quota consumed).
4. Once Sub2API replies ``success``, the order becomes ``notified`` and the
   bridge immediately calls ``POST /v1/entitlements/consume`` with stable
   idempotency key ``wp-<out_trade_no>``. Only HTTP 200 transitions the order
   to ``consumed``.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import easypay
from .config import Mode, Settings, Tier, dumps_public
from .mailer import OrphanQuotaAlert, PaymentNotice
from .store import (
    PAID_QUERY_STATUSES,
    STATUS_CONSUMED,
    STATUS_EXPIRED,
    STATUS_NOTIFIED,
    STATUS_NOTIFYING,
    STATUS_PENDING,
    STATUS_UNMATCHED,
    Order,
    Store,
)
from .sub2 import Sub2Lookup, Sub2Notifier
from .watchapay import Watchapay, WatchapayError, alipay_qr_payload, purchase_link, quota_remaining

log = logging.getLogger("bridge.orders")

LINK_REUSE_SECONDS = 600
MAX_NOTIFY_ATTEMPTS = 30


class BridgeError(Exception):
    """Error surfaced to Sub2API inside an EasyPay response (``code: 0``)."""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


def parse_money_to_cents(raw: str) -> int:
    text = (raw or "").strip()
    if not text:
        raise BridgeError("缺少支付金额")
    if text.count(".") > 1 or not text.replace(".", "", 1).isdigit():
        raise BridgeError("支付金额格式不正确")
    whole, _, frac = text.partition(".")
    if len(frac) > 2:
        raise BridgeError("支付金额最多两位小数")
    return int(whole or "0") * 100 + int((frac or "").ljust(2, "0"))


def format_cny(cents: int) -> str:
    return f"{cents / 100:.2f}"


def format_tier_label(cents: int) -> str:
    if cents % 100 == 0:
        return str(cents // 100)
    return f"{cents / 100:.2f}".rstrip("0").rstrip(".")


def wp_user_id(prefix: str, sub2_user_id: Any) -> str:
    return f"{prefix}-{int(sub2_user_id)}"


def _parse_timestamp(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            return None
    return None


@dataclass
class ReconcileStats:
    users: int = 0
    claimed: int = 0
    consumed: int = 0
    errors: int = 0


class Bridge:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        watchapay: Watchapay | None = None,
        lookup: Sub2Lookup | None = None,
        notifier: Sub2Notifier | None = None,
        admin_mailer: Any | None = None,
        clock=time.time,
    ) -> None:
        self.settings = settings
        self.store = store
        self.clock = clock
        self.watchapay = watchapay or Watchapay(timeout=settings.http_timeout)
        self.lookup = lookup or Sub2Lookup(settings.sub2_dsn)
        self.notifier = notifier or Sub2Notifier(timeout=settings.http_timeout)
        self.admin_mailer = admin_mailer
        self._reconcile_lock = threading.Lock()

    # --- create -----------------------------------------------------------

    def _resolve_notify_url(self, form: dict[str, str]) -> str:
        if self.settings.sub2_force_notify_url:
            return self.settings.sub2_notify_url
        candidate = (form.get("notify_url") or "").strip()
        if candidate.lower().startswith(("http://", "https://")):
            return candidate
        return self.settings.sub2_notify_url

    def create_order(self, mode: Mode, form: dict[str, str]) -> dict[str, Any]:
        out_trade_no = (form.get("out_trade_no") or "").strip()
        if not out_trade_no:
            raise BridgeError("缺少 out_trade_no")
        cents = parse_money_to_cents(form.get("money", ""))
        tier = mode.tier_for_cents(cents)
        if tier is None:
            allowed = " / ".join(format_tier_label(t.amount_cents) for t in mode.tiers)
            raise BridgeError(f"当前仅支持 {allowed} 元固定档位，请修改充值金额后重试")

        existing = self.store.get(out_trade_no)
        if existing is not None:
            if existing.mode != mode.name:
                raise BridgeError("订单环境不匹配，请重新下单")
            if existing.amount_cents != cents:
                raise BridgeError("订单金额与已创建订单不一致")
            if existing.entitlement_id and existing.entitlement_id != tier.entitlement_id:
                raise BridgeError("订单档位映射已变更，请重新下单")
            if existing.pay_url and (self.clock() - existing.updated_at) < LINK_REUSE_SECONDS:
                return self._create_response(existing)
            # Stale link: refresh below, keeping the stored row.

        sub2_order = self._sub2_order(out_trade_no)
        if str(sub2_order.get("status")) != STATUS_PENDING.upper():
            raise BridgeError("订单状态不可支付，请重新下单")
        if not self._amount_matches_sub2(sub2_order, cents):
            raise BridgeError("订单金额校验失败，请联系管理员")

        user_id = wp_user_id(self.settings.user_id_prefix, sub2_order["user_id"])
        access = self._access(mode, user_id, tier.entitlement_id)

        # Fail closed on non-quota or unavailable responses.
        access_state = str(access.get("access") or "").strip()
        remaining = quota_remaining(access)
        if access_state not in ("granted", "purchase_required") or remaining is None:
            reason = access.get("reason") if isinstance(access.get("reason"), dict) else {}
            code = str(reason.get("code") or "")
            log.warning(
                "access unavailable mode=%s user=%s ent=%s access=%s reason_code=%s",
                mode.name,
                user_id,
                tier.entitlement_id,
                access_state,
                code,
            )
            raise BridgeError("该充值档位暂不可用，请稍后重试", code=code)

        pay_url, qr_url = purchase_link(access)
        if not pay_url:
            if remaining >= tier.quota_units:
                raise BridgeError("该账号已有未入账的充值，请联系管理员处理后再下单")
            raise BridgeError("暂时无法生成支付链接，请稍后重试")
        qr_payload = alipay_qr_payload(qr_url) or pay_url

        now = self.clock()
        order = Order(
            out_trade_no=out_trade_no,
            mode=mode.name,
            user_id=user_id,
            amount_cents=cents,
            status=STATUS_PENDING,
            trade_no=f"WP{out_trade_no}",
            pay_url=pay_url,
            qr_code=qr_payload,
            pay_type=(form.get("type") or "").strip(),
            subject=(form.get("name") or "").strip(),
            notify_url=self._resolve_notify_url(form),
            created_at=now,
            updated_at=now,
            attempts=0,
            note="",
            entitlement_id=tier.entitlement_id,
            quota_units=tier.quota_units,
        )
        if existing is None:
            self.store.insert(order)
        else:
            self.store.set_payment_details(out_trade_no, order.trade_no, order.pay_url, order.qr_code)
            order = self.store.get(out_trade_no) or order
        log.info(
            "order created out_trade_no=%s user=%s amount=%s mode=%s ent=%s units=%s",
            out_trade_no,
            user_id,
            format_cny(cents),
            mode.name,
            tier.entitlement_id,
            tier.quota_units,
        )
        return self._create_response(order)

    @staticmethod
    def _create_response(order: Order) -> dict[str, Any]:
        return {
            "code": 1,
            "msg": "success",
            "trade_no": order.trade_no,
            "payurl": order.pay_url,
            "qrcode": order.qr_code,
        }

    def _sub2_order(self, out_trade_no: str) -> dict[str, Any]:
        try:
            row = self.lookup.order(out_trade_no)
        except Exception as exc:  # noqa: BLE001
            raise BridgeError("无法读取订单信息，请稍后重试") from exc
        if not row:
            raise BridgeError("sub2api 订单不存在")
        return row

    @staticmethod
    def _amount_matches_sub2(row: dict[str, Any], cents: int) -> bool:
        try:
            pay_amount = float(row.get("pay_amount"))
        except (TypeError, ValueError):
            return False
        return abs(pay_amount - cents / 100) < 0.005

    def _access(self, mode: Mode, user_id: str, entitlement_id: str) -> dict[str, Any]:
        try:
            return self.watchapay.access(mode, user_id, entitlement_id)
        except WatchapayError as exc:
            log.error(
                "access failed user=%s mode=%s ent=%s error=%s",
                user_id,
                mode.name,
                entitlement_id,
                exc,
            )
            raise BridgeError("支付渠道暂时不可用，请稍后重试") from exc

    # --- query ------------------------------------------------------------

    def query_order(self, mode: Mode, out_trade_no: str) -> dict[str, Any]:
        order = self.store.get(out_trade_no)
        if order is None or order.mode != mode.name:
            return {"code": 0, "msg": "订单不存在"}
        paid = order.status in PAID_QUERY_STATUSES
        return {
            "code": 1,
            "msg": "success",
            "status": 1 if paid else 0,
            "trade_no": order.trade_no,
            "out_trade_no": order.out_trade_no,
            "money": format_cny(order.amount_cents),
            "trade_status": easypay.TRADE_STATUS_SUCCESS if paid else easypay.TRADE_STATUS_WAIT,
        }

    # --- reconciliation ---------------------------------------------------

    def reconcile(self) -> ReconcileStats:
        with self._reconcile_lock:
            return self._reconcile_locked()

    def _reconcile_locked(self) -> ReconcileStats:
        stats = ReconcileStats()
        now = self.clock()
        cutoff = now - self.settings.order_ttl_hours * 3600
        expired = self.store.expire_old(cutoff)
        if expired:
            log.info("expired %s bridge order(s) past the polling window", expired)

        for mode in self.settings.modes.values():
            for user_id, stored_ent in self.store.active_targets(mode.name, cutoff):
                stats.users += 1
                try:
                    claimed, consumed = self._reconcile_target(mode, user_id, stored_ent, cutoff, stats)
                    stats.claimed += claimed
                    stats.consumed += consumed
                except Exception:  # noqa: BLE001 - keep the worker alive
                    stats.errors += 1
                    log.exception("reconcile failed mode=%s user=%s ent=%s", mode.name, user_id, stored_ent)
        return stats

    def _order_units(self, mode: Mode, order: Order) -> int:
        if order.quota_units > 0:
            return order.quota_units
        tier = mode.tier_for_cents(order.amount_cents)
        if tier is not None:
            return tier.quota_units
        return order.amount_cents // 100

    def _resolve_entitlement(self, mode: Mode, stored_ent: str, orders: list[Order]) -> str:
        if stored_ent:
            return stored_ent
        for o in orders:
            if o.entitlement_id:
                return o.entitlement_id
            tier = mode.tier_for_cents(o.amount_cents)
            if tier is not None:
                return tier.entitlement_id
        return mode.entitlement_id

    def _reconcile_target(
        self,
        mode: Mode,
        user_id: str,
        stored_ent: str,
        cutoff: float,
        stats: ReconcileStats,
    ) -> tuple[int, int]:
        orders = self.store.open_orders(mode.name, user_id, cutoff, entitlement_id=stored_ent)
        if not orders:
            return 0, 0

        entitlement_id = self._resolve_entitlement(mode, stored_ent, orders)
        if not entitlement_id:
            log.error("user=%s mode=%s cannot resolve entitlement_id", user_id, mode.name)
            stats.errors += 1
            return 0, 0

        # Recover any order left in `notifying` after an unexpected process crash.
        recovered_any = False
        for order in orders:
            if order.status != STATUS_NOTIFYING:
                continue
            decision, _ = self._notify_decision(order)
            if decision == "already_paid":
                self.store.set_status(order.out_trade_no, STATUS_NOTIFIED, note="recovered notifying -> notified")
                recovered_any = True
            elif decision != "skip":
                self.store.set_status(order.out_trade_no, STATUS_PENDING, note="recovered notifying -> pending")
                recovered_any = True
        if recovered_any:
            orders = self.store.open_orders(mode.name, user_id, cutoff, entitlement_id=stored_ent)

        access = self.watchapay.access(mode, user_id, entitlement_id)
        remaining = quota_remaining(access)
        if remaining is None:
            log.error("user=%s mode=%s ent=%s entitlement is not a quota product", user_id, mode.name, entitlement_id)
            return 0, 0

        claimed = consumed = 0

        # Step 1: retry WatchaPay consumption for orders already credited in Sub2API.
        notified_orders = [o for o in orders if o.status == STATUS_NOTIFIED]
        still_notified: list[Order] = []
        for order in notified_orders:
            units = self._order_units(mode, order)
            ok, new_remaining = self._consume_order(mode, order, user_id, entitlement_id, units)
            if ok:
                consumed += 1
                remaining = new_remaining if new_remaining is not None else max(0, remaining - units)
                self._notify_admin_payment(mode, order, None, consumed=True)
            else:
                stats.errors += 1
                still_notified.append(order)

        # Reserve unconsumed units of still-notified or unrecovered notifying orders.
        still_notifying = [o for o in orders if o.status == STATUS_NOTIFYING]
        reserved = sum(self._order_units(mode, o) for o in (*still_notified, *still_notifying))
        available = remaining - reserved
        pending = [o for o in orders if o.status == STATUS_PENDING]

        # Step 2: claim pending orders covered by available paid quota.
        for order in list(pending):
            units = self._order_units(mode, order)
            if units <= 0 or available < units:
                continue
            if not self._choose(mode, order, pending, available):
                continue
            decision, sub2_row = self._notify_decision(order)
            if decision == "skip":
                continue
            if decision == "unmatched":
                self.store.set_status(order.out_trade_no, STATUS_UNMATCHED, note="sub2 订单已不可入账")
                pending.remove(order)
                continue
            if decision in ("notify", "notify_expired"):
                # Mark notifying BEFORE sending the webhook so Sub2API's
                # synchronous api.php?act=order check confirms TRADE_SUCCESS.
                self.store.set_status(order.out_trade_no, STATUS_NOTIFYING)
                params = self._notify_params(mode, order)
                notify_url = (
                    self.settings.sub2_notify_url if self.settings.sub2_force_notify_url else order.notify_url
                )
                ok, detail = self.notifier.notify(notify_url, params, mode.pkey)
                if not ok:
                    if order.attempts + 1 >= MAX_NOTIFY_ATTEMPTS:
                        self.store.set_status(
                            order.out_trade_no,
                            STATUS_UNMATCHED,
                            note=f"notify gave up: {detail}"[:200],
                            bump_attempts=True,
                        )
                    else:
                        self.store.set_status(
                            order.out_trade_no,
                            STATUS_PENDING,
                            note=f"notify failed: {detail}"[:200],
                            bump_attempts=True,
                        )
                    log.warning("notify failed out_trade_no=%s detail=%s", order.out_trade_no, detail)
                    pending.remove(order)
                    continue

                if decision == "notify_expired":
                    # Sub2API v0.2.28+ (PR #9258) recovers EXPIRED orders synchronously
                    # to PAID/COMPLETED before returning "success", whereas older Sub2API
                    # (< 0.2.28) may return "success" without crediting. Always verify
                    # authoritative DB state before consuming WatchaPay quota!
                    verified = self._verify_sub2_credited(order.out_trade_no)
                    if verified is None:
                        # Transient DB error: leave order in `notifying` and reserve its
                        # units for the rest of this cycle so no sibling pending order
                        # can claim them while next cycle's crash-recovery verifies DB state.
                        log.warning(
                            "post-notify DB verify unavailable for expired order out_trade_no=%s; deferring",
                            order.out_trade_no,
                        )
                        still_notifying.append(order)
                        available -= units
                        pending.remove(order)
                        continue
                    if not verified:
                        self.store.set_status(
                            order.out_trade_no,
                            STATUS_UNMATCHED,
                            note="sub2 未补单过期订单（请升级 Sub2API >= 0.2.28）",
                        )
                        log.warning(
                            "expired order not recovered by sub2 out_trade_no=%s; keeping watchapay quota intact",
                            order.out_trade_no,
                        )
                        pending.remove(order)
                        continue
                    log.info("expired sub2 order recovered and verified out_trade_no=%s", order.out_trade_no)

            self.store.set_status(order.out_trade_no, STATUS_NOTIFIED, note="")
            pending.remove(order)
            available -= units
            claimed += 1
            log.info(
                "claimed out_trade_no=%s user=%s ent=%s units=%s",
                order.out_trade_no,
                user_id,
                entitlement_id,
                units,
            )

            ok, new_remaining = self._consume_order(mode, order, user_id, entitlement_id, units)
            if ok:
                consumed += 1
                remaining = new_remaining if new_remaining is not None else max(0, remaining - units)
            else:
                stats.errors += 1
                still_notified.append(order)

            self._notify_admin_payment(mode, order, sub2_row, consumed=ok)

        remaining_open = self.store.open_orders(mode.name, user_id, cutoff, entitlement_id=stored_ent)
        has_pending_retry = any(o.status == STATUS_PENDING for o in remaining_open)
        orphan_key = f"orphan:{mode.name}:{entitlement_id}:{user_id}"
        orphan_mail_key = f"orphan_mail:{mode.name}:{entitlement_id}:{user_id}"
        if available > 0 and not still_notified and not still_notifying and not has_pending_retry:
            self.store.kv_set(orphan_key, str(available))
            log.error(
                "unattributed paid quota mode=%s ent=%s user=%s leftover=%s (no matching pending order)",
                mode.name,
                entitlement_id,
                user_id,
                available,
            )
            self._notify_admin_orphan(mode, user_id, entitlement_id, available, orphan_mail_key)
        elif available <= 0 and not still_notified and not still_notifying:
            self.store.kv_delete(orphan_key)
            self.store.kv_delete(orphan_mail_key)

        return claimed, consumed

    def _consume_order(
        self,
        mode: Mode,
        order: Order,
        user_id: str,
        entitlement_id: str,
        units: int,
    ) -> tuple[bool, int | None]:
        """Atomically consume WatchaPay quota using the order's stable key.

        Only HTTP 200 confirms consumption. On 409 idempotency_conflict or
        insufficient_quota we keep the order in ``notified`` (reserving its
        units) and log the error for inspection/retry rather than falsely
        marking it consumed.
        """
        try:
            resp = self.watchapay.consume(mode, user_id, units, f"wp-{order.out_trade_no}", entitlement_id)
        except WatchapayError as exc:
            self.store.set_status(
                order.out_trade_no,
                STATUS_NOTIFIED,
                note=f"consume error: {exc}"[:200],
            )
            log.error(
                "consume failed out_trade_no=%s user=%s ent=%s units=%s error=%s",
                order.out_trade_no,
                user_id,
                entitlement_id,
                units,
                exc,
            )
            return False, None
        self.store.set_status(order.out_trade_no, STATUS_CONSUMED, note="")
        return True, quota_remaining(resp)

    def _choose(self, mode: Mode, order: Order, pending: list[Order], available: int) -> bool:
        """Prefer an exact quota match, otherwise the largest fitting order;
        among equals the oldest wins (``pending`` is created_at ascending).
        In Plan B (one SKU per tier) every order in the group has the same
        units, so this cleanly picks the oldest pending order."""
        units = self._order_units(mode, order)
        if units == available:
            return True
        fitting = [o for o in pending if 0 < self._order_units(mode, o) <= available]
        if not fitting:
            return False
        best = max(self._order_units(mode, o) for o in fitting)
        return units == best

    def _notify_decision(self, order: Order) -> tuple[str, dict | None]:
        """Decide whether Sub2API can still accept a payment for this order."""
        try:
            row = self.lookup.order(order.out_trade_no)
        except Exception as exc:  # noqa: BLE001
            log.warning("sub2 lookup failed out_trade_no=%s error=%s", order.out_trade_no, exc)
            return "skip", None
        if not row:
            return "unmatched", None
        status = str(row.get("status") or "").upper()
        if status in ("PENDING", "CANCELLED"):
            return "notify", row
        if status in ("PAID", "RECHARGING", "COMPLETED"):
            return "already_paid", row
        if status == STATUS_EXPIRED.upper():
            grace = self.settings.sub2_expired_grace_minutes
            if grace <= 0:
                # Sub2API v0.2.28+ recovers EXPIRED orders regardless of expiry age.
                # Post-callback DB verification protects legacy Sub2API (< 0.2.28).
                return "notify_expired", row
            updated_ts = _parse_timestamp(row.get("updated_at"))
            age_minutes = (self.clock() - updated_ts) / 60 if updated_ts is not None else 1e9
            if age_minutes <= grace:
                return "notify_expired", row
            return "unmatched", row
        return "skip", row

    def _verify_sub2_credited(self, out_trade_no: str) -> bool | None:
        """Verify Sub2API DB actually transitioned an expired order to a paid state."""
        try:
            row = self.lookup.order(out_trade_no)
        except Exception as exc:  # noqa: BLE001
            log.warning("post-notify sub2 verify lookup failed out_trade_no=%s error=%s", out_trade_no, exc)
            return None
        if not row:
            return False
        status = str(row.get("status") or "").upper()
        return status in ("PAID", "RECHARGING", "COMPLETED")

    def _notify_admin_payment(
        self,
        mode: Mode,
        order: Order,
        sub2_row: dict | None,
        *,
        consumed: bool,
    ) -> None:
        """Best-effort, deduplicated admin email trigger. Must NEVER raise."""
        if self.admin_mailer is None or not self.settings.admin_mail.allows_mode(mode.name):
            return
        dedup_key = f"admin_mail:{order.out_trade_no}"
        try:
            if self.store.kv_get(dedup_key) is not None:
                return
            row = sub2_row
            if row is None:
                try:
                    row = self.lookup.order(order.out_trade_no)
                except Exception:  # noqa: BLE001 - optional metadata lookup
                    row = None
            user_email = str((row or {}).get("user_email") or "").strip()
            user_name = str((row or {}).get("user_name") or "").strip()
            pay_type = order.pay_type or str((row or {}).get("payment_type") or "alipay").strip()
            notice = PaymentNotice(
                out_trade_no=order.out_trade_no,
                trade_no=order.trade_no,
                mode=mode.name,
                user_id=order.user_id,
                amount_cents=order.amount_cents,
                user_email=user_email,
                user_name=user_name,
                pay_type=pay_type,
                subject=order.subject,
                entitlement_id=order.entitlement_id,
                quota_units=self._order_units(mode, order),
                consumed=consumed,
                paid_at=self.clock(),
            )
            self.store.kv_set(dedup_key, f"queued:{int(self.clock())}")
            self.admin_mailer.notify_payment(notice)
        except Exception:  # noqa: BLE001 - never impact order crediting/consume
            log.exception("failed to enqueue admin payment mail out_trade_no=%s", order.out_trade_no)

    def _notify_admin_orphan(
        self,
        mode: Mode,
        user_id: str,
        entitlement_id: str,
        leftover_units: int,
        dedup_key: str,
    ) -> None:
        """Best-effort, deduplicated alert email for unattributed paid quota."""
        if (
            self.admin_mailer is None
            or not hasattr(self.admin_mailer, "notify_orphan_quota")
            or not self.settings.admin_mail.alert_orphan
            or not self.settings.admin_mail.allows_mode(mode.name)
        ):
            return
        try:
            marker = f"units:{leftover_units}"
            if self.store.kv_get(dedup_key) == marker:
                return
            alert = OrphanQuotaAlert(
                mode=mode.name,
                user_id=user_id,
                entitlement_id=entitlement_id,
                leftover_units=leftover_units,
                detected_at=self.clock(),
            )
            self.store.kv_set(dedup_key, marker)
            self.admin_mailer.notify_orphan_quota(alert)
        except Exception:  # noqa: BLE001 - never crash reconciliation loop
            log.exception("failed to enqueue orphan alert mode=%s user=%s", mode.name, user_id)

    def _notify_params(self, mode: Mode, order: Order) -> dict[str, str]:
        return {
            "pid": mode.pid,
            "trade_no": order.trade_no,
            "out_trade_no": order.out_trade_no,
            "type": order.pay_type or "alipay",
            "name": order.subject or "余额充值",
            "money": format_cny(order.amount_cents),
            "trade_status": easypay.TRADE_STATUS_SUCCESS,
        }

    # --- admin ------------------------------------------------------------

    def status(self, limit: int = 50) -> dict[str, Any]:
        safe_limit = max(1, min(500, int(limit)))
        orders = self.store.recent(safe_limit)
        mail_kv = self.store.kv_prefix("admin_mail:")
        orphan_kv = self.store.kv_prefix("orphan:")

        orphans = []
        for key, (val, updated_at) in orphan_kv.items():
            # key format: orphan:<mode>:<entitlement_id>:<user_id>
            parts = key.split(":", 3)
            if len(parts) == 4:
                orphans.append(
                    {
                        "mode": parts[1],
                        "entitlement_id": parts[2],
                        "user": parts[3],
                        "leftover_units": int(val) if val.isdigit() else val,
                        "updated_at": updated_at,
                    }
                )

        return {
            "config": json.loads(dumps_public(self.settings)),
            "summary": self.store.status_counts(),
            "orphans": orphans,
            "orders": [
                {
                    "out_trade_no": o.out_trade_no,
                    "mode": o.mode,
                    "user": o.user_id,
                    "entitlement_id": o.entitlement_id,
                    "quota_units": o.quota_units,
                    "amount_cny": format_cny(o.amount_cents),
                    "status": o.status,
                    "trade_no": o.trade_no,
                    "attempts": o.attempts,
                    "note": o.note,
                    "mail_status": (mail_kv.get(f"admin_mail:{o.out_trade_no}") or ("", 0.0))[0],
                    "created_at": o.created_at,
                    "updated_at": o.updated_at,
                }
                for o in orders
            ],
        }
