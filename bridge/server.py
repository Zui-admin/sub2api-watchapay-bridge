"""HTTP surface: EasyPay-compatible endpoints consumed by Sub2API & admin APIs.

Routes
------
POST/GET /mapi.php         create a payment (returns payurl + qrcode)
GET/POST /api.php          act=order (status) / act=refund (unsupported)
GET      /health           liveness probe
GET      /tiers            configured price tiers per mode (no secrets)
GET      /admin/state      order overview, summary & orphan quotas (requires ADMIN_TOKEN)
POST     /admin/reconcile  trigger one reconciliation cycle immediately (requires ADMIN_TOKEN)
POST     /admin/test-mail  send a live SMTP test email (requires ADMIN_TOKEN)

Only Sub2API talks to this service on the internal Docker network; it should
never be exposed directly to the public internet and never returns secrets.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, easypay
from .config import Settings, dumps_public
from .orders import Bridge, BridgeError
from .store import Store

log = logging.getLogger("bridge.server")

MAX_BODY = 64 * 1024
_SENSITIVE_QS_RE = re.compile(r"((?:^|[?&])(?:key|pkey|token|sign|password|secret)=)([^&\s]+)", re.IGNORECASE)


def sanitize_log_text(text: str) -> str:
    """Scrub sensitive query-string secrets from any HTTP log message."""
    return _SENSITIVE_QS_RE.sub(r"\1<REDACTED>", text)


class BridgeApp:
    def __init__(self, settings: Settings, store: Store, bridge: Bridge) -> None:
        self.settings = settings
        self.store = store
        self.bridge = bridge


def make_handler(app: BridgeApp):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"sub2api-watchapay-bridge/{__version__}"
        sys_version = ""

        # --- plumbing --------------------------------------------------

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            # Never log raw query strings: api.php carries the merchant key
            # and legacy admin calls may carry ?token=...
            path_only = urllib.parse.urlparse(self.path).path
            log.debug("http %s %s -> %s (%s)", self.command, path_only, code, size)

        def log_message(self, fmt: str, *args) -> None:  # noqa: A003
            rendered = fmt % args if args else fmt
            log.debug("http %s", sanitize_log_text(rendered))

        def _send_json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_text(self, status: int, text: str, content_type: str = "text/plain; charset=utf-8") -> None:
            body = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_params(self) -> dict[str, str]:
            parsed = urllib.parse.urlparse(self.path)
            params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
            if self.command == "POST":
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_BODY:
                    raise BridgeError("请求体过大")
                raw = self.rfile.read(length) if length else b""
                ctype = (self.headers.get("Content-Type") or "").lower()
                if "application/json" in ctype and raw:
                    try:
                        data = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise BridgeError("请求体不是合法 JSON") from exc
                    if isinstance(data, dict):
                        params.update({str(k): str(v) for k, v in data.items()})
                elif raw:
                    body_params = urllib.parse.parse_qs(
                        raw.decode("utf-8", "replace"), keep_blank_values=True
                    )
                    params.update({k: v[0] for k, v in body_params.items()})
            return params

        def _extract_admin_token(self) -> str:
            auth = (self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
            header_tok = (self.headers.get("X-Admin-Token") or "").strip()
            if header_tok:
                return header_tok
            parsed = urllib.parse.urlparse(self.path)
            return (urllib.parse.parse_qs(parsed.query).get("token") or [""])[0].strip()

        def _require_admin(self) -> bool:
            expected = app.settings.admin_token
            if not expected:
                self._send_text(404, "not found")
                return False
            supplied = self._extract_admin_token()
            if not supplied or not _constant_time_equals(supplied, expected):
                self._send_text(403, "forbidden")
                return False
            return True

        # --- routing ---------------------------------------------------

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch()

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch()

        def _dispatch(self) -> None:
            path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
            try:
                if path == "/health":
                    return self._send_json(
                        200,
                        {"status": "ok", "version": __version__, "modes": sorted(app.settings.modes)},
                    )
                if path in ("/tiers", "/easypay/tiers"):
                    return self._send_text(200, dumps_public(app.settings), "application/json; charset=utf-8")
                if path == "/mapi.php":
                    return self._handle_create()
                if path == "/api.php":
                    return self._handle_api()
                if path == "/submit.php":
                    return self._send_json(
                        200,
                        {"code": 0, "msg": "本网关仅支持二维码/APP 支付模式，请在 sub2api 里把支付模式设为 qrcode"},
                    )
                if path == "/admin/state":
                    return self._handle_admin_state()
                if path == "/admin/reconcile":
                    if self.command != "POST":
                        return self._send_text(405, "method not allowed")
                    return self._handle_admin_reconcile()
                if path == "/admin/test-mail":
                    if self.command != "POST":
                        return self._send_text(405, "method not allowed")
                    return self._handle_admin_test_mail()
                return self._send_text(404, "not found")
            except BridgeError as exc:
                log.warning("bridge error path=%s message=%s", path, exc)
                self._send_json(200, {"code": 0, "msg": str(exc)})
            except Exception:  # noqa: BLE001 - never leak a traceback to the caller
                log.exception("unhandled error path=%s", path)
                self._send_json(200, {"code": 0, "msg": "网关内部错误，请稍后重试"})

        # --- endpoints ------------------------------------------------

        def _handle_create(self) -> None:
            params = self._read_params()
            mode = app.settings.mode_by_pid((params.get("pid") or "").strip())
            if mode is None:
                return self._send_json(200, {"code": 0, "msg": "未知的商户号"})
            if (params.get("sign_type") or easypay.SIGN_TYPE_MD5).upper() != easypay.SIGN_TYPE_MD5:
                return self._send_json(200, {"code": 0, "msg": "仅支持 MD5 签名"})
            if not easypay.verify(params, mode.pkey):
                log.warning("create rejected: bad signature out_trade_no=%s", params.get("out_trade_no", ""))
                return self._send_json(200, {"code": 0, "msg": "签名校验失败"})
            try:
                result = app.bridge.create_order(mode, params)
            except BridgeError as exc:
                return self._send_json(200, {"code": 0, "msg": str(exc)})
            return self._send_json(200, result)

        def _handle_api(self) -> None:
            params = self._read_params()
            mode = app.settings.mode_by_pid((params.get("pid") or "").strip())
            if mode is None:
                return self._send_json(200, {"code": 0, "msg": "未知的商户号"})
            supplied_key = (params.get("key") or params.get("pkey") or "").strip()
            if not _constant_time_equals(supplied_key, mode.pkey):
                log.warning("api rejected: bad key pid=%s", mode.pid)
                return self._send_json(200, {"code": 0, "msg": "密钥校验失败"})
            action = (params.get("act") or "").strip().lower()
            if action == "order":
                out_trade_no = (params.get("out_trade_no") or "").strip()
                if not out_trade_no:
                    return self._send_json(200, {"code": 0, "msg": "缺少 out_trade_no"})
                return self._send_json(200, app.bridge.query_order(mode, out_trade_no))
            if action == "refund":
                return self._send_json(
                    200,
                    {
                        "code": 0,
                        "msg": "本网关不支持接口退款；请在支付宝商家平台退款，退款成功后平台会自动收回权益",
                    },
                )
            return self._send_json(200, {"code": 0, "msg": "不支持的操作"})

        def _handle_admin_state(self) -> None:
            if not self._require_admin():
                return
            parsed = urllib.parse.urlparse(self.path)
            raw_limit = (urllib.parse.parse_qs(parsed.query).get("limit") or ["50"])[0]
            try:
                limit = int(raw_limit)
            except ValueError:
                limit = 50
            payload = app.bridge.status(limit=limit)
            return self._send_text(
                200,
                json.dumps(payload, ensure_ascii=False, indent=2),
                "application/json; charset=utf-8",
            )

        def _handle_admin_reconcile(self) -> None:
            if not self._require_admin():
                return
            stats = app.bridge.reconcile()
            return self._send_json(
                200,
                {
                    "ok": True,
                    "users": stats.users,
                    "claimed": stats.claimed,
                    "consumed": stats.consumed,
                    "errors": stats.errors,
                },
            )

        def _handle_admin_test_mail(self) -> None:
            if not self._require_admin():
                return
            mailer = app.bridge.admin_mailer
            if mailer is None or not app.settings.admin_mail.enabled:
                return self._send_json(400, {"ok": False, "error": "admin mail is not configured"})
            try:
                subject, _ = mailer.send_test()
            except Exception as exc:  # noqa: BLE001 - sanitized inside send_test
                return self._send_json(502, {"ok": False, "error": str(exc)})
            return self._send_json(
                200,
                {
                    "ok": True,
                    "subject": subject,
                    "recipients_count": len(app.settings.admin_mail.recipients),
                },
            )

    return Handler


def _constant_time_equals(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode(), right.encode())


def build_server(app: BridgeApp, host: str = "0.0.0.0", port: int = 8080) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(app))
    server.daemon_threads = True
    return server
