"""Asynchronous, fail-safe SMTP admin notifications for completed payments & alerts.

Uses a single dedicated daemon worker thread backed by a bounded queue so
container thread limits (``pids_limit: 64``) are respected and SMTP latency or
outages can never block EasyPay webhook delivery or WatchaPay consumption.

Features:
- Multipart ``text/plain`` + responsive ``text/html`` payment receipt cards
  (HTML can be toggled via ``SMTP_HTML=true/false``; all fields are HTML-escaped).
- Deduplicated orphan/unattributed paid quota alert emails so operators never
  miss late payments after a Sub2API order expires.
- Retry with linear backoff and automatic SMTP password redaction in logs/KV.
"""

from __future__ import annotations

import html
import logging
import queue
import smtplib
import ssl
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from typing import Callable

from .config import DEFAULT_SITE_NAME, AdminMailConfig

log = logging.getLogger("bridge.mailer")

MAX_QUEUE_SIZE = 256
RETRY_DELAY_SECONDS = 3.0

_PAY_TYPE_LABELS = {
    "alipay": "支付宝",
    "wxpay": "微信支付",
    "wechat": "微信支付",
}


@dataclass(frozen=True)
class PaymentNotice:
    out_trade_no: str
    trade_no: str
    mode: str
    user_id: str
    amount_cents: int
    user_email: str = ""
    user_name: str = ""
    pay_type: str = "alipay"
    subject: str = ""
    entitlement_id: str = ""
    quota_units: int = 0
    consumed: bool = True
    paid_at: float = 0.0


@dataclass(frozen=True)
class OrphanQuotaAlert:
    mode: str
    user_id: str
    entitlement_id: str
    leftover_units: int
    detected_at: float = 0.0


@dataclass(frozen=True)
class _QueuedMail:
    tracking_key: str
    subject: str
    text_body: str
    html_body: str
    log_label: str


def format_local_time(config: AdminMailConfig | None = None, ts: float | None = None) -> str:
    offset_hours = config.timezone_offset_hours if config is not None else 8.0
    label = config.timezone_label if config is not None else "北京时间"
    tz = timezone(timedelta(hours=offset_hours))
    dt = datetime.fromtimestamp(ts if ts else time.time(), tz=tz)
    return f"{dt.strftime('%Y-%m-%d %H:%M:%S')} ({label})"


def build_payment_email(config: AdminMailConfig, notice: PaymentNotice) -> tuple[str, str]:
    """Return ``(subject, plain_text_body)`` for an admin payment notification."""
    site = config.site_name or DEFAULT_SITE_NAME
    amount_str = f"¥{notice.amount_cents / 100:.2f}"
    pay_label = _PAY_TYPE_LABELS.get((notice.pay_type or "").lower(), notice.pay_type or "支付宝")
    who = notice.user_email or notice.user_id
    mode_tag = "[沙盒] " if notice.mode != "live" else ""

    subject = f"[{site} 收款通知] {mode_tag}{pay_label}到账 {amount_str}（{who}）"

    status_text = (
        "已自动入账 sub2api 并核销爱猹收额度"
        if notice.consumed
        else "已自动入账 sub2api（爱猹收额度核销正在自动重试）"
    )
    lines = [
        f"【{site} 管理员收款通知】",
        "",
        f"到账金额：{amount_str} (CNY)",
        f"支付方式：{pay_label}（爱猹收）",
        f"客户邮箱：{notice.user_email or '（未记录）'}",
    ]
    if notice.user_name:
        lines.append(f"客户昵称：{notice.user_name}")
    lines.extend(
        [
            f"用户标识：{notice.user_id}",
            f"订单编号：{notice.out_trade_no}",
            f"网关单号：{notice.trade_no}",
            f"商品名称：{notice.subject or '余额充值'}",
            f"处理状态：{status_text}",
            f"到账时间：{format_local_time(config, notice.paid_at or time.time())}",
            f"运行环境：{notice.mode}",
        ]
    )
    return subject, "\n".join(lines) + "\n"


