"""Sub2API side helpers: read-only order lookup + signed EasyPay notification."""

from __future__ import annotations

import logging
import urllib.error
import urllib.parse
import urllib.request

from . import __version__, easypay

log = logging.getLogger("bridge.sub2")


class Sub2LookupError(RuntimeError):
    pass


def _redact_dsn_secret(message: str, dsn: str) -> str:
    try:
        parsed = urllib.parse.urlparse(dsn)
        pw = urllib.parse.unquote(parsed.password or "")
    except Exception:  # noqa: BLE001
        pw = ""
    if pw and pw in message:
        message = message.replace(pw, "<REDACTED>")
    return message


class Sub2Lookup:
    """Read-only view of Sub2API ``payment_orders``.

    The bridge needs the stable sub2 user id that owns an order: EasyPay's
    ``mapi.php`` parameters do not carry it, and ``out_trade_no`` does not
    encode it. A dedicated PostgreSQL role with ``SELECT`` on
    ``payment_orders`` only is used.
    """

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def order(self, out_trade_no: str) -> dict | None:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:  # pragma: no cover - packaging guard
            raise Sub2LookupError(f"psycopg unavailable: {exc}") from exc
        try:
            with psycopg.connect(self.dsn, connect_timeout=6, row_factory=dict_row) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT user_id, user_email, user_name, amount, pay_amount, payment_type, "
                        "status, order_type, updated_at "
                        "FROM payment_orders WHERE out_trade_no = %s",
                        (out_trade_no,),
                    )
                    row = cur.fetchone()
        except Exception as exc:  # noqa: BLE001 - surface as a typed, redacted error
            raise Sub2LookupError(_redact_dsn_secret(str(exc), self.dsn)) from exc
        return dict(row) if row else None


class Sub2Notifier:
    def __init__(self, timeout: float = 12.0) -> None:
        self.timeout = timeout

    def notify(self, notify_url: str, params: dict, pkey: str) -> tuple[bool, str]:
        """POST a signed EasyPay success callback to Sub2API.

        Returns ``(accepted, detail)`` where ``accepted`` means Sub2API answered
        with its literal ``success`` body (it only does that after verifying the
        signature, confirming the order upstream via ``api.php?act=order``, and
        fulfilling it).
        """
        payload = dict(params)
        payload.pop("sign", None)
        payload.pop("sign_type", None)
        easypay.sign_form(payload, pkey)
        body = urllib.parse.urlencode(payload).encode("utf-8")
        request = urllib.request.Request(
            notify_url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": f"sub2api-watchapay-bridge/{__version__}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                text = response.read(4096).decode("utf-8", "replace").strip()
                status = response.status
        except urllib.error.HTTPError as exc:
            text = exc.read(4096).decode("utf-8", "replace").strip()
            status = exc.code
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return False, f"transport error: {exc}"
        if status == 200 and text.lower().startswith("success"):
            return True, "success"
        return False, f"HTTP {status}: {text[:200]}"
