# ruff: noqa: D103
"""The REST recorder never writes a file that carries the key, and says so (#1306)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "pi_fmp_record_rest.py"
_KEY = "K" * 24


@pytest.fixture
def recorder(monkeypatch, tmp_path):
    if not _SCRIPT.is_file():
        pytest.skip("recorder script is not part of this checkout")
    spec = importlib.util.spec_from_file_location("_pi_fmp_record_rest_t", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "OUT_DIR", tmp_path / "fixtures")
    monkeypatch.setattr(module, "CASSETTE_DIR", tmp_path / "cassettes")
    monkeypatch.setattr(module, "_load_key", lambda: _KEY)
    monkeypatch.setattr(module, "PAUSE_S", 0)
    monkeypatch.setattr(sys, "argv", ["rec", "--only", "employee-count"])
    module.SKIPPED_CASSETTES.clear()
    yield module
    sys.modules.pop(spec.name, None)


def _answer(monkeypatch, module, body: bytes):
    monkeypatch.setattr(module, "_get", lambda *a: (200, body, "", "OK"))


def test_clean_answer_writes_fixture_and_cassette(recorder, monkeypatch, tmp_path):
    _answer(monkeypatch, recorder, b'[{"symbol": "AAPL"}]')
    assert recorder.main() == 0
    assert (tmp_path / "fixtures" / "employee-count.json").is_file()
    assert list((tmp_path / "cassettes").glob("*employee_count*.yaml"))


def test_a_body_that_contains_the_key_is_skipped_reported_and_fails(
    recorder, monkeypatch, tmp_path, capsys
):
    _answer(monkeypatch, recorder, f'[{{"leak": "{_KEY}"}}]'.encode())
    assert recorder.main() == 1
    out = capsys.readouterr().out
    assert "carried the key" in out and "employee_count" in out
    assert not list((tmp_path / "cassettes").glob("*.yaml"))
    assert not (tmp_path / "fixtures" / "employee-count.json").exists()
    assert recorder.SKIPPED_CASSETTES
    assert _KEY not in out
