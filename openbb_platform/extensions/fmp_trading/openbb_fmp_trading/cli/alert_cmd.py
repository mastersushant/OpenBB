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
from pathlib import Path

from openbb_fmp_trading.core.alert_manager import AlertManager, get_manager
from openbb_fmp_trading.models.alert import Alert
from openbb_fmp_trading.routers.alert_router import build_spec

STATE_DIR_ENV = "OPENBB_FMP_TRADING_STATE_DIR"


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
    for item in json.loads(path.read_text(encoding="utf-8")):
        manager.restore(Alert.model_validate(item))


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
    manager = get_manager()
    path = state_file()
    try:
        load_alerts(manager, path)
    except (ValueError, OSError) as exc:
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
        save_alerts(manager, path)
        print(alert.id)
        return 0
    if args.alert_cmd == "list":
        for a in manager.list(active_only=not args.all):
            print(f"{a.id}  {a.spec.kind}  {a.spec.symbol}  fired={a.fired_count}")
        return 0
    if manager.delete(args.id):
        save_alerts(manager, path)
        print(f"deleted {args.id}")
        return 0
    print(f"ERROR: unknown alert id {args.id}", file=sys.stderr)
    return 1
