"""Minimal client for the 爱猹收 (WatchaPay) entitlement API.

Only the two product-runtime endpoints documented in
https://pay.watcha.cn/agent.md are used:

    POST /v1/entitlements/access    check entitlement / obtain purchase link
    POST /v1/entitlements/consume   atomically deduct quota

No admin (console) endpoint is ever called from here; the server API key is
scoped exclusively to these two runtime routes.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request

from . import __version__
from .config import Mode

log = logging.getLogger("bridge.watchapay")

RETRYABLE_STATUS = (429, 502, 503, 504)
ALLOWED_PURCHASE_SCHEMES = ("https://", "http://", "alipays://")


class WatchapayError(RuntimeError):
    def __init__(self, message: str, *, status: int = 0, code: str = "", trace_id: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.trace_id = trace_id


def _post_json(url: str, api_key: str, payload: dict, timeout: float) -> tuple[int, dict, dict[str, str]]:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"sub2api-watchapay-bridge/{__version__}",
        },
    )
    resp_headers: dict[str, str] = {}
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(1 << 20)
            status = response.status
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
    except urllib.error.HTTPError as exc:
        raw = exc.read(1 << 20)
        status = exc.code
        if exc.headers:
            resp_headers = {k.lower(): v for k, v in exc.headers.items()}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise WatchapayError(f"transport error: {exc}") from exc

    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WatchapayError(f"non-JSON response (HTTP {status})", status=status) from exc
    return status, data, resp_headers


def _retry_delay(headers: dict[str, str], attempt: int) -> float:
    raw = (headers.get("retry-after") or "").strip()
    if raw:
        try:
            val = float(raw)
            if 0 < val <= 30:
                return val
        except ValueError:
            pass
    return 1.0 + attempt


class Watchapay:
    def __init__(self, timeout: float = 12.0, sleep=time.sleep) -> None:
        self.timeout = timeout
        self._sleep = sleep

    def _call(self, mode: Mode, path: str, payload: dict) -> dict:
        url = f"{mode.api_base}{path}"
        last_error: WatchapayError | None = None
        for attempt in range(3):
            try:
                status, data, headers = _post_json(url, mode.api_key, payload, self.timeout)
            except WatchapayError as exc:
                last_error = exc
                self._sleep(1.0 + attempt)
                continue
            if status in RETRYABLE_STATUS and attempt < 2:
                last_error = WatchapayError(f"retryable HTTP {status}", status=status)
                self._sleep(_retry_delay(headers, attempt))
                continue
            if 200 <= status < 300:
                if not isinstance(data, dict):
                    raise WatchapayError("unexpected response shape", status=status)
                return data
            error = data.get("error") if isinstance(data, dict) else None
            code = str((error or {}).get("code", "")) if isinstance(error, dict) else ""
            message = str((error or {}).get("message", "")) if isinstance(error, dict) else ""
            trace_id = (
                str((data.get("trace_id") if isinstance(data, dict) else "") or headers.get("x-trace-id", ""))
            ).strip()
            detail = f"HTTP {status} {code or 'error'}: {message or 'no message'}".strip()
            if trace_id:
                detail = f"{detail} (trace_id={trace_id})"
            raise WatchapayError(detail, status=status, code=code, trace_id=trace_id)
        raise last_error or WatchapayError("request failed")

    def access(self, mode: Mode, user_id: str, entitlement_id: str = "") -> dict:
        ent_id = (entitlement_id or mode.entitlement_id).strip()
        if not ent_id:
            raise WatchapayError("missing entitlement_id")
        return self._call(
            mode,
            "/v1/entitlements/access",
            {"entitlement_id": ent_id, "user_id": user_id},
        )

    def consume(
        self,
        mode: Mode,
        user_id: str,
        amount: int,
        idempotency_key: str,
        entitlement_id: str = "",
    ) -> dict:
        ent_id = (entitlement_id or mode.entitlement_id).strip()
        if not ent_id:
            raise WatchapayError("missing entitlement_id")
        return self._call(
            mode,
            "/v1/entitlements/consume",
            {
                "entitlement_id": ent_id,
                "user_id": user_id,
                "amount": amount,
                "idempotency_key": idempotency_key,
            },
        )


# --- response helpers ----------------------------------------------------


def quota_remaining(access_response: dict) -> int | None:
    """Return the authoritative quota balance snapshot, or None when the
    entitlement is not a quota product."""
    if not isinstance(access_response, dict):
        return None
    entitlement = access_response.get("entitlement")
    if not isinstance(entitlement, dict):
        return None
    if str(entitlement.get("type", "")).lower() != "quota":
        return None
    remaining = entitlement.get("remaining")
    if isinstance(remaining, bool):
        return None
    if isinstance(remaining, (int, float)):
        return int(remaining)
    if isinstance(remaining, str):
        try:
            return int(float(remaining))
        except ValueError:
            return None
    return None


def is_allowed_purchase_url(url: str) -> bool:
    lower = (url or "").strip().lower()
    return any(lower.startswith(scheme) for scheme in ALLOWED_PURCHASE_SCHEMES)


def purchase_link(access_response: dict) -> tuple[str, str]:
    """Return validated (purchase_url, qr_code_url) from an access response."""
    if not isinstance(access_response, dict):
        return "", ""
    purchase = access_response.get("purchase")
    if not isinstance(purchase, dict):
        return "", ""
    url = str(purchase.get("url") or "").strip()
    qr = str(purchase.get("qr_code_url") or "").strip()
    if not is_allowed_purchase_url(url):
        return "", ""
    if qr and not (qr.lower().startswith("https://") or qr.lower().startswith("http://")):
        qr = ""
    return url, qr


def alipay_qr_payload(qr_code_url: str) -> str:
    """Derive a scannable Alipay QR payload from the platform QR image URL.

    ``qr_code_url`` points at ``https://mobilecodec.alipay.com/show.htm?code=XXX``,
    a 302 to a PNG whose content is exactly ``https://qr.alipay.com/XXX``.
    sub2api renders the QR client-side from a payload string, so returning the
    image URL would only produce a QR of an image link.
    """
    from urllib.parse import parse_qs, urlparse

    if not qr_code_url:
        return ""
    parsed = urlparse(qr_code_url)
    code = (parse_qs(parsed.query).get("code") or [""])[0].strip()
    if not code:
        return ""
    if not all(ch.isalnum() or ch in "-_" for ch in code):
        return ""
    return f"https://qr.alipay.com/{code}"