def build_payment_email_html(config: AdminMailConfig, notice: PaymentNotice) -> str:
    """Build a clean, HTML-escaped responsive card for payment notifications."""
    site = html.escape(config.site_name or DEFAULT_SITE_NAME)
    amount_str = html.escape(f"¥{notice.amount_cents / 100:.2f}")
    pay_label = html.escape(_PAY_TYPE_LABELS.get((notice.pay_type or "").lower(), notice.pay_type or "支付宝"))
    mode_badge = (
        '<span style="display:inline-block;padding:2px 8px;border-radius:999px;background:#fef3c7;'
        'color:#92400e;font-size:12px;font-weight:600;margin-left:8px;">SANDBOX</span>'
        if notice.mode != "live"
        else '<span style="display:inline-block;padding:2px 8px;border-radius:999px;background:#dcfce7;'
        'color:#166534;font-size:12px;font-weight:600;margin-left:8px;">LIVE</span>'
    )
    if notice.consumed:
        status_pill = (
            '<span style="display:inline-block;padding:4px 10px;border-radius:6px;background:#ecfdf5;'
            'color:#047857;font-size:12px;font-weight:600;">✓ 已自动入账并核销爱猹收额度</span>'
        )
    else:
        status_pill = (
            '<span style="display:inline-block;padding:4px 10px;border-radius:6px;background:#fffbeb;'
            'color:#b45309;font-size:12px;font-weight:600;">⏳ 已入账（额度核销自动重试中）</span>'
        )

    rows = [
        ("支付方式", f"{pay_label}（爱猹收）"),
        ("客户邮箱", html.escape(notice.user_email or "（未记录）")),
    ]
    if notice.user_name:
        rows.append(("客户昵称", html.escape(notice.user_name)))
    rows.extend(
        [
            ("用户标识", f"<code>{html.escape(notice.user_id)}</code>"),
            ("订单编号", f"<code>{html.escape(notice.out_trade_no)}</code>"),
            ("网关单号", f"<code>{html.escape(notice.trade_no)}</code>"),
            ("商品名称", html.escape(notice.subject or "余额充值")),
            ("到账时间", html.escape(format_local_time(config, notice.paid_at or time.time()))),
        ]
    )
    table_rows = "\n".join(
        f'<tr>'
        f'<td style="padding:10px 0;color:#64748b;font-size:13px;width:96px;border-bottom:1px solid #f1f5f9;">{k}</td>'
        f'<td style="padding:10px 0;color:#0f172a;font-size:13px;font-weight:500;border-bottom:1px solid #f1f5f9;">{v}</td>'
        f'</tr>'
        for k, v in rows
    )

    return (
        '<!DOCTYPE html><html lang="zh-CN"><body style="margin:0;padding:24px;background:#f8fafc;'
        'font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',\'Microsoft YaHei\',sans-serif;">'
        '<div style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;'
        'border-radius:14px;overflow:hidden;box-shadow:0 4px 16px rgba(15,23,42,0.06);">'
        '<div style="background:linear-gradient(135deg,#0f172a 0%,#1e3a8a 100%);padding:22px 26px;color:#ffffff;">'
        f'<div style="font-size:13px;opacity:0.85;">{site} · 管理员收款通知 {mode_badge}</div>'
        f'<div style="font-size:34px;font-weight:700;letter-spacing:-0.5px;margin-top:8px;">{amount_str} '
        '<span style="font-size:14px;font-weight:500;opacity:0.8;">CNY</span></div>'
        f'<div style="margin-top:12px;">{status_pill}</div>'
        '</div>'
        '<div style="padding:18px 26px 24px;">'
        f'<table style="width:100%;border-collapse:collapse;">{table_rows}</table>'
        '<div style="margin-top:18px;font-size:12px;color:#94a3b8;">'
        '此邮件由 sub2api-watchapay-bridge 异步自动发送，请勿直接回复。'
        '</div></div></div></body></html>'
    )


