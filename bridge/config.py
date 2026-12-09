"""Runtime configuration for the WatchaPay (爱猹收) -> Sub2API EasyPay bridge.

Supports two SKU layouts per environment (sandbox / live):

* Plan B (recommended, one single-tier quota SKU per fixed price tier):
      WP_LIVE_TIER_ENTITLEMENTS=1:ent_1:1,5:ent_5:5,10:ent_10:10,50:ent_50:50
  Each entry is ``<amount_cny>:<entitlement_id>[:<quota_units>]``.
  When ``quota_units`` is omitted for an integer CNY tier, it defaults to
  ``int(amount_cny)`` (1 point = 1 CNY).
* Legacy Plan A fallback (one multi-tier quota SKU shared across tiers):
      WP_LIVE_ENTITLEMENT=ent_xxx
      WP_LIVE_TIERS=1,5,10,50,100

Everything is loaded from environment variables. Secrets never appear in logs,
HTTP responses, or the order store.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

DEFAULT_TIERS_CNY = (1, 5, 10, 50, 100)
DEFAULT_SITE_NAME = "Sub2API"


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Tier:
    """One fixed recharge tier bound to a WatchaPay quota entitlement."""

    amount_cents: int
    entitlement_id: str
    quota_units: int

    def public(self) -> dict:
        return {
            "amount_cny": self.amount_cents / 100,
            "entitlement_id": self.entitlement_id,
            "quota_units": self.quota_units,
        }


@dataclass(frozen=True)
class Mode:
    """One WatchaPay environment (sandbox or live) bound to one EasyPay pid."""

    name: str
    pid: str
    pkey: str
    api_key: str
    api_base: str
    entitlement_id: str = ""
    tiers_cents: tuple[int, ...] = field(default_factory=tuple)
    tiers: tuple[Tier, ...] = field(default_factory=tuple)
    currency: str = "CNY"

    def __post_init__(self) -> None:
        if self.tiers:
            sorted_tiers = tuple(sorted(self.tiers, key=lambda t: t.amount_cents))
            cents = tuple(t.amount_cents for t in sorted_tiers)
            if len(set(cents)) != len(cents):
                raise ConfigError(f"mode {self.name}: duplicate tier amount")
            for t in sorted_tiers:
                if t.amount_cents <= 0:
                    raise ConfigError(f"mode {self.name}: tier amount must be positive")
                if not t.entitlement_id.strip():
                    raise ConfigError(f"mode {self.name}: tier missing entitlement_id")
                if t.quota_units <= 0:
                    raise ConfigError(f"mode {self.name}: tier quota_units must be positive")
            object.__setattr__(self, "tiers", sorted_tiers)
            object.__setattr__(self, "tiers_cents", cents)
            unique_ents = {t.entitlement_id for t in sorted_tiers}
            if not self.entitlement_id and len(unique_ents) == 1:
                object.__setattr__(self, "entitlement_id", next(iter(unique_ents)))
        elif self.tiers_cents and self.entitlement_id:
            built: list[Tier] = []
            for c in sorted(set(self.tiers_cents)):
                if c <= 0 or c % 100 != 0:
                    raise ConfigError(
                        f"mode {self.name}: legacy shared entitlement requires integer CNY tiers (got {c} cents)"
                    )
                built.append(Tier(amount_cents=c, entitlement_id=self.entitlement_id, quota_units=c // 100))
            object.__setattr__(self, "tiers", tuple(built))
            object.__setattr__(self, "tiers_cents", tuple(t.amount_cents for t in built))
        else:
            raise ConfigError(f"mode {self.name}: no tiers configured")

    def tier_for_cents(self, cents: int) -> Tier | None:
        for tier in self.tiers:
            if tier.amount_cents == cents:
                return tier
        return None

    def tier_by_entitlement(self, entitlement_id: str) -> list[Tier]:
        return [t for t in self.tiers if t.entitlement_id == entitlement_id]

    @property
    def plan_mode(self) -> str:
        unique = {t.entitlement_id for t in self.tiers}
        return "per_tier" if len(unique) == len(self.tiers) else "shared"

    def public(self) -> dict:
        return {
            "mode": self.name,
            "pid": self.pid,
            "api_base": self.api_base,
            "plan_mode": self.plan_mode,
            "entitlement_id": self.entitlement_id,
            "tiers": [t.public() for t in self.tiers],
            "tiers_cny": [t.amount_cents / 100 for t in self.tiers],
            "currency": self.currency,
        }


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def _env_float(name: str, default: float, *, positive: bool = False) -> float:
    raw = _env(name)
    if not raw:
        val = float(default)
    else:
        try:
            val = float(raw)
        except ValueError as exc:
            raise ConfigError(f"invalid {name}: {raw!r}") from exc
    if positive and val <= 0:
        raise ConfigError(f"{name} must be > 0 (got {val})")
    return val


def _parse_amount_cents(raw: str) -> int:
    text = (raw or "").strip()
    if not text or text.count(".") > 1 or not text.replace(".", "", 1).isdigit():
        raise ConfigError(f"invalid tier value: {raw!r}")
    whole, _, frac = text.partition(".")
    if len(frac) > 2:
        raise ConfigError(f"tier has more than 2 decimals: {raw!r}")
    cents = int(whole or "0") * 100 + int((frac or "").ljust(2, "0"))
    if cents <= 0:
        raise ConfigError(f"tier must be positive: {raw!r}")
    return cents


def _parse_tiers(raw: str) -> tuple[int, ...]:
    tiers: list[int] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        cents = _parse_amount_cents(part)
        if cents not in tiers:
            tiers.append(cents)
    return tuple(sorted(tiers))


def parse_tier_entitlements(raw: str) -> tuple[Tier, ...]:
    """Parse ``amount:entitlement_id[:quota_units],...`` into sorted Tier entries."""
    tiers: list[Tier] = []
    seen_cents: set[int] = set()
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        parts = [p.strip() for p in item.split(":")]
        if len(parts) not in (2, 3):
            raise ConfigError(
                f"invalid tier entitlement entry {item!r}: expected amount:entitlement_id[:quota_units]"
            )
        amount_raw, ent_id = parts[0], parts[1]
        if not ent_id:
            raise ConfigError(f"missing entitlement_id in {item!r}")
        cents = _parse_amount_cents(amount_raw)
        if cents in seen_cents:
            raise ConfigError(f"duplicate tier amount in {item!r}")
        if len(parts) == 3 and parts[2] != "":
            try:
                units = int(parts[2])
            except ValueError as exc:
                raise ConfigError(f"invalid quota_units in {item!r}") from exc
            if units <= 0:
                raise ConfigError(f"quota_units must be positive in {item!r}")
        else:
            if cents % 100 != 0:
                raise ConfigError(
                    f"fractional tier {amount_raw!r} must specify explicit quota_units (amount:entitlement_id:units)"
                )
            units = cents // 100
        seen_cents.add(cents)
        tiers.append(Tier(amount_cents=cents, entitlement_id=ent_id, quota_units=units))
    if not tiers:
        raise ConfigError("empty tier entitlement mapping")
    return tuple(sorted(tiers, key=lambda t: t.amount_cents))


@dataclass(frozen=True)
class AdminMailConfig:
    """Optional SMTP configuration for admin payment & orphan-quota notifications."""

    recipients: tuple[str, ...] = field(default_factory=tuple)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_from_name: str = DEFAULT_SITE_NAME
    smtp_tls_mode: str = "starttls"
    modes: tuple[str, ...] = ("live",)
    site_name: str = DEFAULT_SITE_NAME
    timeout: float = 12.0
    html_enabled: bool = True
    alert_orphan: bool = True
    max_attempts: int = 3
    timezone_offset_hours: float = 8.0
    timezone_label: str = "北京时间"

    @property
    def enabled(self) -> bool:
        return bool(self.recipients and self.smtp_host and (self.smtp_from or self.smtp_username))

    def allows_mode(self, mode_name: str) -> bool:
        return self.enabled and mode_name in self.modes

    def public(self) -> dict:
        return {
            "enabled": self.enabled,
            "recipient_count": len(self.recipients),
            "smtp_host": self.smtp_host if self.enabled else "",
            "smtp_port": self.smtp_port if self.enabled else 0,
            "smtp_tls_mode": self.smtp_tls_mode if self.enabled else "",
            "html_enabled": self.html_enabled if self.enabled else False,
            "alert_orphan": self.alert_orphan if self.enabled else False,
            "modes": list(self.modes),
        }


@dataclass(frozen=True)
class Settings:
    modes: dict[str, Mode]
    sub2_dsn: str
    sub2_notify_url: str
    sqlite_path: str
    work_interval: float
    order_ttl_hours: float
    http_timeout: float
    admin_token: str
    user_id_prefix: str
    admin_mail: AdminMailConfig = field(default_factory=AdminMailConfig)
    sub2_force_notify_url: bool = False
    sub2_expired_grace_minutes: float = 0.0

    def mode_by_pid(self, pid: str) -> Mode | None:
        for mode in self.modes.values():
            if mode.pid == pid:
                return mode
        return None


def _load_mode(name: str) -> Mode | None:
    up = name.upper()
    pid = _env(f"WP_{up}_PID")
    if not pid:
        return None
    pkey = _env(f"WP_{up}_PKEY")
    api_key = _env(f"WP_{up}_API_KEY")
    tier_map_raw = _env(f"WP_{up}_TIER_ENTITLEMENTS")
    entitlement = _env(f"WP_{up}_ENTITLEMENT")

    missing = [
        label
        for label, value in (
            ("PKEY", pkey),
            ("API_KEY", api_key),
        )
        if not value
    ]
    if not tier_map_raw and not entitlement:
        missing.append("TIER_ENTITLEMENTS or ENTITLEMENT")
    if missing:
        raise ConfigError(f"mode {name}: missing {', '.join(missing)}")

    api_base = _env(f"WP_{up}_API_BASE", "https://pay.watcha.cn").rstrip("/")
    currency = _env(f"WP_{up}_CURRENCY", "CNY").upper()

    if tier_map_raw:
        tiers = parse_tier_entitlements(tier_map_raw)
        return Mode(
            name=name,
            pid=pid,
            pkey=pkey,
            api_key=api_key,
            api_base=api_base,
            tiers=tiers,
            currency=currency,
        )

    raw_tiers = _env(f"WP_{up}_TIERS", ",".join(str(t) for t in DEFAULT_TIERS_CNY))
    return Mode(
        name=name,
        pid=pid,
        pkey=pkey,
        api_key=api_key,
        api_base=api_base,
        entitlement_id=entitlement,
        tiers_cents=_parse_tiers(raw_tiers),
        currency=currency,
    )


def _parse_csv(raw: str) -> tuple[str, ...]:
    items: list[str] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if part and part not in items:
            items.append(part)
    return tuple(items)


def _load_admin_mail(http_timeout: float) -> AdminMailConfig:
    recipients = _parse_csv(_env("ADMIN_NOTIFY_EMAIL"))
    smtp_host = _env("SMTP_HOST")
    smtp_port_raw = _env("SMTP_PORT", "587")
    try:
        smtp_port = int(smtp_port_raw)
    except ValueError:
        smtp_port = 587
    if smtp_port <= 0 or smtp_port > 65535:
        smtp_port = 587
    smtp_username = _env("SMTP_USERNAME")
    smtp_password = os.getenv("SMTP_PASSWORD") or ""
    smtp_from = _env("SMTP_FROM") or smtp_username
    site_name = _env("SITE_NAME", DEFAULT_SITE_NAME) or DEFAULT_SITE_NAME
    smtp_from_name = _env("SMTP_FROM_NAME") or site_name
    tls_raw = _env("SMTP_TLS_MODE").lower()
    if tls_raw in ("starttls", "ssl", "none"):
        smtp_tls_mode = tls_raw
    else:
        smtp_tls_mode = "ssl" if smtp_port == 465 else "starttls"
    modes = tuple(m.lower() for m in _parse_csv(_env("ADMIN_NOTIFY_MODES", "live"))) or ("live",)

    try:
        max_attempts = max(1, min(10, int(_env("SMTP_MAX_ATTEMPTS", "3") or "3")))
    except ValueError:
        max_attempts = 3

    try:
        tz_offset = float(_env("MAIL_TIMEZONE_OFFSET", "8") or "8")
        if tz_offset < -12 or tz_offset > 14:
            tz_offset = 8.0
    except ValueError:
        tz_offset = 8.0

    default_tz_label = "北京时间" if tz_offset == 8.0 else f"UTC{tz_offset:+g}"
    tz_label = _env("MAIL_TIMEZONE_LABEL", default_tz_label) or default_tz_label

    return AdminMailConfig(
        recipients=recipients,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_username=smtp_username,
        smtp_password=smtp_password,
        smtp_from=smtp_from,
        smtp_from_name=smtp_from_name,
        smtp_tls_mode=smtp_tls_mode,
        modes=modes,
        site_name=site_name,
        timeout=http_timeout,
        html_enabled=_env_bool("SMTP_HTML", True),
        alert_orphan=_env_bool("ADMIN_ALERT_ORPHAN", True),
        max_attempts=max_attempts,
        timezone_offset_hours=tz_offset,
        timezone_label=tz_label,
    )


def load_settings() -> Settings:
    modes: dict[str, Mode] = {}
    for name in ("sandbox", "live"):
        mode = _load_mode(name)
        if mode is not None:
            modes[name] = mode
    if not modes:
        raise ConfigError("no payment mode configured (need WP_SANDBOX_PID or WP_LIVE_PID)")

    pids = [m.pid for m in modes.values()]
    if len(set(pids)) != len(pids):
        raise ConfigError("duplicate pid across modes")

    sub2_expired_grace_minutes = _env_float("SUB2_EXPIRED_GRACE_MINUTES", 0.0)
    http_timeout = _env_float("HTTP_TIMEOUT_SECONDS", 12.0, positive=True)
    work_interval = _env_float("WORK_INTERVAL_SECONDS", 8.0, positive=True)
    order_ttl_hours = _env_float("ORDER_TTL_HOURS", 24.0, positive=True)

    settings = Settings(
        modes=modes,
        sub2_dsn=_env("SUB2_DSN"),
        sub2_notify_url=_env("SUB2_NOTIFY_URL", "http://sub2api:8080/api/v1/payment/webhook/easypay"),
        sqlite_path=_env("BRIDGE_DATABASE", "/data/bridge.sqlite3"),
        work_interval=work_interval,
        order_ttl_hours=order_ttl_hours,
        http_timeout=http_timeout,
        admin_token=_env("ADMIN_TOKEN"),
        user_id_prefix=_env("USER_ID_PREFIX", "sub2"),
        admin_mail=_load_admin_mail(http_timeout),
        sub2_force_notify_url=_env_bool("SUB2_FORCE_NOTIFY_URL", False),
        sub2_expired_grace_minutes=sub2_expired_grace_minutes,
    )
    if not settings.sub2_dsn:
        raise ConfigError("SUB2_DSN is required (read-only lookup of sub2 payment orders)")
    return settings


def dumps_public(settings: Settings) -> str:
    return json.dumps(
        {
            "modes": {name: mode.public() for name, mode in settings.modes.items()},
            "sub2_notify_url": settings.sub2_notify_url,
            "sub2_force_notify_url": settings.sub2_force_notify_url,
            "sub2_expired_grace_minutes": settings.sub2_expired_grace_minutes,
            "work_interval_seconds": settings.work_interval,
            "order_ttl_hours": settings.order_ttl_hours,
            "user_id_prefix": settings.user_id_prefix,
            "admin_notify": settings.admin_mail.public(),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
