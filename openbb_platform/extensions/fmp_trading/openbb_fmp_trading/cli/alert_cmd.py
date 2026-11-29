"""CLI ``alert`` command with a user-scoped JSON state file.

Alerts persist across separate CLI invocations in
``~/.openbb_platform/fmp_trading/alerts.json`` (override the directory with
``OPENBB_FMP_TRADING_STATE_DIR``). The file holds alert specs only; no secrets.
"""

# ruff: noqa: T201
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from openbb_fmp_trading.core.alert_manager import AlertManager, get_manager
from openbb_fmp_trading.models.alert import Alert
from openbb_fmp_trading.routers.alert_router import build_spec

STATE_DIR_ENV = "OPENBB_FMP_TRADING_STATE_DIR"
LOCK_TIMEOUT_S = 2.0
LOCK_STALE_S = 30.0


def state_file() -> Path:
    """Path of the persisted alerts file."""
    override = os.environ.get(STATE_DIR_ENV)
    base = (
        Path(override) if override else Path.home() / ".openbb_platform" / "fmp_trading"
    )
    return base / "alerts.json"


def load_alerts(manager: AlertManager, path: Path) -> None:
    """Restore persisted alerts into ``manager`` (missing file = none)."""
    if not path.exists():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not all(isinstance(i, dict) for i in data):
        raise ValueError("expected a JSON list of alert objects")
    # validate everything first so a bad entry restores nothing
    alerts = [Alert.model_validate(item) for item in data]
    for alert in alerts:
        manager.restore(alert)


@contextmanager
def state_lock(path: Path) -> Iterator[None]:
    """Exclusive cross-process lock (``alerts.lock``) around read-modify-write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.parent / "alerts.lock"
    deadline = time.monotonic() + LOCK_TIMEOUT_S
    delay = 0.01
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            break
        except FileExistsError as exc:
            try:
                if time.time() - lock.stat().st_mtime > LOCK_STALE_S:
                    lock.unlink(missing_ok=True)
                    continue
            except OSError:
                continue  # lock vanished or is unreadable: retry
            if time.monotonic() >= deadline:
                msg = f"alert state is locked by another process: {lock}"
                raise TimeoutError(msg) from exc
            time.sleep(delay)
            delay = min(delay * 2, 0.2)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def save_alerts(manager: AlertManager, path: Path) -> None:
    """Atomically write all alerts (temp file + replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [a.model_dump(mode="json") for a in manager.list(active_only=False)]
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="alerts.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def cmd_alert(args: argparse.Namespace) -> int:
    """openbb-daytrade alert {create,list,delete} with persisted state."""
    path = state_file()
    if args.alert_cmd == "list":
        return _run(args, path)
    try:
        with state_lock(path):
            return _run(args, path)
    except OSError as exc:
        print(f"ERROR: cannot update alert state {path}: {exc}", file=sys.stderr)
        return 1


def _save_or_fail(manager: AlertManager, path: Path) -> bool:
    try:
        save_alerts(manager, path)
    except OSError as exc:
        print(f"ERROR: cannot write alert state {path}: {exc}", file=sys.stderr)
        return False
    return True


def _run(  # pylint: disable=too-many-return-statements
    args: argparse.Namespace, path: Path
) -> int:
    """Run one alert subcommand against the persisted state."""
    manager = get_manager()
    try:
        load_alerts(manager, path)
    except (TypeError, KeyError, ValueError, OSError) as exc:
        print(f"ERROR: cannot read alert state {path}: {exc}", file=sys.stderr)
        return 2
    if args.alert_cmd == "create":
        try:
            spec = build_spec(
                args.kind,
                args.symbol,
                args.crosses,
                args.price,
                args.threshold_pct,
                args.window,
                args.ratio_vs_avg,
                args.avg_window,
            )
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        alert = manager.create(spec)
        if not _save_or_fail(manager, path):
            return 1
        print(alert.id)
        return 0
    if args.alert_cmd == "list":
        for a in manager.list(active_only=not args.all):
            print(f"{a.id}  {a.spec.kind}  {a.spec.symbol}  fired={a.fired_count}")
        return 0
    if manager.delete(args.id):
        if not _save_or_fail(manager, path):
            return 1
        print(f"deleted {args.id}")
        return 0
    print(f"ERROR: unknown alert id {args.id}", file=sys.stderr)
    return 1