def build_orphan_alert_email(config: AdminMailConfig, alert: OrphanQuotaAlert) -> tuple[str, str, str]:
    """Return ``(subject, text_body, html_body)`` for an unattributed paid quota alert."""
    site = config.site_name or DEFAULT_SITE_NAME
    mode_tag = "[沙盒] " if alert.mode != "live" else ""
    ts_str = format_local_time(config, alert.detected_at or time.time())
    subject = f"[{site} 异常告警] {mode_tag}发现未归属已付额度（{alert.user_id} / 剩余 {alert.leftover_units}）"
    text_body = (
        f"【{site} 未归属已付额度告警】\n\n"
        "系统在爱猹收检测到该用户仍有已付款但未匹配的额度，且当前没有可承接的待支付 Sub2API 订单。\n"
        "常见原因：买家在 Sub2API 订单过期后才扫码付款，或直接复用历史支付码付款。\n\n"
        f"运行环境：{alert.mode}\n"
        f"用户标识：{alert.user_id}\n"
        f"权益编号：{alert.entitlement_id}\n"
        f"剩余额度：{alert.leftover_units} 单位\n"
        f"检测时间：{ts_str}\n\n"
        "建议处理：调用桥接 GET /admin/state 查看订单明细与 orphans 字段，并与 Sub2API 后台核对后决定手动补单或协助退款。\n"
    )
    html_body = (
        '<!DOCTYPE html><html lang="zh-CN"><body style="margin:0;padding:24px;background:#f8fafc;'
        'font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',\'Microsoft YaHei\',sans-serif;">'
        '<div style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #fecaca;'
        'border-radius:14px;overflow:hidden;">'
        '<div style="background:linear-gradient(135deg,#991b1b 0%,#dc2626 100%);padding:20px 26px;color:#ffffff;">'
        f'<div style="font-size:13px;opacity:0.9;">{html.escape(site)} · 支付对账异常告警</div>'
        '<div style="font-size:22px;font-weight:700;margin-top:6px;">发现未归属已付额度（需人工核查）</div>'
        '</div>'
        '<div style="padding:20px 26px;font-size:13px;color:#334155;line-height:1.65;">'
        '<p style="margin:0 0 14px;">系统在爱猹收检测到用户仍有已付款额度，但无对应的待支付 Sub2API 订单（常见于订单过期后晚付款）。</p>'
        '<table style="width:100%;border-collapse:collapse;">'
        f'<tr><td style="padding:8px 0;color:#64748b;width:96px;border-bottom:1px solid #f1f5f9;">运行环境</td>'
        f'<td style="padding:8px 0;font-weight:600;border-bottom:1px solid #f1f5f9;">{html.escape(alert.mode)}</td></tr>'
        f'<tr><td style="padding:8px 0;color:#64748b;border-bottom:1px solid #f1f5f9;">用户标识</td>'
        f'<td style="padding:8px 0;font-weight:600;border-bottom:1px solid #f1f5f9;"><code>{html.escape(alert.user_id)}</code></td></tr>'
        f'<tr><td style="padding:8px 0;color:#64748b;border-bottom:1px solid #f1f5f9;">权益编号</td>'
        f'<td style="padding:8px 0;font-weight:600;border-bottom:1px solid #f1f5f9;"><code>{html.escape(alert.entitlement_id)}</code></td></tr>'
        f'<tr><td style="padding:8px 0;color:#64748b;border-bottom:1px solid #f1f5f9;">未归属额度</td>'
        f'<td style="padding:8px 0;color:#dc2626;font-weight:700;border-bottom:1px solid #f1f5f9;">{alert.leftover_units} 单位</td></tr>'
        f'<tr><td style="padding:8px 0;color:#64748b;">检测时间</td>'
        f'<td style="padding:8px 0;">{html.escape(ts_str)}</td></tr>'
        '</table>'
        '<p style="margin:16px 0 0;color:#64748b;font-size:12px;">请通过 <code>GET /admin/state</code> 核查订单与 <code>orphans</code> 字段。</p>'
        '</div></div></body></html>'
    )
    return subject, text_body, html_body


def _sanitize_error(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "<REDACTED>")
    return text


