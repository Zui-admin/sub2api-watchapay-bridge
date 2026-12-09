"""Entrypoint: CLI checks, reconciliation worker, async mailer, and HTTP server."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time

from . import __version__
from .config import ConfigError, dumps_public, load_settings
from .mailer import AdminMailer
from .orders import Bridge
from .server import BridgeApp, build_server
from .store import Store


def _configure_logging() -> None:
    level = (os.getenv("LOG_LEVEL") or "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )


def _worker(bridge: Bridge, interval: float, stop: threading.Event) -> None:
    log = logging.getLogger("bridge.worker")
    log.info("reconciliation worker started (interval=%ss)", interval)
    while not stop.is_set():
        started = time.monotonic()
        try:
            stats = bridge.reconcile()
            if stats.claimed or stats.consumed or stats.errors:
                log.info(
                    "cycle users=%s claimed=%s consumed=%s errors=%s",
                    stats.users,
                    stats.claimed,
                    stats.consumed,
                    stats.errors,
                )
        except Exception:  # noqa: BLE001 - keep the loop alive
            log.exception("reconciliation cycle crashed")
        elapsed = time.monotonic() - started
        stop.wait(max(1.0, interval - elapsed))
    log.info("reconciliation worker stopped")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m bridge.main",
        description="Sub2API <-> WatchaPay (爱猹收) EasyPay payment bridge",
    )
    parser.add_argument("--version", action="version", version=f"sub2api-watchapay-bridge {__version__}")
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate environment configuration, print sanitized public JSON, and exit.",
    )
    parser.add_argument(
        "--test-mail",
        action="store_true",
        help="Send a synchronous SMTP configuration test email and exit.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    _configure_logging()
    log = logging.getLogger("bridge")
    try:
        settings = load_settings()
    except ConfigError as exc:
        log.error("configuration error: %s", exc)
        return 2

    if args.check_config:
        print(dumps_public(settings))
        return 0

    if args.test_mail:
        if not settings.admin_mail.enabled:
            log.error("admin mail is disabled (check ADMIN_NOTIFY_EMAIL, SMTP_HOST, SMTP_FROM/SMTP_USERNAME)")
            return 2
        mailer = AdminMailer(settings.admin_mail)
        try:
            subject, _ = mailer.send_test()
        except Exception as exc:  # noqa: BLE001
            log.error("test mail failed: %s", exc)
            return 1
        print(f"OK: sent test mail to {len(settings.admin_mail.recipients)} recipient(s) — {subject}")
        return 0

    store = Store(settings.sqlite_path)
    mailer: AdminMailer | None = None
    if settings.admin_mail.enabled:
        def _on_mail_result(tracking_key: str, ok: bool, detail: str) -> None:
            prefix = "sent" if ok else "failed"
            store_key = (
                f"orphan_mail_status:{tracking_key[7:]}"
                if tracking_key.startswith("orphan:")
                else f"admin_mail:{tracking_key}"
            )
            store.kv_set(store_key, f"{prefix}:{int(time.time())}:{detail}"[:200])

        mailer = AdminMailer(settings.admin_mail, on_result=_on_mail_result)
        mailer.start()
    elif settings.admin_mail.recipients:
        log.warning("ADMIN_NOTIFY_EMAIL is set but SMTP_HOST/SMTP_FROM is incomplete; admin mail disabled")

    bridge = Bridge(settings, store, admin_mailer=mailer)
    app = BridgeApp(settings, store, bridge)

    stop = threading.Event()
    worker = threading.Thread(target=_worker, args=(bridge, settings.work_interval, stop), name="worker", daemon=True)
    worker.start()

    server = build_server(app, port=int(os.getenv("PORT", "8080")))
    log.info(
        "bridge v%s listening on :%s modes=%s notify=%s force_notify=%s admin_mail=%s",
        __version__,
        server.server_address[1],
        ",".join(sorted(settings.modes)),
        settings.sub2_notify_url,
        settings.sub2_force_notify_url,
        f"enabled({len(settings.admin_mail.recipients)},modes={','.join(settings.admin_mail.modes)},html={settings.admin_mail.html_enabled})"
        if settings.admin_mail.enabled
        else "disabled",
    )

    def _shutdown(signum, _frame):  # noqa: ANN001
        log.info("signal %s received, shutting down", signum)
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _shutdown)
        except (ValueError, OSError):  # pragma: no cover - non-main thread
            pass

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        stop.set()
        worker.join(timeout=5)
        server.server_close()
        if mailer is not None:
            mailer.close(timeout=5)
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
