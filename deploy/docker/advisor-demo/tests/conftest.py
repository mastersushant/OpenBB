"""Shared fixtures: no test ever makes a live HTTP call (#1515)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from advisor_demo import settings_status  # noqa: E402


def _offline(url: str, headers: dict[str, str], timeout: float):
    raise OSError("network disabled in tests")


@pytest.fixture(autouse=True)
def _no_live_status_probes(monkeypatch):
    """Stack-status probes (LiteLLM, Gitea, backends) are offline by default."""
    monkeypatch.setattr(settings_status, "HTTP_GET", _offline)