def _smtp_send(config: AdminMailConfig, subject: str, body: str, html_body: str = "") -> None:
    if not config.enabled:
        raise RuntimeError("admin mailer is disabled")

    msg = EmailMessage()
    sender_from = config.smtp_from or config.smtp_username
    msg["From"] = formataddr((config.smtp_from_name, sender_from)) if config.smtp_from_name else sender_from
    msg["To"] = ", ".join(config.recipients)
    msg["Subject"] = subject
    msg.set_content(body, subtype="plain", charset="utf-8")
    if html_body:
        msg.add_alternative(html_body, subtype="html", charset="utf-8")

    tls_mode = (config.smtp_tls_mode or "starttls").lower()
    ssl_ctx = ssl.create_default_context()

    if tls_mode == "ssl":
        client = smtplib.SMTP_SSL(config.smtp_host, config.smtp_port, timeout=config.timeout, context=ssl_ctx)
    else:
        client = smtplib.SMTP(config.smtp_host, config.smtp_port, timeout=config.timeout)

    try:
        client.ehlo()
        if tls_mode == "starttls":
            client.starttls(context=ssl_ctx)
            client.ehlo()
        if config.smtp_username:
            client.login(config.smtp_username, config.smtp_password)
        client.send_message(msg, from_addr=sender_from, to_addrs=list(config.recipients))
    finally:
        try:
            client.quit()
        except Exception:  # noqa: BLE001 - QQ Mail may close immediately after QUIT
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


