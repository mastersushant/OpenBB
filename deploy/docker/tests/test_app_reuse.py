"""Reuse an app's dashboard instead of adding copies (Gitea openbb-feedback#2).

python -m pytest deploy/docker/tests/test_app_reuse.py -q
"""

# ruff: noqa: S101, D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

DOCKER_DIR = Path(__file__).resolve().parent.parent
PATCHES = DOCKER_DIR / "workspace-patches"
SUITE = PATCHES / "tests" / "appReuse.test.mjs"


def _node_strips_types() -> bool:
    node = shutil.which("node")
    if node is None:
        return False
    out = subprocess.run(  # noqa: S603
        [node, "--version"], capture_output=True, text=True, check=False
    ).stdout
    match = re.match(r"v(\d+)\.(\d+)", out.strip())
    return bool(match) and (int(match[1]), int(match[2])) >= (22, 18)


@pytest.mark.skipif(not _node_strips_types(), reason="needs node >= 22.18")
def test_app_reuse_node_suite():
    result = subprocess.run(  # noqa: S603
        ["node", "--test", "--test-timeout=30000", str(SUITE)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-3000:]
    assert "# fail 0" in result.stdout or "fail 0" in result.stdout


def test_apps_page_open_reuses_current_layout_dashboard():
    patch = (PATCHES / "0004-reuse-app-dashboard.patch").read_text(encoding="utf-8")
    assert '+import { reusableTemplateDashboard } from "~/advisor/appReuse";' in patch
    assert '+  if (dashboardBehavior === "auto") {' in patch
    assert (
        "+    const reuse = reusableTemplateDashboard(items as any, templateId, template);"
        in patch
    )
    apply_sh = (PATCHES / "apply.sh").read_text(encoding="utf-8")
    assert (
        'grep -q "reusableTemplateDashboard(items as any, templateId, template)"'
        " src/lib/utils/createTemplates.ts" in apply_sh
    )


def test_switcher_uses_reuse_rules_and_guards_double_clicks():
    switcher = (PATCHES / "overlay" / "src" / "advisor" / "AppSwitcher.tsx").read_text(
        encoding="utf-8"
    )
    assert "switchTarget(items, name, found?.template, creating.current.has(name))" in (
        switcher
    )
    assert ".finally(() => creating.current.delete(name))" in switcher
    # The helpers stay import-free so node can test them directly.
    reuse = (PATCHES / "overlay" / "src" / "advisor" / "appReuse.ts").read_text(
        encoding="utf-8"
    )
    assert not re.search(r"^import ", reuse, re.MULTILINE)


def test_seed_never_creates_dashboards():
    seed = (DOCKER_DIR / "seed_workspace.py").read_text(encoding="utf-8")
    # The only dashboard writes update existing dashboards: the URL migration
    # and the widget-header refresh (PR #1491 F1); both post only `items`
    # built from the GET of owned dashboards.
    assert seed.count('_request("POST", url, api') == 2
    assert seed.count('if items:\n        _request("POST", url, api, {"items": items})') == 2
