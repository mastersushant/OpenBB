"""License-guard tests (design 12 section 1; GH issue 5).

Asserts, offline and without importing any of the guarded libraries, that
(a) no vectorbt / pybroker / backtrader source is vendored in the extension and
(b) no module imports them eagerly (module-level imports would make the
Commons-Clause / GPL code a hard dependency). Imports inside function bodies or
``if TYPE_CHECKING`` blocks are lazy and allowed.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_EXT_ROOT = Path(__file__).resolve().parents[2]
_GUARDED = ("vectorbt", "vectorbtpro", "pybroker", "backtrader")
_SKIP_DIRS = {"__pycache__", ".venv", "node_modules", ".git"}


def _py_files(root: Path):
    for path in root.rglob("*.py"):
        if not _SKIP_DIRS.intersection(path.parts):
            yield path


def _is_guarded(module: str | None) -> bool:
    return bool(module) and module.split(".")[0] in _GUARDED


def _is_type_checking(node: ast.If) -> bool:
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def eager_guarded_imports(tree: ast.AST) -> list[tuple[int, str]]:
    """Return ``(line, module)`` for guarded imports executed at import time."""
    found: list[tuple[int, str]] = []

    def visit(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue  # function bodies are lazy
            if isinstance(child, ast.If) and _is_type_checking(child):
                for orelse in child.orelse:
                    visit_stmt(orelse)
                continue
            visit_stmt(child)

    def visit_stmt(child: ast.AST) -> None:
        if isinstance(child, ast.Import):
            found.extend(
                (child.lineno, a.name) for a in child.names if _is_guarded(a.name)
            )
        elif isinstance(child, ast.ImportFrom):
            if child.level == 0 and _is_guarded(child.module):
                found.append((child.lineno, str(child.module)))
        else:
            visit(child)

    visit(tree)
    return found


def test_no_guarded_library_is_vendored():
    """No directory or module named after a guarded library lives in the tree."""
    offenders = []
    for path in _EXT_ROOT.rglob("*"):
        if _SKIP_DIRS.intersection(path.parts):
            continue
        stem = path.stem if path.is_file() else path.name
        if stem.lower() in _GUARDED:
            offenders.append(str(path.relative_to(_EXT_ROOT)))
    assert not offenders, f"vendored guarded library source: {offenders}"


def test_guarded_libraries_are_not_hard_dependencies():
    """Pyproject may mention them only in comments or optional extras."""
    text = (_EXT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    in_deps = False
    offenders = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line.startswith("["):
            in_deps = line == "[tool.poetry.dependencies]"
            continue
        if in_deps and re.match(rf"^({'|'.join(_GUARDED)})\b", line, re.IGNORECASE):
            offenders.append(line)
    assert (
        not offenders
    ), f"guarded libraries declared as hard dependencies: {offenders}"


def test_guarded_imports_are_lazy_in_package_source():
    """No module of the package (or worker) imports a guarded library eagerly."""
    offenders = []
    for root in (_EXT_ROOT / "openbb_backtest", _EXT_ROOT / "nautilus_worker"):
        for path in _py_files(root):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            offenders += [
                f"{path.relative_to(_EXT_ROOT)}:{line} imports {mod}"
                for line, mod in eager_guarded_imports(tree)
            ]
    assert not offenders, f"eager guarded imports: {offenders}"


@pytest.mark.parametrize(
    "source, expected",
    [
        ("import vectorbt as vbt\n", 1),
        ("from backtrader.feeds import X\n", 1),
        ("try:\n    import pybroker\nexcept ImportError:\n    pass\n", 1),
        ("class A:\n    import vectorbt\n", 1),
        ("def f():\n    import vectorbt\n", 0),
        ("async def f():\n    from pybroker import X\n", 0),
        (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import vectorbt\n",
            0,
        ),
        ("import numpy\nfrom . import vectorbt_adapter\n", 0),
    ],
)
def test_detector_distinguishes_eager_from_lazy(source, expected):
    """The detector itself must catch eager imports (guards the guard)."""
    assert len(eager_guarded_imports(ast.parse(source))) == expected