class AdminMailer:
    """Single-worker async mailer for admin payment notifications & alerts."""

    def __init__(
        self,
        config: AdminMailConfig,
        *,
        transport: Callable[..., None] = _smtp_send,
        on_result: Callable[[str, bool, str], None] | None = None,
        retry_delay: float = RETRY_DELAY_SECONDS,
        max_attempts: int | None = None,
    ) -> None:
        self.config = config
        self._transport = transport
        self._on_result = on_result
        self._retry_delay = retry_delay
        self._max_attempts = max(1, int(max_attempts if max_attempts is not None else config.max_attempts))
        self._queue: queue.Queue[_QueuedMail | None] = queue.Queue(maxsize=MAX_QUEUE_SIZE)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._lock = threading.Lock()

    def start(self) -> None:
        if not self.config.enabled:
            return
        with self._lock:
            if self._started:
                return
            self._started = True
            self._thread = threading.Thread(target=self._run, name="admin-mailer", daemon=True)
            self._thread.start()
            log.info(
                "admin mailer started recipients=%s host=%s:%s tls=%s html=%s modes=%s",
                len(self.config.recipients),
                self.config.smtp_host,
                self.config.smtp_port,
                self.config.smtp_tls_mode,
                self.config.html_enabled,
                ",".join(self.config.modes),
            )

    def _enqueue(self, item: _QueuedMail) -> bool:
        if not self._started:
            self.start()
        try:
            self._queue.put_nowait(item)
            return True
        except queue.Full:
            log.error("admin mail queue full; dropping %s", item.log_label)
            return False

    def notify_payment(self, notice: PaymentNotice) -> bool:
        """Queue a payment notification without blocking the caller."""
        if not self.config.allows_mode(notice.mode):
            return False
        subject, text_body = build_payment_email(self.config, notice)
        html_body = build_payment_email_html(self.config, notice) if self.config.html_enabled else ""
        return self._enqueue(
            _QueuedMail(
                tracking_key=notice.out_trade_no,
                subject=subject,
                text_body=text_body,
                html_body=html_body,
                log_label=f"out_trade_no={notice.out_trade_no} amount={notice.amount_cents / 100:.2f}",
            )
        )

    def notify_orphan_quota(self, alert: OrphanQuotaAlert) -> bool:
        """Queue an unattributed paid quota warning email without blocking."""
        if not self.config.alert_orphan or not self.config.allows_mode(alert.mode):
            return False
        subject, text_body, html_body = build_orphan_alert_email(self.config, alert)
        return self._enqueue(
            _QueuedMail(
                tracking_key=f"orphan:{alert.mode}:{alert.entitlement_id}:{alert.user_id}",
                subject=subject,
                text_body=text_body,
                html_body=html_body if self.config.html_enabled else "",
                log_label=f"orphan mode={alert.mode} user={alert.user_id} leftover={alert.leftover_units}",
            )
        )

    def send_test(self) -> tuple[str, str]:
        """Synchronously send a clearly labeled configuration test email."""
        site = self.config.site_name or DEFAULT_SITE_NAME
        ts_str = format_local_time(self.config)
        subject = f"[{site} 通知测试] 管理员收款邮件通知已启用"
        body = (
            f"【{site} 支付桥接邮件通知测试】\n\n"
            "这是一封配置验证测试邮件（并非真实客户订单）。\n"
            "此后每当有客户通过爱猹收扫码支付并自动入账 sub2api 后，"
            "系统都会异步向此管理员邮箱发送一封收款通知（含金额、客户邮箱、订单号与入账时间）。\n\n"
            f"生效环境：{', '.join(self.config.modes)}\n"
            f"孤儿告警：{'已启用' if self.config.alert_orphan else '已关闭'}\n"
            f"邮件格式：{'HTML 卡片 + 纯文本' if self.config.html_enabled else '纯文本'}\n"
            f"测试时间：{ts_str}\n"
        )
        html_body = ""
        if self.config.html_enabled:
            html_body = (
                '<!DOCTYPE html><html lang="zh-CN"><body style="margin:0;padding:24px;background:#f8fafc;'
                'font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',\'Microsoft YaHei\',sans-serif;">'
                '<div style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;'
                'border-radius:14px;overflow:hidden;">'
                '<div style="background:linear-gradient(135deg,#0f172a 0%,#2563eb 100%);padding:22px 26px;color:#ffffff;">'
                f'<div style="font-size:13px;opacity:0.85;">{html.escape(site)} · SMTP 通知测试</div>'
                '<div style="font-size:22px;font-weight:700;margin-top:6px;">✓ 邮件通知配置已生效</div>'
                '</div><div style="padding:20px 26px;font-size:13px;color:#334155;line-height:1.7;">'
                '<p style="margin:0 0 12px;">这是一封配置验证测试邮件（并非真实客户订单）。此后每次爱猹收支付成功入账，'
                '以及检测到未归属已付额度时，系统均会异步发送邮件通知。</p>'
                f'<p style="margin:0;color:#64748b;">生效环境：<b>{html.escape(", ".join(self.config.modes))}</b> · '
                f'测试时间：{html.escape(ts_str)}</p>'
                '</div></div></body></html>'
            )
        try:
            self._call_transport(subject, body, html_body)
        except Exception as exc:
            raise RuntimeError(_sanitize_error(f"{type(exc).__name__}: {exc}", self.config.smtp_password)) from None
        return subject, body

    def close(self, timeout: float = 5.0) -> None:
        self._stop.set()
        with self._lock:
            thread = self._thread
        if thread is None:
            return
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        thread.join(timeout=timeout)

    def _call_transport(self, subject: str, text_body: str, html_body: str) -> None:
        try:
            self._transport(self.config, subject, text_body, html_body)
        except TypeError:
            # Backward compatibility for 3-arg custom transports in external callers/tests
            self._transport(self.config, subject, text_body)

    def _run(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                if self._stop.is_set():
                    break
                continue
            if item is None:
                self._queue.task_done()
                break
            try:
                self._deliver(item)
            finally:
                self._queue.task_done()

    def _deliver(self, item: _QueuedMail) -> None:
        last_err = ""
        for attempt in range(1, self._max_attempts + 1):
            try:
                self._call_transport(item.subject, item.text_body, item.html_body)
                log.info(
                    "admin mail sent %s recipients=%s",
                    item.log_label,
                    len(self.config.recipients),
                )
                self._report_result(item.tracking_key, True, "sent")
                return
            except Exception as exc:  # noqa: BLE001 - never crash worker or leak password
                last_err = _sanitize_error(f"{type(exc).__name__}: {exc}", self.config.smtp_password)
                log.warning(
                    "admin mail attempt %s/%s failed %s error=%s",
                    attempt,
                    self._max_attempts,
                    item.log_label,
                    last_err,
                )
                if attempt < self._max_attempts and not self._stop.is_set():
                    self._stop.wait(self._retry_delay * attempt)
        log.error("admin mail gave up %s error=%s", item.log_label, last_err)
        self._report_result(item.tracking_key, False, last_err[:200])

    def _report_result(self, tracking_key: str, ok: bool, detail: str) -> None:
        if self._on_result is None:
            return
        try:
            self._on_result(tracking_key, ok, detail)
        except Exception:  # noqa: BLE001
            log.exception("admin mail result callback failed key=%s", tracking_key)
