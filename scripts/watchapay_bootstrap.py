#!/usr/bin/env python3
"""WatchaPay (爱猹收) temporary Agent credential auto-provisioning helper.

Implements the official console endpoints documented in
https://pay.watcha.cn/agent.md so operators or AI agents can bootstrap
Plan B fixed-tier Quota SKUs, sync ``application_url``, mint a runtime Server
API Key directly into ``.env`` (never echoed to stdout), and collect Alipay
configuration links without manual copy-paste of ``ent_*`` IDs.

Security rules:
- The temporary Agent credential is read from ``WATCHAPAY_AGENT_TOKEN`` or an
  interactive hidden prompt (``getpass``), held strictly in memory, NEVER
  written to ``.env`` or disk, and NEVER printed to logs/stdout.
- The minted runtime Server API Key is written silently into ``.env``
  (chmod 600) and never echoed to stdout.
- Activating the ``live`` environment requires explicit ``--activate-live``.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_API_BASE = "https://pay.watcha.cn"
DEFAULT_TIERS = "1,5,10,50,100"
PLACEHOLDER_PREFIXES = ("", "CHANGE_ME", "wp_test_CHANGE_ME", "wp_live_CHANGE_ME")


class ConsoleError(RuntimeError):
    def __init__(self, message: str, *, status: int = 0, code: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class WatchapayConsoleClient:
    """Minimal stdlib client for WatchaPay ``/api/console/v1/*`` Agent APIs."""

    def __init__(self, agent_token: str, api_base: str = DEFAULT_API_BASE, timeout: float = 20.0) -> None:
        self._token = agent_token.strip()
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.api_base}{path}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
            "User-Agent": "sub2api-watchapay-bridge-bootstrap/2.0.3",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(1 << 20)
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read(1 << 20)
            status = exc.code
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ConsoleError(f"network error calling {path}: {exc}") from exc

        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConsoleError(f"non-JSON response from {path} (HTTP {status})", status=status) from exc

        if 200 <= status < 300:
            return data if isinstance(data, dict) else {"data": data}

        err = data.get("error") if isinstance(data, dict) else None
        code = str((err or {}).get("code") or "") if isinstance(err, dict) else ""
        msg = str((err or {}).get("message") or "") if isinstance(err, dict) else ""
        raise ConsoleError(f"HTTP {status} {code or 'error'}: {msg or 'request failed'}", status=status, code=code)

    def integration_overview(self) -> dict[str, Any]:
        return self.request("GET", "/api/console/v1/integration-overview")

    def create_application(self, name: str, *, description: str = "", application_url: str = "") -> dict[str, Any]:
        body: dict[str, Any] = {"name": name}
        if description:
            body["description"] = description
        if application_url:
            body["application_url"] = application_url
        return self.request("POST", "/api/console/v1/applications", body)

    def get_application(self, app_id: str) -> dict[str, Any]:
        return self.request("GET", f"/api/console/v1/applications/{urllib.parse.quote(app_id, safe='')}")

    def set_application_url(self, app_id: str, application_url: str) -> dict[str, Any]:
        return self.request(
            "PATCH",
            f"/api/console/v1/applications/{urllib.parse.quote(app_id, safe='')}/application-url",
            {"application_url": application_url},
        )

    def get_activation(self, app_id: str) -> dict[str, Any]:
        return self.request("GET", f"/api/console/v1/applications/{urllib.parse.quote(app_id, safe='')}/activation")

    def activate_live(self, app_id: str) -> dict[str, Any]:
        return self.request("POST", f"/api/console/v1/applications/{urllib.parse.quote(app_id, safe='')}/activation")

    def list_skus(self, app_id: str, environment: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            qs = urllib.parse.urlencode({"environment": environment, "page": page, "page_size": 100})
            resp = self.request("GET", f"/api/console/v1/applications/{urllib.parse.quote(app_id, safe='')}/skus?{qs}")
            batch = resp.get("items") or []
            if not isinstance(batch, list):
                break
            items.extend(x for x in batch if isinstance(x, dict))
            total = int(resp.get("total") or len(items))
            if len(items) >= total or not batch:
                break
            page += 1
        return items

    def create_sku(self, app_id: str, name: str, environment: str) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/api/console/v1/applications/{urllib.parse.quote(app_id, safe='')}/skus",
            {"name": name, "environment": environment},
        )

    def sku_state(self, app_id: str, sku_id: str, environment: str) -> dict[str, Any]:
        suffix = "sandbox-state" if environment == "sandbox" else "alipay-state"
        return self.request(
            "GET",
            f"/api/console/v1/applications/{urllib.parse.quote(app_id, safe='')}"
            f"/skus/{urllib.parse.quote(sku_id, safe='')}/{suffix}",
        )

    def configuration_link(
        self,
        app_id: str,
        sku_id: str,
        environment: str,
        *,
        billing_mode: str = "quantity",
        quota_unit: str = "point",
        already_configuring: bool = False,
    ) -> dict[str, Any]:
        suffix = "sandbox-configuration-links" if environment == "sandbox" else "alipay-configuration-links"
        body: dict[str, Any] = {} if already_configuring else {"billing_mode": billing_mode, "quota_unit": quota_unit}
        return self.request(
            "POST",
            f"/api/console/v1/applications/{urllib.parse.quote(app_id, safe='')}"
            f"/skus/{urllib.parse.quote(sku_id, safe='')}/{suffix}",
            body,
        )

    def create_api_key(self, app_id: str, name: str, environment: str) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/api/console/v1/applications/{urllib.parse.quote(app_id, safe='')}/api-keys",
            {"name": name, "environment": environment},
        )


def parse_tiers(raw: str) -> list[int]:
    tiers: list[int] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        val = int(part)
        if val <= 0:
            raise ValueError(f"tier must be positive integer CNY: {part!r}")
        if val not in tiers:
            tiers.append(val)
    if not tiers:
        raise ValueError("at least one tier is required")
    return sorted(tiers)


def default_sku_name(amount_cny: int, prefix: str = "余额充值") -> str:
    return f"{prefix} ¥{amount_cny}"


def _extract_amount_from_sku(sku: dict[str, Any], state: dict[str, Any] | None = None) -> int | None:
    if state and isinstance(state.get("charging_options"), list) and len(state["charging_options"]) == 1:
        price_raw = str(state["charging_options"][0].get("price") or "").strip()
        try:
            fval = float(price_raw)
            if fval > 0 and fval.is_integer():
                return int(fval)
        except ValueError:
            pass
    name = str(sku.get("name") or "")
    m = re.search(r"(?:¥|￥|\b)(\d+)(?:\s*元|\b)", name)
    if m:
        return int(m.group(1))
    return None


def _is_placeholder(val: str) -> bool:
    s = (val or "").strip()
    return not s or any(s.startswith(p) for p in PLACEHOLDER_PREFIXES if p)


def read_env_map(env_path: pathlib.Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not env_path.exists():
        return result
    for line in env_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        result[k.strip()] = v.strip().strip('"').strip("'")
    return result


def upsert_env_values(env_path: pathlib.Path, updates: dict[str, str]) -> None:
    """Safely update key=value entries in ``.env`` preserving comments and chmod 600."""
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    remaining = dict(updates)
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                new_lines.append(f"{key}={remaining.pop(key)}")
                continue
        new_lines.append(line)
    if remaining:
        if new_lines and new_lines[-1].strip():
            new_lines.append("")
        for k, v in remaining.items():
            new_lines.append(f"{k}={v}")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = env_path.with_name(env_path.name + ".tmp")
    tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(env_path)


def bootstrap(
    client: WatchapayConsoleClient,
    *,
    environment: str,
    tiers: list[int],
    app_id: str = "",
    app_name: str = "Sub2API 余额充值",
    app_url: str = "",
    sku_prefix: str = "余额充值",
    quota_unit: str = "point",
    env_file: pathlib.Path | None = None,
    sync_only: bool = False,
    activate_live: bool = False,
    mint_api_key: bool = True,
) -> dict[str, Any]:
    """Run idempotent WatchaPay Plan B provisioning and return a sanitized summary."""
    if environment not in ("sandbox", "live"):
        raise ValueError("environment must be 'sandbox' or 'live'")

    # 1. Locate or create application
    overview = client.integration_overview()
    apps = [a for a in (overview.get("applications") or []) if isinstance(a, dict)]
    selected_app: dict[str, Any] | None = None
    if app_id:
        selected_app = next((a for a in apps if a.get("id") == app_id), None)
        if selected_app is None:
            selected_app = client.get_application(app_id)
    else:
        selected_app = next((a for a in apps if a.get("name") == app_name), None)
        if selected_app is None and len(apps) == 1:
            selected_app = apps[0]

    created_app = False
    if selected_app is None:
        if sync_only:
            raise ConsoleError(f"no WatchaPay application found matching {app_name!r} (run without --sync-only to create)")
        selected_app = client.create_application(app_name, application_url=app_url)
        created_app = True

    resolved_app_id = str(selected_app["id"])

    # 2. Optional public application_url sync (helps prevent Alipay live transaction limits)
    url_synced = False
    if app_url and app_url.startswith(("http://", "https://")) and not sync_only:
        try:
            app_detail = client.get_application(resolved_app_id)
            if (app_detail.get("application_url") or "").strip() != app_url.strip():
                client.set_application_url(resolved_app_id, app_url.strip())
                url_synced = True
        except ConsoleError:
            pass

    # 3. Live activation check (never bypasses Owner confirmation!)
    activation_state = "not_applicable"
    if environment == "live":
        act = client.get_activation(resolved_app_id)
        activation_state = str(act.get("state") or "unknown")
        if activation_state == "ready":
            if activate_live:
                act2 = client.activate_live(resolved_app_id)
                activation_state = str(act2.get("state") or activation_state)
            else:
                return {
                    "application_id": resolved_app_id,
                    "application_name": selected_app.get("name") or app_name,
                    "created_app": created_app,
                    "environment": environment,
                    "activation_state": activation_state,
                    "needs_live_activation": True,
                    "console_url": f"{client.api_base}/console/applications/{resolved_app_id}/skus",
                    "tiers": [],
                    "api_key_written": False,
                    "tier_entitlements": "",
                }
        elif activation_state == "suspended":
            raise ConsoleError(f"live environment is suspended: {act.get('message') or 'contact platform admin'}")

    # 4. Discover existing SKUs & create missing Plan B per-tier SKUs
    existing_skus = client.list_skus(resolved_app_id, environment)
    by_amount: dict[int, dict[str, Any]] = {}
    for sku in existing_skus:
        amt = _extract_amount_from_sku(sku)
        if amt is not None and amt not in by_amount:
            by_amount[amt] = sku

    tier_reports: list[dict[str, Any]] = []
    entitlement_entries: list[str] = []

    for amount in tiers:
        sku = by_amount.get(amount)
        created_sku = False
        if sku is None:
            if sync_only:
                tier_reports.append({"amount_cny": amount, "status": "missing", "action_url": ""})
                continue
            sku = client.create_sku(resolved_app_id, default_sku_name(amount, sku_prefix), environment)
            created_sku = True

        sku_id = str(sku["id"])
        ent_id = str((sku.get("entitlement") or {}).get("id") or "")
        state = client.sku_state(resolved_app_id, sku_id, environment)
        status = str(state.get("status") or "unknown")
        action_url = ""
        console_sku_url = f"{client.api_base}/console/applications/{resolved_app_id}/skus/{sku_id}?action=configure"

        if status != "active" and not sync_only:
            try:
                link_resp = client.configuration_link(
                    resolved_app_id,
                    sku_id,
                    environment,
                    billing_mode="quantity",
                    quota_unit=quota_unit,
                    already_configuring=(status == "configuring"),
                )
                action = link_resp.get("action") if isinstance(link_resp.get("action"), dict) else {}
                action_url = str(action.get("url") or "")
                new_state = link_resp.get("state") if isinstance(link_resp.get("state"), dict) else {}
                if new_state.get("status"):
                    status = str(new_state["status"])
            except ConsoleError:
                action_url = console_sku_url

        units = 1 if quota_unit == "count" else amount
        if ent_id:
            entitlement_entries.append(f"{amount}:{ent_id}:{units}")

        tier_reports.append(
            {
                "amount_cny": amount,
                "sku_id": sku_id,
                "entitlement_id": ent_id,
                "quota_units": units,
                "status": status,
                "created": created_sku,
                "action_url": action_url or ("" if status == "active" else console_sku_url),
                "console_url": console_sku_url,
            }
        )

    tier_entitlements_str = ",".join(entitlement_entries)

    # 5. Silently mint runtime Server API Key & write mapping into .env if requested
    api_key_written = False
    if env_file is not None:
        up = environment.upper()
        cur_env = read_env_map(env_file)
        updates: dict[str, str] = {}
        if tier_entitlements_str:
            updates[f"WP_{up}_TIER_ENTITLEMENTS"] = tier_entitlements_str
        updates[f"WP_{up}_API_BASE"] = client.api_base

        cur_key = cur_env.get(f"WP_{up}_API_KEY", "")
        if mint_api_key and not sync_only and _is_placeholder(cur_key):
            key_resp = client.create_api_key(
                resolved_app_id,
                f"sub2api-watchapay-bridge-{environment}",
                environment,
            )
            token = str((key_resp.get("api_key") or {}).get("token") or "").strip()
            if token:
                updates[f"WP_{up}_API_KEY"] = token
                api_key_written = True

        if updates:
            upsert_env_values(env_file, updates)

    all_active = bool(tier_reports) and all(t["status"] == "active" for t in tier_reports)
    return {
        "application_id": resolved_app_id,
        "application_name": selected_app.get("name") or app_name,
        "created_app": created_app,
        "url_synced": url_synced,
        "environment": environment,
        "activation_state": activation_state,
        "needs_live_activation": False,
        "all_active": all_active,
        "api_key_written": api_key_written,
        "tier_entitlements": tier_entitlements_str,
        "tiers": tier_reports,
    }


def _print_human_report(report: dict[str, Any]) -> None:
    print(f"应用: {report['application_name']} ({report['application_id']})  环境: {report['environment']}")
    if report.get("needs_live_activation"):
        print("\n[需要确认] 正式环境尚未开通（state=ready）。")
        print("请确认了解正式收款规则后，追加 --activate-live 参数重新运行，或在控制台手动开通：")
        print(f"  {report['console_url']}")
        return

    if report.get("api_key_written"):
        print("✓ 已自动生成运行时 Server API Key 并静默写入 .env（绝不回显明文）")
    if report.get("tier_entitlements"):
        print(f"✓ 已生成/同步档位映射: {report['tier_entitlements']}")

    print("\n档位商品状态：")
    pending_links = []
    for t in report.get("tiers", []):
        mark = "✓" if t["status"] == "active" else "⏳"
        print(
            f"  {mark} ¥{t['amount_cny']:<4}  status={t['status']:<16}  "
            f"sku={t.get('sku_id', '-')}  ent={t.get('entitlement_id', '-')}"
        )
        if t["status"] != "active" and t.get("action_url"):
            pending_links.append((t["amount_cny"], t["action_url"]))

    if pending_links:
        print("\n待完成配置（请在浏览器中打开以下链接完成档位定价/支付宝签约，随后用 --sync-only 复查）：")
        for amt, url in pending_links:
            print(f"  ¥{amt}: {url}")
    elif report.get("all_active"):
        print("\n✓ 所有档位均已处于 active 可售状态！")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Bootstrap WatchaPay (爱猹收) Plan B SKUs and runtime API Key using a temporary Agent credential."
    )
    parser.add_argument("--env", choices=("sandbox", "live"), default="sandbox", help="Target WatchaPay environment")
    parser.add_argument("--tiers", default=DEFAULT_TIERS, help=f"Comma-separated integer CNY tiers (default: {DEFAULT_TIERS})")
    parser.add_argument("--app-id", default="", help="Existing WatchaPay application ID (optional)")
    parser.add_argument("--app-name", default="Sub2API 余额充值", help="Application name to find or create")
    parser.add_argument("--app-url", default="", help="Public HTTPS URL of your Sub2API site")
    parser.add_argument("--sku-prefix", default="余额充值", help="SKU title prefix (default: 余额充值)")
    parser.add_argument("--quota-unit", choices=("point", "count"), default="point", help="WatchaPay quota_unit")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help=f"WatchaPay API base (default: {DEFAULT_API_BASE})")
    parser.add_argument("--env-file", type=pathlib.Path, default=None, help="Path to bridge .env to update silently")
    parser.add_argument("--sync-only", action="store_true", help="Only inspect states & sync .env without creating resources")
    parser.add_argument("--activate-live", action="store_true", help="Confirm activating live environment if state=ready")
    parser.add_argument("--no-api-key", action="store_true", help="Do not mint a new runtime Server API Key")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON summary (no secrets)")
    args = parser.parse_args(argv)

    token = (os.getenv("WATCHAPAY_AGENT_TOKEN") or "").strip()
    if not token:
        print(f"请先到 {args.api_base.rstrip('/')}/console/account 创建临时 Agent 凭证。", file=sys.stderr)
        token = getpass.getpass("粘贴临时 Agent 凭证（输入不回显，用完即丢，绝不落盘）: ").strip()
    if not token:
        print("Error: missing WatchaPay Agent token", file=sys.stderr)
        return 2

    try:
        tiers = parse_tiers(args.tiers)
        client = WatchapayConsoleClient(token, api_base=args.api_base)
        report = bootstrap(
            client,
            environment=args.env,
            tiers=tiers,
            app_id=args.app_id,
            app_name=args.app_name,
            app_url=args.app_url,
            sku_prefix=args.sku_prefix,
            quota_unit=args.quota_unit,
            env_file=args.env_file,
            sync_only=args.sync_only,
            activate_live=args.activate_live,
            mint_api_key=not args.no_api_key,
        )
    except (ValueError, ConsoleError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
