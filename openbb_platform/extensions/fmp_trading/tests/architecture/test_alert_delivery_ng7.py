"""NG7 guardrail: alert_manager.py must not import any external-delivery client.

v1 delivery is journal + agent-context only. Adding webhook/email/push/SMS
re-opens the PRD (section 1.3 follow-up #2); this test fails loudly instead.
"""

from __future__ import annotations

import ast
from pathlib import Path

FORBIDDEN_IMPORTS = {
    "smtplib",
    "email.mime",
    "email.message",
    "requests",
    "httpx",
    "urllib.request",
    "twilio",
    "pushover",
    "pusher",
    "boto3",
    "aiohttp",
    "socket",
}

MODULE = (
    Path(__file__).resolve().parents[2]
    / "openbb_fmp_trading"
    / "core"
    / "alert_manager.py"
)


def _imported_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{a.name}" for a in node.names)
    return names


def _violations(imported: set[str]) -> set[str]:
    return {
        i
        for i in imported
        if any(i == f or i.startswith(f + ".") for f in FORBIDDEN_IMPORTS)
    }


def test_alert_manager_has_no_external_delivery_imports():
    assert MODULE.exists(), f"expected {MODULE} to exist"
    imported = _imported_names(ast.parse(MODULE.read_text(encoding="utf-8")))
    hits = _violations(imported)
    assert not hits, f"NG7 violation: alert_manager.py imports {sorted(hits)}"


def test_guardrail_detects_forbidden_imports():
    src = "import smtplib\nfrom urllib import request\nimport requests.adapters"
    hits = _violations(_imported_names(ast.parse(src)))
    assert hits == {"smtplib", "urllib.request", "requests.adapters"}
