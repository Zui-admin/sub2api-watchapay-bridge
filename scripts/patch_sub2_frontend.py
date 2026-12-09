#!/usr/bin/env python3
"""Optional Sub2API frontend patch: fixed-tier balance recharge UI.

Applies cleanly and idempotently to built Vite assets in ``<assets_dir>``:
1. ``PaymentView-*.js``:
   - Replace preset quick-amount tiers with your configured WatchaPay tiers
     (e.g. ``--tiers 1,5,10,50,100`` or auto-fetched via ``--from-bridge``).
   - Prefix each tier button with ``¥`` (configurable via ``--currency-symbol``)
     and use a balanced auto-fit responsive grid.
   - Optionally hide the custom-amount input so buyers can only choose valid
     fixed tiers (enabled by default; pass ``--keep-custom-amount`` to keep).
   - Optionally hide the "订阅" tab and block ``?tab=subscription`` switching
     (enabled by default; pass ``--keep-subscription-tab`` to keep).
2. ``zh-CN`` locale chunk (matched by ``quickAmounts:"快捷金额"``):
   - Optionally update titles to "余额充值" / "选择充值档位".

Example:
    python3 scripts/patch_sub2_frontend.py /path/to/sub2api/assets \
        --tiers 1,5,10,50,100 --backup
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import shutil
import sys
import urllib.request

DEFAULT_TIERS = "1,5,10,50,100"
ORIG_TIERS_RE = re.compile(r"\[10,20,50,100,200,500,1e3,2e3,5e3\]")
PATCHED_MARKER_RE = re.compile(r"/\*wp-tiers\*/\[[0-9.,]+\]")


def format_tiers_js(tiers: list[float]) -> str:
    formatted: list[str] = []
    for val in tiers:
        if val <= 0:
            raise ValueError(f"tier must be positive: {val}")
        if float(val).is_integer():
            formatted.append(str(int(val)))
        else:
            formatted.append(f"{val:.2f}".rstrip("0").rstrip("."))
    if not formatted:
        raise ValueError("at least one tier is required")
    return "/*wp-tiers*/[" + ",".join(formatted) + "]"


def parse_tiers_arg(raw: str) -> list[float]:
    values: list[float] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        val = float(item)
        if val not in values:
            values.append(val)
    return sorted(values)


def fetch_tiers_from_bridge(bridge_url: str, mode: str) -> list[float]:
    url = bridge_url.rstrip("/")
    if not url.endswith("/tiers"):
        url += "/tiers"
    with urllib.request.urlopen(url, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    modes = data.get("modes") or {}
    if mode not in modes:
        raise RuntimeError(f"mode {mode!r} not found in {url}; available={sorted(modes)}")
    arr = modes[mode].get("tiers_cny") or []
    if not arr:
        raise RuntimeError(f"no tiers configured for mode {mode!r}")
    return sorted(float(x) for x in arr)


def patch_payment_view(
    text: str,
    *,
    tiers: list[float],
    currency_symbol: str = "¥",
    hide_custom_amount: bool = True,
    hide_subscription_tab: bool = True,
) -> tuple[str, list[str]]:
    notes: list[str] = []
    tiers_js = format_tiers_js(tiers)

    # 1. Replace preset tier arrays (supports both initial patch & re-patching to new tiers)
    if ORIG_TIERS_RE.search(text):
        text, n = ORIG_TIERS_RE.subn(tiers_js, text)
        notes.append(f"tiers_array={n}")
    elif PATCHED_MARKER_RE.search(text):
        text, n = PATCHED_MARKER_RE.subn(tiers_js, text)
        notes.append(f"tiers_array=updated({n})")
    elif tiers_js in text:
        notes.append("tiers_array=already")
    else:
        raise RuntimeError("PaymentView preset tiers array pattern not found (Sub2API frontend version may differ)")

    # 2. Prefix tier button text with currency symbol
    if currency_symbol:
        btn_re = re.compile(
            r'(e\("span",[A-Za-z0-9_$]+,)(a\([A-Za-z0-9_$]+\))(,1\)(?=,[A-Za-z0-9_$]+\.value\?\(s\(\),l\("span",\{key:1))'
        )
        prefixed_token = f'"{currency_symbol}"+a('
        if btn_re.search(text):
            text, n = btn_re.subn(rf'\1"{currency_symbol}"+\2\3', text, count=1)
            notes.append(f"currency_prefix={n}")
        elif prefixed_token in text:
            notes.append("currency_prefix=already")
        else:
            raise RuntimeError("PaymentView tier button text pattern not found")

    # 3. Balanced responsive grid
    old_grid = '{class:"grid grid-cols-3 gap-x-4 gap-y-4 pt-2"}'
    new_grid = '{class:"grid gap-x-4 gap-y-4 pt-2",style:"grid-template-columns:repeat(auto-fit,minmax(110px,1fr))"}'
    if old_grid in text:
        text = text.replace(old_grid, new_grid, 1)
        notes.append("tier_grid=1")
    elif new_grid in text:
        notes.append("tier_grid=already")
    else:
        notes.append("tier_grid=skipped")

    # 4. Hide custom amount input block inside AmountInput
    if hide_custom_amount:
        custom_re = re.compile(
            r'e\("div",null,\[e\("label",[A-Za-z0-9_$]+,a\(o\([A-Za-z0-9_$]+\)\("payment\.customAmount"\)\),1\),'
            r'e\("div",[A-Za-z0-9_$]+,\[.*?e\("input",\{type:"text",inputmode:"decimal",[^\}]*?\},null,40,[A-Za-z0-9_$]+\)\]\)\]\)'
        )
        if custom_re.search(text):
            v_match = re.search(r':([A-Za-z0-9_$]+)\("",!0\)\],10,', text)
            v_fn = v_match.group(1) if v_match else "v"
            text, n = custom_re.subn(f'{v_fn}("",!0)', text, count=1)
            notes.append(f"hide_custom_amount={n}")
        elif '"payment.customAmount"' not in text:
            notes.append("hide_custom_amount=already")
        else:
            raise RuntimeError("PaymentView customAmount block pattern not found")
    else:
        notes.append("hide_custom_amount=disabled")

    # 5 & 6. Hide subscription tab & block ?tab=subscription
    if hide_subscription_tab:
        sub_tab_re = re.compile(
            r'[A-Za-z0-9_$]+\.value&&[A-Za-z0-9_$]+\.push\(\{key:"subscription",label:[A-Za-z0-9_$]+\("payment\.tabSubscribe"\)\}\),'
        )
        if sub_tab_re.search(text):
            text, n = sub_tab_re.subn("", text, count=1)
            notes.append(f"hide_sub_tab={n}")
        elif '"payment.tabSubscribe"' not in text:
            notes.append("hide_sub_tab=already")
        else:
            raise RuntimeError("PaymentView subscription tab pattern not found")

        qtab_re = re.compile(r'(?<!\!1&&)([A-Za-z0-9_$]+\.query\.tab==="subscription"&&[A-Za-z0-9_$]+\.value)')
        if qtab_re.search(text):
            text, n = qtab_re.subn(r"!1&&\1", text, count=1)
            notes.append(f"guard_query_tab={n}")
        elif "!1&&" in text and '.query.tab==="subscription"' in text:
            notes.append("guard_query_tab=already")
    else:
        notes.append("hide_sub_tab=disabled")

    return text, notes


def patch_zh_locale(text: str, *, hide_subscription_tab: bool = True) -> tuple[str, list[str]]:
    replacements = [
        ('quickAmounts:"快捷金额"', 'quickAmounts:"选择充值档位"'),
    ]
    if hide_subscription_tab:
        replacements = [
            ('buySubscription:"充值/订阅"', 'buySubscription:"余额充值"'),
            (
                'purchase:{title:"充值/订阅",description:"通过内嵌页面完成充值/订阅"',
                'purchase:{title:"余额充值",description:"选择固定档位完成余额充值"',
            ),
            ('payment:{title:"充值/订阅"', 'payment:{title:"余额充值"'),
            *replacements,
        ]
    notes: list[str] = []
    for old, new in replacements:
        if old in text:
            text = text.replace(old, new)
            notes.append(f"zh:{old.split(':')[0]}=1")
        elif new in text:
            notes.append(f"zh:{old.split(':')[0]}=already")
    return text, notes


def run(
    assets_dir: pathlib.Path,
    *,
    tiers: list[float],
    currency_symbol: str = "¥",
    hide_custom_amount: bool = True,
    hide_subscription_tab: bool = True,
    backup: bool = False,
    dry_run: bool = False,
) -> None:
    pv_files = [
        p
        for p in sorted(assets_dir.glob("PaymentView-*.js"))
        if not re.search(r"\.(v\d+|orig)\.js(\.bak)?$", p.name)
    ]
    if not pv_files:
        raise SystemExit(f"No PaymentView-*.js found in {assets_dir}")

    for p in pv_files:
        orig = p.read_text(encoding="utf-8")
        patched, notes = patch_payment_view(
            orig,
            tiers=tiers,
            currency_symbol=currency_symbol,
            hide_custom_amount=hide_custom_amount,
            hide_subscription_tab=hide_subscription_tab,
        )
        changed = patched != orig
        if changed and not dry_run:
            if backup:
                bak = p.with_name(p.name + ".orig.bak")
                if not bak.exists():
                    shutil.copy2(p, bak)
            tmp = p.with_suffix(".js.tmp")
            tmp.write_text(patched, encoding="utf-8")
            tmp.replace(p)
        prefix = "[DRY-RUN] " if dry_run else ""
        print(f"{prefix}PaymentView {p.name}: {', '.join(notes)} (changed={changed})")

    zh_count = 0
    for p in sorted(assets_dir.glob("*.js")):
        if re.search(r"\.(v\d+|orig)\.js(\.bak)?$", p.name):
            continue
        orig = p.read_text(encoding="utf-8", errors="ignore")
        if 'quickAmounts:"快捷金额"' in orig or 'quickAmounts:"选择充值档位"' in orig:
            patched, notes = patch_zh_locale(orig, hide_subscription_tab=hide_subscription_tab)
            changed = patched != orig
            if changed and not dry_run:
                if backup:
                    bak = p.with_name(p.name + ".orig.bak")
                    if not bak.exists():
                        shutil.copy2(p, bak)
                tmp = p.with_suffix(".js.tmp")
                tmp.write_text(patched, encoding="utf-8")
                tmp.replace(p)
            prefix = "[DRY-RUN] " if dry_run else ""
            print(f"{prefix}Locale {p.name}: {', '.join(notes)} (changed={changed})")
            zh_count += 1
    if zh_count == 0:
        print("Locale: no zh-CN chunk matched (skipped)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Patch Sub2API frontend PaymentView for fixed WatchaPay tiers.")
    parser.add_argument("assets_dir", type=pathlib.Path, help="Path to Sub2API built Vite assets directory")
    parser.add_argument("--tiers", default=DEFAULT_TIERS, help=f"Comma-separated CNY tiers (default: {DEFAULT_TIERS})")
    parser.add_argument(
        "--from-bridge",
        default="",
        help="Auto-fetch tiers from bridge /tiers URL (e.g. http://127.0.0.1:8080/tiers)",
    )
    parser.add_argument("--mode", default="live", help="Bridge mode to read when --from-bridge is used (default: live)")
    parser.add_argument("--currency-symbol", default="¥", help="Prefix symbol for tier buttons (default: ¥)")
    parser.add_argument("--keep-custom-amount", action="store_true", help="Keep the custom amount input box")
    parser.add_argument("--keep-subscription-tab", action="store_true", help="Keep the subscription tab")
    parser.add_argument("--backup", action="store_true", help="Save .orig.bak once before modifying files")
    parser.add_argument("--dry-run", action="store_true", help="Preview patch actions without modifying files")
    args = parser.parse_args(argv)

    tiers = fetch_tiers_from_bridge(args.from_bridge, args.mode) if args.from_bridge else parse_tiers_arg(args.tiers)
    run(
        args.assets_dir,
        tiers=tiers,
        currency_symbol=args.currency_symbol,
        hide_custom_amount=not args.keep_custom_amount,
        hide_subscription_tab=not args.keep_subscription_tab,
        backup=args.backup,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
