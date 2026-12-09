"""EasyPay (彩虹易支付) compatible signing helpers.

The signature algorithm matches sub2api's ``internal/payment/provider/easypay.go``:
sorted ``k=v`` pairs joined by ``&``, empty values dropped, merchant key
appended, MD5 hex lower-case.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Iterable, Mapping, MutableMapping

SIGN_EXCLUDED = frozenset({"sign", "sign_type"})
SIGN_TYPE_MD5 = "MD5"
TRADE_STATUS_SUCCESS = "TRADE_SUCCESS"
TRADE_STATUS_WAIT = "WAIT_BUYER_PAY"


def _signable_items(params: Mapping[str, str]) -> Iterable[tuple[str, str]]:
    for key in sorted(params):
        if key in SIGN_EXCLUDED:
            continue
        value = params[key]
        if value is None:
            continue
        value = str(value)
        if value == "":
            continue
        yield key, value


def sign(params: Mapping[str, str], pkey: str) -> str:
    base = "&".join(f"{k}={v}" for k, v in _signable_items(params))
    return hashlib.md5((base + pkey).encode("utf-8")).hexdigest()


def verify(params: Mapping[str, str], pkey: str) -> bool:
    supplied = (params.get("sign") or "").strip().lower()
    if not supplied or not pkey:
        return False
    expected = sign(params, pkey)
    return hmac.compare_digest(expected, supplied)


def sign_form(params: MutableMapping[str, str], pkey: str) -> MutableMapping[str, str]:
    params.pop("sign", None)
    params["sign"] = sign(params, pkey)
    params["sign_type"] = SIGN_TYPE_MD5
    return params
