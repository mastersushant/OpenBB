"""Run this repository's GitHub Actions pull-request checks locally (#1275).

GitHub Actions is unavailable, so the owner approved a local run of the same
checks as the merge gate. This CLI reads ``.github/workflows/*.yml``, decides
which workflows and jobs a pull request from ``--head`` into ``--base`` would
trigger (``on.pull_request`` branches, types, paths, paths-ignore and job
``if:``), and runs a local equivalent of every triggered job it knows how to
replay, against an LF checkout of the exact commit under test.

Usage::

    python scripts/local_ci.py --base origin/portfolio --list
    python scripts/local_ci.py --base origin/portfolio --jobs closes,pr-description \
        --pr-body-file body.md
    python scripts/local_ci.py --merged-with origin/feat/other --include-worktree

Every job reports PASS, FAIL, SKIPPED (not triggered) or NOT-REPRODUCIBLE
(with the reason). Exit codes: 1 when any reproducible job fails (takes
precedence); 2 when a triggered job is NOT-REPRODUCIBLE and not named in
``--allow-not-reproducible``; 0 only when every triggered job passed (or was
explicitly allowed to be not reproducible). Exit 0 therefore means the gate
passed.

Safety: job subprocesses get a scrubbed environment (no provider, database,
token or proxy variables; HOME points at a temp dir), servers bind only to
127.0.0.1 on a free port, output is redacted before it is printed, and no
job reads ``.env`` or operator databases.
"""

# One self-contained operator CLI (job selection + one runner per job), like
# tier_calls.py; splitting it would only add import plumbing.
# pylint: disable=too-many-lines

from __future__ import annotations

import argparse
import base64
import contextlib
import faulthandler
import fnmatch
import functools
import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

PASS = "PASS"  # noqa: S105 - a job status, not a password
FAIL = "FAIL"
SKIPPED = "SKIPPED"
NOT_REPRODUCIBLE = "NOT-REPRODUCIBLE"

SCRUB_PREFIXES = ("PI_", "DB_", "FMP", "OPENBB", "MYSQL", "FRED", "POLYGON", "GH_")
SCRUB_MARKERS = ("API_KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "_PROXY")
DROP_VARS = ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME", "CONDA_PREFIX")
PR_DEFAULT_TYPES = ("opened", "synchronize", "reopened")
LINT_TYPE_STUBS = (
    "types-pytz",
    "types-requests",
    "types-termcolor",
    "types-tabulate",
    "types-PyYAML",
    "types-setuptools",
    "types-six",
)
BIN = "Scripts" if os.name == "nt" else "bin"
EXE = ".exe" if os.name == "nt" else ""


class LocalCiError(RuntimeError):
    """A local CI precondition failed (bad ref, merge conflict, git error)."""


class JobInterrupted(Exception):
    """A job was interrupted; carries its FAIL result for the report."""

    def __init__(self, result: Result) -> None:
        super().__init__(result.detail)
        self.result = result


@dataclass
class Result:
    """Outcome of one job."""

    key: str
    status: str
    detail: str = ""
    seconds: float = 0.0


# ---------------------------------------------------------------------------
# Secrets and environment
# ---------------------------------------------------------------------------


def _secret_name(name: str) -> bool:
    upper = name.upper()
    return upper.startswith(SCRUB_PREFIXES) or any(m in upper for m in SCRUB_MARKERS)


def redact(text: str) -> str:
    """Replace the value of every credential-like environment variable."""
    for name, value in os.environ.items():
        if _secret_name(name) and len(value) >= 6:
            text = text.replace(value, "***")
    return re.sub(r"(?i)(authorization: *bearer +)\S+", r"\1***", text)


def hermetic_env(home: Path, **extra: str) -> dict[str, str]:
    """Return a scrubbed environment whose home directories are ``home``."""
    env = {
        name: value
        for name, value in os.environ.items()
        if not _secret_name(name) and name.upper() not in DROP_VARS
    }
    for name in ("HOME", "USERPROFILE"):
        env[name] = str(home)
    env["PYTHONUTF8"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env.update(extra)
    return env


def free_port() -> int:
    """Return a free TCP port on 127.0.0.1."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------


def git(repo: Path, *args: str, check: bool = True) -> str:
    """Run git in ``repo`` and return stripped stdout."""
    completed = subprocess.run(  # noqa: S603
        ["git", "-c", "core.autocrlf=false", *args],  # noqa: S607
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and completed.returncode != 0:
        raise LocalCiError(f"git {' '.join(args)}: {completed.stderr.strip()}")
    return completed.stdout.strip()


def changed_paths(repo: Path, base: str, head: str) -> list[str]:
    """Return every path changed on ``head`` since its merge base with ``base``."""
    out = git(repo, "diff", "--name-only", "--no-renames", f"{base}...{head}")
    return [line for line in out.splitlines() if line]


def lint_diff_filter(paths: list[str]) -> list[str]:
    """Apply the workflow's grep pipeline to a list of changed paths."""
    pattern = re.compile(r"^(openbb_platform|cli)/.*\.py$")
    excluded = (
        "openbb_platform/core/openbb/package",
        "openbb_platform/tools/",
        "integration",
        "tests",
    )
    return [p for p in paths if pattern.search(p) and not any(e in p for e in excluded)]


def compute_diff_files(repo: Path, base: str, head: str) -> list[str]:
    """Return General Code Linting's ``diff_files`` for ``base...head``."""
    out = git(repo, "diff", "--diff-filter=d", "--name-only", f"{base}...{head}")
    return lint_diff_filter([line for line in out.splitlines() if line])


def _remove_worktree(repo: Path, path: Path) -> None:
    git(repo, "worktree", "remove", "--force", str(path), check=False)
    shutil.rmtree(path, ignore_errors=True)
    git(repo, "worktree", "prune", check=False)


@contextlib.contextmanager
def checkout(repo: Path, commit: str, dest: Path) -> Iterator[Path]:
    """Check ``commit`` out (LF, detached) at ``dest``; remove it afterwards."""
    git(repo, "worktree", "add", "--detach", str(dest), commit)
    try:
        yield dest
    finally:
        _remove_worktree(repo, dest)


def _commit_tree(repo: Path, tree: str, parents: list[str], message: str) -> str:
    args = ["-c", "user.name=local-ci", "-c", "user.email=local-ci@localhost.invalid"]
    args += ["commit-tree", tree]
    for parent in parents:
        args += ["-p", parent]
    return git(repo, *args, "-m", message)


def merge_commit(repo: Path, head: str, other: str) -> str:
    """Return an unreferenced merge commit of ``head`` and ``other``."""
    head_sha = git(repo, "rev-parse", "--verify", f"{head}^{{commit}}")
    other_sha = git(repo, "rev-parse", "--verify", f"{other}^{{commit}}")
    completed = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "git",
            "merge-tree",
            "--write-tree",
            "--name-only",
            head_sha,
            other_sha,
        ],  # noqa: S607
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    lines = completed.stdout.strip().splitlines()
    if completed.returncode != 0 or not lines:
        conflicts = ", ".join(lines[1:6]) or completed.stderr.strip()
        raise LocalCiError(f"merge conflict with {other}: {conflicts}")
    return _commit_tree(repo, lines[0], [head_sha, other_sha], f"local-ci: {other}")


@contextlib.contextmanager
def merged_snapshot(repo: Path, head: str, other: str) -> Iterator[tuple[str, Path]]:
    """Yield ``(commit, path)`` of ``head`` merged with ``other`` in a temp worktree."""
    commit = merge_commit(repo, head, other)
    parent = Path(tempfile.mkdtemp(prefix="local-ci-merge-"))
    try:
        with checkout(repo, commit, parent / "merged") as path:
            yield commit, path
    finally:
        shutil.rmtree(parent, ignore_errors=True)


def snapshot_worktree(repo: Path) -> str:
    """Return an unreferenced commit of the working tree (tracked + untracked)."""
    index = Path(
        git(repo, "rev-parse", "--path-format=absolute", "--git-path", "index")
    )
    with tempfile.TemporaryDirectory(prefix="local-ci-index-") as tmp:
        temp_index = Path(tmp) / "index"
        if index.exists():
            shutil.copyfile(index, temp_index)
        env = {**os.environ, "GIT_INDEX_FILE": str(temp_index)}
        for args in (["add", "-A"], ["write-tree"]):
            completed = subprocess.run(  # noqa: S603
                ["git", *args],  # noqa: S607
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if completed.returncode != 0:
                raise LocalCiError(f"git {args[0]}: {completed.stderr.strip()}")
        tree = completed.stdout.strip()
    head = git(repo, "rev-parse", "HEAD")
    return _commit_tree(repo, tree, [head], "local-ci: working tree snapshot")


# ---------------------------------------------------------------------------
# Workflow parsing and job selection
# ---------------------------------------------------------------------------


@dataclass
class Workflow:
    """One parsed workflow file."""

    stem: str
    name: str
    triggers: dict[str, Any]
    jobs: dict[str, Any]
    env: dict[str, Any] = field(default_factory=dict)


@dataclass
class Selected:
    """One (matrix-expanded) job and whether a pull request triggers it."""

    workflow: Workflow
    job_id: str
    matrix: dict[str, str]
    name: str
    triggered: bool
    reason: str

    @property
    def key(self) -> str:
        """Return ``stem:job`` plus ``[matrix values]`` when expanded."""
        suffix = f"[{','.join(self.matrix.values())}]" if self.matrix else ""
        return f"{self.workflow.stem}:{self.job_id}{suffix}"


def _normalize_triggers(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        return {raw: {}}
    if isinstance(raw, list):
        return {str(event): {} for event in raw}
    if isinstance(raw, dict):
        return {str(k): (v or {}) for k, v in raw.items()}
    return {}


def load_workflows(workflow_dir: Path) -> list[Workflow]:
    """Parse every ``*.yml`` / ``*.yaml`` workflow in ``workflow_dir``."""
    workflows = []
    for path in sorted([*workflow_dir.glob("*.yml"), *workflow_dir.glob("*.yaml")]):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        # YAML 1.1 reads the bare key ``on`` as boolean True.
        raw = doc.get("on", doc.get(True))
        workflows.append(
            Workflow(
                stem=path.stem,
                name=str(doc.get("name") or path.stem),
                triggers=_normalize_triggers(raw),
                jobs=doc.get("jobs") or {},
                env=doc.get("env") or {},
            )
        )
    return workflows


def _glob_regex(pattern: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if pattern.startswith("**/", i):
            # ``**/`` is zero or more whole directories (GitHub/minimatch).
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if char == "*":
            out.append("[^/]*")
        elif char in "?+" and out:
            out[-1] = f"(?:{out[-1]}){char}"
        elif char == "[":
            end = pattern.find("]", i + 1)
            out.append(pattern[i : end + 1] if end > i else re.escape(char))
            i = end if end > i else i
        else:
            out.append(re.escape(char))
        i += 1
    return "".join(out)


def github_glob_match(pattern: str, path: str) -> bool:
    """Match a GitHub Actions filter glob (``*`` stops at ``/``; ``**`` crosses)."""
    return re.fullmatch(_glob_regex(pattern), path) is not None


def _filter_hits(patterns: list[str], path: str) -> bool:
    hit = False
    for pattern in patterns:
        if pattern.startswith("!"):
            if github_glob_match(pattern[1:], path):
                hit = False
        elif github_glob_match(pattern, path):
            hit = True
    return hit


def pull_request_skip_reason(
    workflow: Workflow, base_branch: str, changed: list[str], action: str
) -> str | None:
    """Return why a pull request would not trigger ``workflow`` (None = runs)."""
    if "pull_request" not in workflow.triggers:
        events = ", ".join(workflow.triggers) or "none"
        return f"no pull_request trigger (on: {events})"
    config = workflow.triggers["pull_request"] or {}
    types = config.get("types") or PR_DEFAULT_TYPES
    if action not in types:
        return f"pull_request types {list(types)} exclude {action}"
    branches = [str(b) for b in config.get("branches") or []]
    if branches and not _filter_hits(branches, base_branch):
        return f"base {base_branch} not in branches {branches}"
    ignored = [str(b) for b in config.get("branches-ignore") or []]
    if ignored and _filter_hits(ignored, base_branch):
        return f"base {base_branch} in branches-ignore"
    paths = [str(p) for p in config.get("paths") or []]
    if paths and not any(_filter_hits(paths, p) for p in changed):
        return "no changed file matches paths filter"
    ignore = [str(p) for p in config.get("paths-ignore") or []]
    if ignore and all(_filter_hits(ignore, p) for p in changed):
        return "every changed file matches paths-ignore"
    return None


_ATOM = re.compile(r"^(!)?\s*([\w.\-]+)\s*(?:(==|!=)\s*'([^']*)')?$")


def evaluate_if(expr: Any, context: dict[str, str]) -> bool | None:
    """Evaluate a simple job ``if:`` (``==``/``!=``, ``&&``, ``||``); None = unknown."""
    if expr is None:
        return True
    if isinstance(expr, bool):
        return expr
    text = str(expr).strip()
    text = text.removeprefix("${{").removesuffix("}}").strip()
    if "(" in text and not re.fullmatch(r"[^()]*\(\)[^()]*", text):
        return None
    functions = {"always()": "true", "success()": "true", "failure()": ""}
    functions["cancelled()"] = ""
    disjuncts = []
    for part in text.split("||"):
        values = []
        for raw_atom in part.split("&&"):
            atom = raw_atom.strip()
            if atom in functions:
                values.append(bool(functions[atom]))
                continue
            match = _ATOM.match(atom)
            if not match:
                return None
            negate, name, op, literal = match.groups()
            value = context.get(name, "")
            truth = (
                bool(value)
                if op is None
                else (value.lower() == literal.lower()) == (op == "==")
            )
            values.append(not truth if negate else truth)
        disjuncts.append(all(values))
    return any(disjuncts)


def _expand_matrix(job: dict[str, Any]) -> list[dict[str, str]]:
    matrix = ((job.get("strategy") or {}).get("matrix")) or {}
    axes = {
        k: [str(v) for v in values]
        for k, values in matrix.items()
        if k not in ("include", "exclude") and isinstance(values, list)
    }
    if not axes:
        return [{}]
    return [dict(zip(axes, combo)) for combo in itertools.product(*axes.values())]


def select_jobs(
    workflows: list[Workflow],
    *,
    base_branch: str,
    changed: list[str],
    head_branch: str = "",
    action: str = "synchronize",
) -> list[Selected]:
    """Return every job of every workflow with its pull-request trigger verdict."""
    context = {
        "github.event_name": "pull_request",
        "github.base_ref": base_branch,
        "github.head_ref": head_branch,
    }
    selected = []
    for workflow in workflows:
        skip = pull_request_skip_reason(workflow, base_branch, changed, action)
        for job_id, raw_job in workflow.jobs.items():
            job = raw_job or {}
            verdict = evaluate_if(job.get("if"), context)
            reason = skip or ""
            if skip is None and verdict is False:
                reason = f"job if: {job.get('if')} is false for pull_request"
            elif skip is None and verdict is None:
                reason = "job if: not evaluable locally; assumed to run"
            for matrix in _expand_matrix(job):
                name = str(job.get("name") or job_id)
                for axis, value in matrix.items():
                    name = re.sub(
                        r"\$\{\{\s*matrix\." + re.escape(axis) + r"\s*}}", value, name
                    )
                triggered = skip is None and verdict is not False
                selected.append(
                    Selected(workflow, job_id, matrix, name, triggered, reason)
                )
    return selected


def key_matches(key: str, pattern: str) -> bool:
    """Return True when ``pattern`` selects the ``stem:job[matrix]`` ``key``.

    Accepts, in order: the exact key, ``stem:job`` (no matrix suffix), the
    workflow stem, the bare job id, then an ``fnmatch`` glob. A literal ``[``
    in a pattern without ``*``/``?`` is never treated as a character class.
    """
    stem, _, rest = key.partition(":")
    base = rest.split("[", 1)[0] if rest else ""
    names = (key, f"{stem}:{base}" if rest else key, stem, base or key)
    if pattern in names:
        return True
    if not any(ch in pattern for ch in "*?"):
        return False
    escaped = pattern.replace("[", "[[]")
    return fnmatch.fnmatchcase(key, pattern) or fnmatch.fnmatchcase(key, escaped)


def filter_jobs(selected: list[Selected], patterns: list[str]) -> list[Selected]:
    """Keep jobs whose key, ``stem:job``, stem or job id matches a pattern."""
    if not patterns:
        return selected
    return [s for s in selected if any(key_matches(s.key, p) for p in patterns)]


# ---------------------------------------------------------------------------
# Process helpers
# ---------------------------------------------------------------------------


def find_bash() -> str:
    """Return Git Bash on Windows (never WSL's ``bash.exe``), else ``bash``."""
    override = os.environ.get("LOCAL_CI_BASH")
    if override:
        return override
    if os.name == "nt":
        exec_path = Path(git(Path.cwd(), "--exec-path"))
        for root in exec_path.parents:
            candidate = root / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
    return shutil.which("bash") or "bash"


def run_cmd(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: float = 3600,
    own_console: bool = False,
) -> tuple[int, str]:
    """Run ``argv``; return ``(returncode, redacted combined output)``.

    ``own_console`` gives the child its own hidden console and process group
    on Windows (its own session elsewhere), so a console control event a test
    sends cannot reach local CI or the shell that started it.
    """
    extra: dict[str, Any] = {}
    if own_console and os.name == "nt":
        extra["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    elif own_console:
        extra["start_new_session"] = True
    try:
        completed = subprocess.run(  # noqa: S603
            argv,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **extra,
        )
    except subprocess.TimeoutExpired as exc:
        return 124, redact(f"{argv[0]}: timed out after {exc.timeout:.0f}s")
    except OSError as exc:
        return 127, redact(f"{argv[0]}: {exc}")
    return completed.returncode, redact(completed.stdout + completed.stderr)


def _tail(text: str, lines: int = 25) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def uv_python(version: str) -> str | None:
    """Return an interpreter for ``version`` via ``uv python find`` (or None)."""
    uv = shutil.which("uv")
    if not uv:
        return None
    code, out = run_cmd([uv, "python", "find", version], cwd=Path.cwd(), timeout=60)
    path = out.strip().splitlines()[-1] if out.strip() else ""
    return path if code == 0 and Path(path).is_file() else None


def venv_tool(venv: Path, tool: str) -> str:
    """Return the path of a console script inside ``venv``."""
    return str(venv / BIN / f"{tool}{EXE}")


# ---------------------------------------------------------------------------
# Job context and step runner
# ---------------------------------------------------------------------------


@dataclass
class Context:
    """Everything a job runner needs."""

    repo: Path
    tree: Path
    work: Path
    cache: Path
    base: str
    head: str
    base_branch: str
    head_branch: str
    pr_body: str | None
    venvs: dict[str, Path] = field(default_factory=dict)

    @property
    def home(self) -> Path:
        """Return the temp HOME every job runs with."""
        path = self.work / "home"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def env(self, **extra: str) -> dict[str, str]:
        """Return the hermetic job environment."""
        return hermetic_env(self.home, PIP_CACHE_DIR=str(self.cache / "pip"), **extra)


@dataclass
class Step:
    """One command of a job; ``expect_fail`` inverts the verdict."""

    name: str
    argv: list[str]
    cwd: Path
    env: dict[str, str] | None = None
    expect_fail: bool = False


def run_steps(ctx: Context, key: str, steps: list[Step]) -> Result:
    """Run steps in order, stopping at the first failure (like ``bash -e``)."""
    log = ctx.work / "logs" / (re.sub(r"[^\w.-]+", "_", key) + ".log")
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as handle:
        for step in steps:
            code, out = run_cmd(step.argv, cwd=step.cwd, env=step.env or ctx.env())
            handle.write(f"## {step.name} (exit {code})\n{out}\n")
            failed = (code == 0) if step.expect_fail else (code != 0)
            if failed:
                return Result(
                    key, FAIL, f"step '{step.name}' exit {code}\n{_tail(out)}"
                )
    return Result(key, PASS, f"{len(steps)} steps; log {log.name}")


def ensure_venv(
    ctx: Context, label: str, version: str, packages: list[str], cwd: Path
) -> Path | str:
    """Create (or reuse) a cached venv; return its path or a NOT-REPRODUCIBLE reason."""
    key = "\n".join([label, version, *packages])
    # Short directory names: Windows MAX_PATH breaks deep site-packages paths.
    venv = ctx.cache / "v" / hashlib.sha256(key.encode()).hexdigest()[:10]
    stamp = venv / ".local-ci-ready"
    if stamp.exists():
        return venv
    python = uv_python(version)
    if python is None:
        return f"Python {version} not found (install with: uv python install {version})"
    shutil.rmtree(venv, ignore_errors=True)
    # ``-m venv`` runs from the cache dir so no checkout module shadows the stdlib.
    for argv, where in (
        ([python, "-m", "venv", str(venv)], ctx.cache),
        ([venv_tool(venv, "python"), "-m", "pip", "install", *packages], cwd),
    ):
        code, out = run_cmd(argv, cwd=where, env=ctx.env())
        if code != 0:
            raise LocalCiError(f"venv {label}: {_tail(out, 10)}")
    stamp.write_text(key, encoding="utf-8")
    return venv


# ---------------------------------------------------------------------------
# Job runners
# ---------------------------------------------------------------------------


def run_closes_syntax(tree: Path, head_branch: str, body: str | None) -> Result:
    """Replay ``portfolio-intel-closes-syntax`` with the PR body as data."""
    key = "closes-syntax"
    if not re.match(r"(?i)^(feat/pi-|feature/pi-|pi/)", head_branch):
        return Result(key, PASS, f"head '{head_branch}' out of scope; check skipped")
    if body is None:
        return Result(key, NOT_REPRODUCIBLE, "needs the PR body: pass --pr-body-file")
    bash = find_bash()
    script = (
        "set -euo pipefail\n"
        "source .github/scripts/closes-syntax-check.sh\n"
        "printf '%s' \"$PR_BODY\" | check_closes_syntax\n"
    )
    env = {**hermetic_env(tree), "PR_BODY": body}
    code, out = run_cmd([bash, "-c", script], cwd=tree, env=env, timeout=120)
    if code != 0:
        return Result(key, FAIL, _tail(out))
    code, out = run_cmd(
        [bash, ".github/scripts/test-closes-syntax.sh"], cwd=tree, env=env, timeout=300
    )
    if code != 0:
        return Result(key, FAIL, "self-test failed\n" + _tail(out))
    return Result(key, PASS, "Closes clause valid; self-test passed")


def run_pr_description(body: str | None) -> Result:
    """Replay ``pr_description``: the body must have non-whitespace content."""
    key = "pr-description"
    if body is None:
        return Result(key, NOT_REPRODUCIBLE, "needs the PR body: pass --pr-body-file")
    if not body.strip():
        return Result(key, FAIL, "PR description is empty")
    return Result(key, PASS, "PR description present")


def _code_linting(ctx: Context, sel: Selected) -> Result:
    diff_files = compute_diff_files(ctx.repo, ctx.base, ctx.head)
    packages = ["./openbb_platform/extensions/devtools", *LINT_TYPE_STUBS]
    devtools = (
        ctx.tree / "openbb_platform/extensions/devtools/pyproject.toml"
    ).read_bytes()
    label = "lint-" + hashlib.sha256(devtools).hexdigest()[:8]
    venv = ensure_venv(ctx, label, "3.10", packages, ctx.tree)
    if isinstance(venv, str):
        return Result(sel.key, NOT_REPRODUCIBLE, venv)
    tool = _bind(venv_tool, venv)
    skip_file = (ctx.tree / ".codespell.skip").read_text(encoding="utf-8")
    skip = skip_file.replace("\n", ",").removesuffix(",")
    contract = "scripts/tests/test_general_linting_workflow.py"
    steps = [
        Step(
            "lint contract", [tool("python"), "-m", "pytest", contract, "-q"], ctx.tree
        ),
        Step(
            "lint contract ruff",
            [tool("ruff"), "check", "--no-fix", contract],
            ctx.tree,
        ),
        Step(
            "codespell",
            [
                tool("codespell"),
                "--ignore-words=.codespell.ignore",
                f"--skip={skip}",
                "--quiet-level=2",
            ],
            ctx.tree,
        ),
    ]
    if diff_files:
        mypy_flags = [
            "--ignore-missing-imports",
            "--scripts-are-modules",
            "--check-untyped-defs",
        ]
        steps += [
            Step("black", [tool("black"), "--diff", "--check", *diff_files], ctx.tree),
            Step(
                "mypy",
                [tool("mypy"), *diff_files, *mypy_flags, "--platform", "linux"],
                ctx.tree,
            ),
            Step("pylint", [tool("pylint"), *diff_files], ctx.tree),
            Step("ruff", [tool("ruff"), "check", *diff_files], ctx.tree),
        ]
    result = run_steps(ctx, sel.key, steps)
    note = f"diff_files={len(diff_files)}"
    depth = git(ctx.repo, "rev-list", "--count", f"{ctx.base}...{ctx.head}")
    if depth.isdigit() and int(depth) > 20:
        note += f"; CI caveat: {depth} commits on both sides exceed fetch-depth 20"
    result.detail = f"{note}; {result.detail}"
    return result


def _bind(func: Callable[[Path, str], str], venv: Path) -> Callable[[str], str]:
    """Bind ``venv`` as the first argument of ``func``."""
    return lambda name: func(venv, name)


def markdown_lint_docker_argv(docker: str, tree: Path) -> list[str]:
    """Return the markdown-lint ``docker run`` prefix: read-only tree, no network."""
    return [
        docker,
        "run",
        "--rm",
        "--network",
        "none",
        "-v",
        f"{tree}:/github/workspace:ro",
        "-w",
        "/github/workspace",
    ]


def _markdown_lint(ctx: Context, sel: Selected) -> Result:
    docker = shutil.which("docker")
    if not docker or run_cmd([docker, "info"], cwd=ctx.tree, timeout=60)[0] != 0:
        return Result(sel.key, NOT_REPRODUCIBLE, "docker daemon not available")
    job = sel.workflow.jobs[sel.job_id]
    step = next(
        s for s in job["steps"] if str(s.get("uses", "")).startswith("docker://")
    )
    image = step["uses"].removeprefix("docker://")
    args = str((step.get("with") or {}).get("args", "")).split()
    argv = markdown_lint_docker_argv(docker, ctx.tree)
    return run_steps(
        ctx,
        sel.key,
        [
            Step("pull", [docker, "pull", image], ctx.tree),
            Step("lint", [*argv, image, *args], ctx.tree),
        ],
    )


class _UniqueKeyLoader(yaml.SafeLoader):  # pylint: disable=too-many-ancestors
    """SafeLoader that rejects duplicate keys and tolerates custom tags."""


def _construct_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode) -> dict:
    keys = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node)
        if key in keys:
            raise yaml.constructor.ConstructorError(
                None, None, f"duplicate key {key!r}", key_node.start_mark
            )
        keys.add(key)
    return loader.construct_mapping(node)


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
)
_UniqueKeyLoader.add_multi_constructor("!", lambda _loader, _suffix, _node: None)


def validate_json_yaml(
    tree: Path, files: list[str], yaml_exclude: str, json_exclude: str
) -> list[str]:
    """Return one error line per invalid JSON or YAML file."""
    errors = []
    for rel in files:
        suffix = Path(rel).suffix.lower()
        try:
            text = (tree / rel).read_text(encoding="utf-8")
            if suffix == ".json" and not (
                json_exclude and re.search(json_exclude, rel)
            ):
                json.loads(text, parse_constant=_reject_constant)
            elif suffix in (".yml", ".yaml") and not (
                yaml_exclude and re.search(yaml_exclude, rel)
            ):
                documents = list(
                    yaml.load_all(text, Loader=_UniqueKeyLoader)  # noqa: S506
                )
                if len(documents) > 1:
                    raise ValueError("multiple YAML documents")
        except (ValueError, UnicodeDecodeError, yaml.YAMLError, OSError) as exc:
            errors.append(f"{rel}: {str(exc).splitlines()[0]}")
    return errors


def _reject_constant(name: str) -> Any:
    raise ValueError(f"invalid JSON constant {name}")


def _json_yaml(ctx: Context, sel: Selected) -> Result:
    job = sel.workflow.jobs[sel.job_id]
    step = next(
        s for s in job["steps"] if "json-yaml-validate" in str(s.get("uses", ""))
    )
    with_ = step.get("with") or {}
    files = [
        f
        for f in git(ctx.tree, "ls-files").splitlines()
        if Path(f).suffix.lower() in (".json", ".yml", ".yaml")
        and (ctx.tree / f).is_file()
    ]
    errors = validate_json_yaml(
        ctx.tree,
        files,
        str(with_.get("yaml_exclude_regex", "")),
        str(with_.get("json_exclude_regex", "")),
    )
    detail = (
        f"{len(files)} files checked (approximation of {step['uses'].split('@')[0]})"
    )
    if errors:
        return Result(sel.key, FAIL, detail + "\n" + "\n".join(errors[:25]))
    return Result(sel.key, PASS, detail)


def _bash_script_job(script: str) -> Callable[[Context, Selected], Result]:
    def runner(ctx: Context, sel: Selected) -> Result:
        return run_steps(ctx, sel.key, [Step(script, [find_bash(), script], ctx.tree)])

    return runner


def _lock_check(ctx: Context, sel: Selected) -> Result:
    uv_version = str(sel.workflow.env.get("UV_VERSION", ""))
    if not uv_version:
        return Result(sel.key, NOT_REPRODUCIBLE, "workflow env UV_VERSION missing")
    venv = ensure_venv(ctx, "uv", "3.13", [f"uv=={uv_version}"], ctx.tree)
    if isinstance(venv, str):
        return Result(sel.key, NOT_REPRODUCIBLE, venv)
    env = ctx.env(PATH=f"{venv / BIN}{os.pathsep}{os.environ.get('PATH', '')}")
    argv = [venv_tool(venv, "python"), "scripts/lock_mcp_envs.py", "--check"]
    return run_steps(ctx, sel.key, [Step("lock check", argv, ctx.tree, env)])


def _source_digest(root: Path) -> str:
    """Hash every packaged source file under ``root`` (content and relative path)."""
    digest = hashlib.sha256()
    skip = {"tests", "__pycache__", "build", "dist"}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if not path.is_file() or skip & set(rel.parts):
            continue
        if path.suffix not in {".py", ".toml", ".json", ".yaml", ".yml", ".typed"}:
            continue
        digest.update(rel.as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def backtest_venv_label(tree: Path, ext: str) -> str:
    """Cache label for the backtest venv.

    Core and the extension are installed non-editable, so the label must change
    whenever either one's sources change; otherwise a PR touching ``openbb_core``
    would reuse a venv that still holds the old core and pass falsely.
    """
    core = _source_digest(tree / "openbb_platform" / "core")
    own = _source_digest(tree / ext)
    return f"backtest-{core[:8]}-{own[:8]}"


def _backtest_tests(ctx: Context, sel: Selected) -> Result:
    """Replay ``backtest-tests``: the offline backtest suite (benchmarks deselect themselves)."""
    ext = "openbb_platform/extensions/backtest"
    packages = ["./openbb_platform/core", f"./{ext}", "pytest"]
    label = backtest_venv_label(ctx.tree, ext)
    venv = ensure_venv(ctx, label, "3.12", packages, ctx.tree)
    if isinstance(venv, str):
        return Result(sel.key, NOT_REPRODUCIBLE, venv)
    env = ctx.env(
        DB_HOST="127.0.0.1",
        DB_PORT="1",
        DB_USER="nobody",
        DB_PASSWORD="x",  # noqa: S106 - dummy value for an offline run
        DB_NAME="nonexistent",
    )
    argv = [venv_tool(venv, "python"), "-m", "pytest", f"{ext}/tests", "-q"]
    return run_steps(ctx, sel.key, [Step("backtest tests", argv, ctx.tree, env)])


def _pwsh() -> str | None:
    return shutil.which("pwsh")


def _reject_314(ctx: Context, sel: Selected) -> Result:
    python, pwsh = uv_python("3.14"), _pwsh()
    if not python or not pwsh:
        return Result(
            sel.key, NOT_REPRODUCIBLE, "needs uv-managed Python 3.14 and pwsh"
        )
    argv = [
        pwsh,
        "-NoProfile",
        "-File",
        "scripts/test_portfolio_mcp.ps1",
        "-Profile",
        "portfolio-read",
    ]
    argv += [
        "-Mode",
        "package",
        "-PythonExecutable",
        python,
        "-RepositoryRoot",
        str(ctx.tree),
    ]
    code, out = run_cmd(argv, cwd=ctx.tree, env=ctx.env(), timeout=600)
    if code == 0:
        return Result(
            sel.key, FAIL, "unsupported interpreter replay unexpectedly succeeded"
        )
    if "Unsupported Python 3.14" not in out or ">=3.10,<3.14" not in out:
        return Result(sel.key, FAIL, "diagnostic not explicit\n" + _tail(out))
    return Result(sel.key, PASS, "3.14 rejected with explicit diagnostic")


REPLAY_WHEELS = (
    "openbb_platform/core",
    "openbb_platform/extensions/platform_api",
    "openbb_platform/extensions/mcp_server",
    "openbb_platform/extensions/equity",
    "openbb_platform/extensions/portfolio",
    "openbb_platform/extensions/portfolio_intel",
    "openbb_platform/extensions/techtrade",
    "openbb_platform/extensions/backtest",
    "openbb_platform/extensions/regime",
    "openbb_platform/providers/fmp",
    "openbb_platform/providers/fmp_cached",
    "openbb_platform/providers/yfinance",
)


def _replay_profile(ctx: Context, sel: Selected) -> Result:
    version = sel.matrix.get("python-version", "3.12")
    python, pwsh = uv_python(version), _pwsh()
    if not python or not pwsh:
        return Result(
            sel.key, NOT_REPRODUCIBLE, f"needs uv-managed Python {version} and pwsh"
        )
    root = ctx.work / f"replay-{version}"
    wheels, venv = root / "wheels", root / "venv"
    py = venv_tool(venv, "python")
    tree = ctx.tree
    steps = [
        Step(
            "wheels",
            [
                python,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--wheel-dir",
                str(wheels),
                *REPLAY_WHEELS,
            ],
            tree,
        ),
        Step("venv", [python, "-m", "venv", str(venv)], tree),
        Step("pip upgrade", [py, "-m", "pip", "install", "--upgrade", "pip"], tree),
    ]
    result = run_steps(ctx, sel.key, steps)
    if result.status != PASS:
        return result
    regular = [
        str(w)
        for w in wheels.glob("*.whl")
        if not w.name.startswith(("openbb_portfolio_intel-", "openbb_techtrade-"))
    ]
    paired = [
        str(next(wheels.glob(f"{n}-*.whl")))
        for n in ("openbb_techtrade", "openbb_portfolio_intel")
    ]
    package = [
        pwsh,
        "-NoProfile",
        "-File",
        "scripts/test_portfolio_mcp.ps1",
        "-Profile",
        "portfolio-read",
    ]
    package += [
        "-Mode",
        "package",
        "-PythonExecutable",
        py,
        "-RepositoryRoot",
        str(tree),
    ]
    absent = "import importlib.util; assert importlib.util.find_spec('openbb_financialtoolkit') is None"
    steps = [
        Step("install regular", [py, "-m", "pip", "install", *regular], tree),
        Step(
            "install techtrade",
            [py, "-m", "pip", "install", "--no-deps", paired[0]],
            tree,
        ),
        Step(
            "install portfolio_intel",
            [py, "-m", "pip", "install", "--no-deps", paired[1]],
            tree,
        ),
        Step(
            "extras",
            [py, "-m", "pip", "install", "openpyxl", "pandas-ta-classic"],
            tree,
        ),
        Step("pip check", [py, "-m", "pip", "check"], tree),
        Step(
            "test deps",
            [py, "-m", "pip", "install", "pytest", "pytest-asyncio", "pytest-mock"],
            tree,
        ),
        Step("build", [py, "-c", "import openbb; openbb.build()"], tree),
        Step("package mode", package, tree),
        Step("optional absent", [py, "-c", absent], tree),
    ]
    result = run_steps(ctx, sel.key, steps)
    if result.status != PASS:
        return result
    result = _replay_http(ctx, sel, venv, pwsh)
    if result.status != PASS:
        return result
    tests = [
        "openbb_platform/extensions/mcp_server/tests/integration/test_profile_protocol.py",
        "openbb_platform/extensions/mcp_server/tests/service/test_runtime_profiles.py",
    ]
    ft = "openbb_platform/extensions/financialtoolkit"
    steps = [
        Step("profile protocol", [py, "-m", "pytest", *tests, "-q"], tree),
        Step(
            "ft wheel",
            [python, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(wheels), ft],
            tree,
        ),
    ]
    result = run_steps(ctx, sel.key, steps)
    if result.status != PASS:
        return result
    ft_wheel = str(next(wheels.glob("openbb_financialtoolkit-*.whl")))
    steps = [
        Step("ft install", [py, "-m", "pip", "install", ft_wheel], tree),
        Step("ft build", [py, "-c", "import openbb; openbb.build()"], tree),
        Step(
            "ft package mode",
            [*package, "-OptionalAnalytics", "openbb-financialtoolkit"],
            tree,
        ),
        Step(
            "ft tests",
            [
                py,
                "-m",
                "pytest",
                "openbb_platform/extensions/mcp_server/tests/app/test_analytics_profiles.py",
                "-q",
            ],
            tree,
        ),
    ]
    return run_steps(ctx, sel.key, steps)


def _http_answers(url: str) -> bool:
    """Return True when ``url`` gives any HTTP response (like ``curl --silent``)."""
    try:
        with urllib.request.urlopen(url, timeout=2):  # noqa: S310 - loopback URL
            return True
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False


def _replay_http(ctx: Context, sel: Selected, venv: Path, pwsh: str) -> Result:
    port = free_port()
    secret = "x" * 32
    env = ctx.env(
        OPENBB_MCP_RUNTIME_PROFILE="portfolio-read",
        OPENBB_MCP_CAPABILITY_PROFILE="portfolio-read",
        OPENBB_MCP_INSTALLATION_KIND="portfolio_venv",
        OPENBB_MCP_APP_TARGET="openbb_platform/extensions/portfolio/launch.py",
        OPENBB_MCP_ENABLE_TOOL_DISCOVERY="true",
        OPENBB_MCP_ENABLE_INTELLIGENCE_ADAPTER="true",
        OPENBB_MCP_SERVER_AUTH=json.dumps(["replay-user", secret]),
        PI_WIDGET_BACKEND_TOKEN="runtime-replay-token",  # noqa: S106
    )
    log = (ctx.work / "logs" / "openbb-mcp.log").open("w", encoding="utf-8")
    argv = [
        venv_tool(venv, "openbb-mcp"),
        "--app",
        "openbb_platform/extensions/portfolio/launch.py",
    ]
    argv += [
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--transport",
        "streamable-http",
        "--tool-discovery",
    ]
    # The server must outlive this block's polling; it is killed in ``finally``.
    server = subprocess.Popen(  # noqa: S603  # pylint: disable=consider-using-with
        argv, cwd=ctx.tree, env=env, stdout=log, stderr=subprocess.STDOUT
    )
    try:
        url = f"http://127.0.0.1:{port}/mcp"
        for _ in range(60):
            if server.poll() is not None:
                return Result(sel.key, FAIL, "openbb-mcp exited before listening")
            if _http_answers(url):
                break
            time.sleep(1)
        token = base64.b64encode(f"replay-user:{secret}".encode()).decode()
        step = Step(
            "protocol",
            [
                pwsh,
                "-NoProfile",
                "-File",
                "./scripts/test_portfolio_mcp.ps1",
                "-Profile",
                "portfolio-read",
                "-Mode",
                "protocol",
                "-Uri",
                url,
                "-Authorization",
                f"Bearer {token}",
                "-TimeoutSeconds",
                "60",
            ],
            ctx.tree,
            env,
        )
        return run_steps(ctx, sel.key, [step])
    finally:
        server.kill()
        server.wait(timeout=30)
        log.close()


_EXPR = re.compile(r"\$\{\{\s*([^}]*?)\s*}}")
_INSTALL_STEP = re.compile(r"(?i)\b(install|set ?up)\b")
DOCKER_MEMORY = "4g"


@dataclass
class ContainerStep:
    """One workflow ``run:`` step replayed inside a Linux container."""

    name: str
    script: str
    workdir: str
    env: dict[str, str]
    network: bool


def substitute_expressions(text: str, matrix: dict[str, str]) -> str:
    """Replace ``${{ matrix.X }}`` and ``${{ runner.temp }}``; refuse the rest."""

    def repl(match: re.Match[str]) -> str:
        expr = match.group(1)
        if expr == "runner.temp":
            return "/tmp"  # noqa: S108 - container-local temp dir
        if expr.startswith("matrix.") and expr[7:] in matrix:
            return matrix[expr[7:]]
        raise LocalCiError(f"cannot reproduce expression ${{{{ {expr} }}}} locally")

    return _EXPR.sub(repl, text)


def container_plan(sel: Selected) -> tuple[str, list[ContainerStep]]:
    """Return the image and ``run:`` steps of a job, in workflow order.

    The image is ``python:<setup-python version>``. A step gets network only
    while it installs (its name says install / set up) and only before the
    first step that does not, so tests and stories run offline.
    """
    job = sel.workflow.jobs[sel.job_id]
    image, steps, online = "", [], True
    base_env = {**sel.workflow.env, **(job.get("env") or {})}
    for step in job.get("steps") or []:
        uses = str(step.get("uses", ""))
        if uses.startswith("actions/setup-python"):
            version = substitute_expressions(
                str((step.get("with") or {}).get("python-version", "")), sel.matrix
            )
            image = f"python:{version}"
        if "run" not in step:
            continue
        name = substitute_expressions(str(step.get("name", "run")), sel.matrix)
        online = online and bool(_INSTALL_STEP.search(name))
        env = {
            str(k): substitute_expressions(str(v), sel.matrix)
            for k, v in {**base_env, **(step.get("env") or {})}.items()
        }
        steps.append(
            ContainerStep(
                name=name,
                script=substitute_expressions(str(step["run"]), sel.matrix),
                workdir=str(step.get("working-directory", "")),
                env=env,
                network=online,
            )
        )
    if not image:
        raise LocalCiError(f"{sel.key}: no actions/setup-python step to pick an image")
    return image, steps


def docker_run_args(name: str, image: str, tree: Path, pip_cache: Path) -> list[str]:
    """Return ``docker run`` args: read-only tree, no network, capped memory."""
    return [
        "run",
        "-d",
        "--rm",
        "--name",
        name,
        "--network",
        "none",
        "--memory",
        DOCKER_MEMORY,
        "-v",
        f"{tree}:/src:ro",
        "-v",
        f"{pip_cache}:/root/.cache/pip",
        "-w",
        "/work",
        image,
        "sleep",
        "infinity",
    ]


def docker_available() -> str | None:
    """Return the docker CLI path when its daemon answers, else None."""
    docker = shutil.which("docker")
    if docker and run_cmd([docker, "info"], cwd=Path.cwd(), timeout=60)[0] == 0:
        return docker
    return None


def _container_exec(docker: str, name: str, step: ContainerStep) -> list[str]:
    workdir = "/work/" + step.workdir if step.workdir else "/work"
    env_args = [arg for k, v in step.env.items() for arg in ("-e", f"{k}={v}")]
    shell = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step.script]
    return [docker, "exec", "-w", workdir, *env_args, name, *shell]


def _set_network(docker: str, name: str, *, online: bool, cwd: Path) -> None:
    """Move the container between ``none`` (loopback only) and ``bridge``."""
    if online:
        run_cmd([docker, "network", "disconnect", "none", name], cwd=cwd)
        code, out = run_cmd([docker, "network", "connect", "bridge", name], cwd=cwd)
    else:
        code, out = run_cmd([docker, "network", "disconnect", "bridge", name], cwd=cwd)
    if code != 0:
        raise LocalCiError(
            f"docker network {'connect' if online else 'disconnect'}: {out}"
        )


def run_in_container(
    ctx: Context, sel: Selected, docker: str, *, prepare: str = ""
) -> Result:
    """Replay the job's ``run:`` steps in ``python:<ver>`` (bash -eo pipefail).

    The checkout is mounted read-only and copied to ``/work`` inside the
    container. The container starts with no network; it joins the default
    bridge only for the leading install steps. It is always removed.
    """
    image, steps = container_plan(sel)
    seed = f"{sel.key}{time.time()}".encode()
    name = "local-ci-" + hashlib.sha256(seed).hexdigest()[:10]
    pip_cache = ctx.cache / "pip-linux"
    pip_cache.mkdir(parents=True, exist_ok=True)
    log = ctx.work / "logs" / (re.sub(r"[^\w.-]+", "_", sel.key) + ".log")
    log.parent.mkdir(parents=True, exist_ok=True)
    if run_cmd([docker, "pull", "-q", image], cwd=ctx.work, timeout=900)[0] != 0:
        return Result(sel.key, NOT_REPRODUCIBLE, f"cannot pull {image}")
    run_args = docker_run_args(name, image, ctx.tree, pip_cache)
    code, out = run_cmd([docker, *run_args], cwd=ctx.work)
    if code != 0:
        return Result(sel.key, NOT_REPRODUCIBLE, "docker run failed: " + _tail(out, 3))
    connected = False
    setup = "cp -a /src/. /work/" + (f" && {prepare}" if prepare else "")
    copy = ContainerStep("copy tree", setup, "", {}, False)
    try:
        with log.open("a", encoding="utf-8") as handle:
            for step in [copy, *steps]:
                if step.network != connected:
                    _set_network(docker, name, online=step.network, cwd=ctx.work)
                    connected = step.network
                code, out = run_cmd(_container_exec(docker, name, step), cwd=ctx.work)
                handle.write(
                    f"## {step.name} (exit {code}, net={step.network})\n{out}\n"
                )
                if code != 0:
                    detail = f"step '{step.name}' exit {code} ({image})\n{_tail(out)}"
                    return Result(sel.key, FAIL, detail)
        return Result(sel.key, PASS, f"{len(steps)} steps in {image}; log {log.name}")
    finally:
        run_cmd([docker, "rm", "-f", name], cwd=ctx.work, timeout=120)


def host_harness_verdict(result: Result) -> Result:
    """Turn a host-only backend readiness timeout into NOT-REPRODUCIBLE."""
    # Environmental only when the server process was alive but unreachable:
    # the driver reports ``last error: ConnectError``/``RemoteProtocolError``
    # with no HTTP status. A non-200 answer, a crash or an unknown cause stays
    # a FAIL.
    environmental = re.search(
        r"last error: (ConnectError|RemoteProtocolError)\(.*last status: None\)",
        result.detail,
        re.S,
    )
    if (
        result.status == FAIL
        and "did not become ready" in result.detail
        and environmental
    ):
        reason = "backend readiness timeout on this host (CI runs Linux); start docker"
        return Result(result.key, NOT_REPRODUCIBLE, f"{reason}\n{result.detail}")
    return result


def _harness_venv(ctx: Context) -> Path | str:
    if "harness" in ctx.venvs:
        return ctx.venvs["harness"]
    python = uv_python("3.12")
    if python is None:
        return "Python 3.12 not found"
    venv = ctx.work / "harness-venv"
    py = venv_tool(venv, "python")
    editable = [
        "openbb_platform/core",
        "openbb_platform/extensions/backtest",
        "openbb_platform/extensions/portfolio_intel",
        "openbb_platform/tools/portfolio_snapshot_importer",
        "openbb_platform/tools/browser_test_harness/[test]",
    ]
    steps = [
        Step("venv", [python, "-m", "venv", str(venv)], ctx.cache),
        Step("pip upgrade", [py, "-m", "pip", "install", "--upgrade", "pip"], ctx.tree),
    ]
    steps += [
        Step(f"install {e}", [py, "-m", "pip", "install", "-e", e], ctx.tree)
        for e in editable
    ]
    result = run_steps(ctx, "harness-venv", steps)
    if result.status != PASS:
        raise LocalCiError("harness venv: " + result.detail)
    ctx.venvs["harness"] = venv
    return venv


def _harness_env(ctx: Context, name: str, **extra: str) -> dict[str, str]:
    db = str(ctx.work / f"pi-paper-{name}.db")
    return ctx.env(
        PI_WIDGET_BACKEND_AUTH_MODE="",
        PI_WIDGET_BACKEND_TOKEN="",
        PI_PAPER_ENGINE="sqlite",
        PI_PAPER_DB=db,
        **extra,
    )


def _harness_job(ctx: Context, sel: Selected) -> Result:
    """Harness jobs run in the Linux CI image when docker is available."""
    docker = docker_available()
    if docker:
        return run_in_container(ctx, sel, docker)
    venv = _harness_venv(ctx)
    if isinstance(venv, str):
        return Result(sel.key, NOT_REPRODUCIBLE, venv)
    py = venv_tool(venv, "python")
    harness = ctx.tree / "openbb_platform/tools/browser_test_harness"
    if sel.job_id == "fixture-drift-check":
        argv = [py, "-m", "pytest", "tests/test_fixtures_are_current.py"]
        env = _harness_env(ctx, "fixtures", BROWSER_HARNESS_LIVE="1")
        steps = [Step("fixture drift", [*argv, "-v", "--tb=short"], harness, env)]
    else:
        story = sel.matrix.get("story", "portfolio")
        out = f".dev-cycle/browser-harness-report-{story}"
        run = [py, "-m", "openbb_browser_test_harness.run", "--story", story]
        run += ["--mode", "standalone", "--out", out]
        steps = [
            Step(
                "unit tests",
                [py, "-m", "pytest", "tests/", "-v", "--tb=short"],
                harness,
                _harness_env(ctx, "unit"),
            ),
            Step(f"{story} story", run, ctx.tree, _harness_env(ctx, "story")),
        ]
    return host_harness_verdict(run_steps(ctx, sel.key, steps))


def _step_run(sel: Selected, step_name: str) -> str:
    """Return the ``run:`` text of the named step of the selected job."""
    for step in sel.workflow.jobs[sel.job_id].get("steps") or []:
        if step.get("name") == step_name:
            return str(step.get("run", ""))
    raise LocalCiError(f"{sel.key}: workflow has no step named {step_name!r}")


def _evidence_tests(head: Path) -> list[str]:
    """Mirror the workflow's 'Verify head evidence' test discovery."""
    policy_path = "openbb_platform/extensions/mcp_server/openbb_mcp_server/assets"
    policy = json.loads(
        (head / policy_path / "capability_policy.json").read_text(encoding="utf-8")
    )
    tests = {
        "openbb_platform/extensions/mcp_server/tests/service/test_coverage_diff.py",
        "openbb_platform/extensions/mcp_server/tests/app/test_prompt_dependencies.py",
    }
    for family in policy["traceability"]["work_families"].values():
        for evidence in family["source_evidence"]:
            if not (
                "/tests/" in f"/{evidence}"
                or evidence.startswith("tests/")
                or evidence.endswith("/tests")
            ):
                continue
            source = head / evidence
            files = [source] if source.is_file() else sorted(source.rglob("*"))
            for path in files:
                rel = path.relative_to(head).as_posix()
                if path.is_file() and _collectable_test(path, rel):
                    tests.add(rel)
    return sorted(tests)


def _collectable_test(path: Path, rel: str) -> bool:
    is_test_name = path.name.startswith("test_") or path.name.endswith("_test.py")
    in_tests = "/tests/" in f"/{rel}" or rel.startswith("tests/")
    return path.suffix == ".py" and is_test_name and in_tests


def metadata_env_commands(
    run_text: str, tree: Path, venv: Path, host_python: str
) -> list[list[str]]:
    """Translate the 'Create isolated metadata environments' loop body to argv.

    Order and flags are the workflow's own: each command line (backslash
    continuations joined) becomes one argv, with ``python`` -> the host
    interpreter, ``$environment/bin/python`` -> the venv interpreter and
    ``$GITHUB_WORKSPACE/$source/...`` -> the checkout.
    """
    commands = []
    for raw in run_text.replace("\\\n", " ").splitlines():
        line = raw.strip()
        if not line or line.startswith(("set ", "for ", "done", "environment=", "#")):
            continue
        argv = []
        for index, word in enumerate(shlex.split(line)):
            if word == "$environment/bin/python":
                argv.append(venv_tool(venv, "python"))
            elif word == "$environment":
                argv.append(str(venv))
            elif word.startswith("$GITHUB_WORKSPACE/$source/"):
                argv.append(str(tree / word.removeprefix("$GITHUB_WORKSPACE/$source/")))
            elif index == 0 and word == "python":
                argv.append(host_python)
            elif "$" in word:
                raise LocalCiError(f"cannot translate workflow token {word!r}")
            else:
                argv.append(word)
        commands.append(argv)
    return commands


def _compare_inventories(ctx: Context, sel: Selected) -> Result:
    if ctx.base_branch != "portfolio":
        return Result(sel.key, FAIL, f"expected base portfolio, got {ctx.base_branch}")
    python = uv_python("3.12")
    if python is None:
        return Result(sel.key, NOT_REPRODUCIBLE, "Python 3.12 not found")
    script = _step_run(sel, "Create isolated metadata environments")
    with checkout(ctx.repo, ctx.base, ctx.work / "base") as base_tree:
        for source, tree in (("base", base_tree), ("head", ctx.tree)):
            venv = ctx.work / f"{source}-venv"
            steps = [
                Step(
                    f"{source} {' '.join(Path(a).name for a in argv[1:4])}",
                    argv,
                    ctx.work,
                )
                for argv in metadata_env_commands(script, tree, venv, python)
            ]
            result = run_steps(ctx, sel.key, steps)
            if result.status != PASS:
                return result
        head_py = venv_tool(ctx.work / "head-venv", "python")
        base_py = venv_tool(ctx.work / "base-venv", "python")
        tests = [str(ctx.tree / t) for t in _evidence_tests(ctx.tree)]
        steps = [
            Step("head evidence", [head_py, "-m", "pytest", *tests, "-q"], ctx.tree)
        ]
        for profile in ("portfolio-read", "portfolio-ops"):
            base_out = ctx.work / "base-inventories" / profile
            head_out = ctx.work / "head-inventories" / profile
            audit = "scripts/audit_mcp_capabilities.py"
            steps.append(
                Step(
                    f"base {profile}",
                    [base_py, str(base_tree / audit), "--profile", profile]
                    + ["--output-dir", str(base_out), "--metadata-only"],
                    base_tree,
                )
            )
            steps.append(
                Step(
                    f"head {profile}",
                    [head_py, str(ctx.tree / audit), "--profile", profile]
                    + ["--output-dir", str(head_out), "--metadata-only"]
                    + ["--comparison-sha", ctx.base, "--base-ref", ctx.base_branch]
                    + ["--require-lineage"]
                    + ["--comparison-inventory", str(base_out / "inventory.json")]
                    + ["--comparison-repository", str(base_tree), "--tests-verified"],
                    ctx.tree,
                )
            )
        return run_steps(ctx, sel.key, steps)


def populate_submodule(repo: Path, commit: str, sub: str, tree: Path) -> Path:
    """Check ``sub`` out at the commit ``commit`` pins, from local objects only.

    Clones the main checkout's ``.git/modules/<sub>`` with ``--shared`` (no
    network, nothing written to the main checkout) into ``tree/<sub>``.
    """
    entry = git(repo, "ls-tree", commit, sub).split()
    if len(entry) < 3 or entry[1] != "commit":
        raise LocalCiError(f"{sub} is not a submodule at {commit[:10]}")
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    modules = common / "modules" / sub
    if not modules.is_dir():
        raise LocalCiError(f"{sub} is not initialized in the main checkout")
    target = tree / sub
    shutil.rmtree(target, ignore_errors=True)
    git(
        repo, "clone", "--quiet", "--shared", "--no-checkout", str(modules), str(target)
    )
    git(target, "checkout", "--quiet", "--detach", entry[2])
    return target


def _workspace_contract(ctx: Context, sel: Selected) -> Result:
    sub = "third_party/workspace"
    try:
        populate_submodule(ctx.repo, ctx.head, sub, ctx.tree)
    except LocalCiError as exc:
        return Result(sel.key, NOT_REPRODUCIBLE, str(exc))
    docker = docker_available()
    if docker:
        return run_in_container(ctx, sel, docker)
    python = uv_python("3.13")
    if python is None:
        return Result(sel.key, NOT_REPRODUCIBLE, "Python 3.13 not found")
    backend = ctx.tree / sub / "backend-api" / "backend"
    venv = ctx.work / "poetry-venv"
    # Short root: poetry venv paths plus deep package files exceed MAX_PATH.
    short = Path(tempfile.gettempdir()) / "lci-pv"
    env = ctx.env(POETRY_VIRTUALENVS_PATH=str(short))
    poetry = venv_tool(venv, "poetry")
    tests = [
        "tests/test_workspace_mcp_surface_parity.py",
        "tests/test_workspace_mcp_bridge.py",
        "tests/test_workspace_mcp_resources.py",
    ]
    return run_steps(
        ctx,
        sel.key,
        [
            Step("venv", [python, "-m", "venv", str(venv)], ctx.work, env),
            Step(
                "poetry",
                [venv_tool(venv, "python"), "-m", "pip", "install", "poetry"],
                backend,
                env,
            ),
            Step(
                "poetry install",
                [poetry, "install", "--with", "dev", "--no-root"],
                backend,
                env,
            ),
            Step(
                "parity tests",
                [poetry, "run", "python", "-m", "pytest", *tests, "-q"],
                backend,
                env,
            ),
        ],
    )


# ---------------------------------------------------------------------------
# Portfolio unit tests (#1460): changed packages, gated on new failures
# ---------------------------------------------------------------------------

UNIT_TEST_MARKS = (
    "not integration and not live and not benchmark and not requires_agents"
    " and not requires_mysql"
)
# Cassette replay for ``record_http`` tests; without these the tests go live.
# --no-deps: the operator venv already has pytest, PyYAML, dateutil, cryptography.
RECORDER_PLUGINS = (
    "pytest-recorder==1.0.0",
    "vcrpy==9.4.2",
    "time-machine==2.19.0",
    "wrapt==2.5.2",
)
UNIT_SUITE_TIMEOUT = 1800
_PACKAGE_PARENTS = (
    "openbb_platform/extensions/",
    "openbb_platform/obbject_extensions/",
    "openbb_platform/providers/",
    "openbb_platform/tools/",
)
# Repo-root files every pytest session reads: a change runs every suite.
ROOT_CONFIG_FILES = ("conftest.py", "pytest.ini", "pyproject.toml")
EXTRA_SUITES = ("scripts/tests", "Analysis/tests", "cli/tests")
# Top-level code dir -> its suite root (``suite_dir`` keeps ``/tests`` as is).
TOP_LEVEL_SUITES = {
    "scripts": "scripts/tests",
    "Analysis": "Analysis/tests",
    "cli": "cli/tests",
}
# The ONLY changed ``.py`` paths allowed to map to no suite: top-level dirs
# holding docs, examples, templates and assets that no test imports. Test-only
# files (see ``is_test_only``) are allowed too. Anything else (``services/``,
# ``apps/``, ``.github/``...) that no suite covers FAILs the job.
NO_SUITE_ALLOWED_PREFIXES = ("docs/", "notebooks/", "cookiecutter/", "assets/")
_PYTEST_PLUGIN = Path(__file__).with_name("local_ci_pytest_plugin.py")
# Cross-package suites: they import many packages, so any platform change runs them.
SHARED_SUITES = (
    "openbb_platform/tests",
    "openbb_platform/extensions/tests",
    "openbb_platform/providers/tests",
)
# Proxy-aware HTTP clients go here; nothing listens on port 9 (discard).
DEAD_PROXY = "http://127.0.0.1:9"
_FROM_RE = re.compile(r"^[ \t]*from[ \t]+([A-Za-z_]\w*)", re.MULTILINE)
# ``import a.b as c, d``: every comma-separated name, not only the first.
_IMPORT_RE = re.compile(r"^[ \t]*import[ \t]+([^\n#;]+)", re.MULTILINE)
# ``mock.patch("openbb_x.y")``, ``importlib.import_module("openbb_x")``.
_QUOTED_MODULE_RE = re.compile(r"""["'](openbb\w*)(?=[."'])""")
_PROVIDER_SECTION_RE = re.compile(
    r"^\[[^\]\n]*openbb_provider_extension[^\]\n]*\][ \t]*$(.*?)(?=^\[|\Z)",
    re.MULTILINE | re.DOTALL,
)
_ENTRY_NAME_RE = re.compile(r"""^[ \t]*["']?([A-Za-z_]\w*)["']?[ \t]*=""", re.MULTILINE)
# A quoted provider name (``provider="fmp_cached"``) is a use of that provider.
PROVIDER_PREFIX = "provider:"
_NOT_MODULES = {"tests", "integration", "docs", "build", "dist", "scripts", "examples"}


def package_root(path: str) -> str | None:
    """Return the ``openbb_platform`` package root owning ``path``, if any."""
    parts = path.split("/")
    if path.startswith(_PACKAGE_PARENTS) and len(parts) >= 4:
        return "/".join(parts[:3])
    if path.startswith("openbb_platform/core/"):
        return "openbb_platform/core"
    return None


def is_global_config(path: str) -> bool:
    """Return True for a file outside every package that all suites read.

    The repo-root ``conftest.py``, ``pytest.ini`` and ``pyproject.toml``, and
    any ``openbb_platform`` file outside a package or shared suite (e.g.
    ``openbb_platform/conftest.py``, which holds the MySQL guard).
    """
    if path in ROOT_CONFIG_FILES:
        return True
    if not path.startswith("openbb_platform/") or is_skipped_doc(path):
        return False
    if any(path.startswith(f"{suite}/") for suite in SHARED_SUITES):
        return False
    return package_root(path) is None


def is_skipped_doc(path: str) -> bool:
    """Return True for a ``.md`` file outside every package's module dirs.

    README and docs pages change no test outcome; a ``.md`` shipped inside a
    module (e.g. ``openbb_mcp_server/skills/*/SKILL.md``) is runtime data.
    """
    return path.endswith(".md") and _module_of(path) is None


def suite_root(path: str) -> str | None:
    """Return the suite root (as ``suite_dir`` takes it) that owns ``path``."""
    for suite in SHARED_SUITES:
        if path.startswith(f"{suite}/"):
            return suite
    root = package_root(path)
    if root:
        return root
    top = path.split("/", 1)[0]
    if "/" in path and top in TOP_LEVEL_SUITES:
        return TOP_LEVEL_SUITES[top]
    return None


def is_test_only(path: str) -> bool:
    """Return True for a test or integration-test file (no library code)."""
    parts = path.split("/")
    name = parts[-1]
    return (
        "tests" in parts[:-1]
        or "integration" in parts[:-1]
        or name.startswith("test_")
        or name == "conftest.py"
    )


def unmapped_sources(paths: list[str], *, skip_global: bool = False) -> list[str]:
    """Return changed ``.py`` files that no suite covers and nothing excuses.

    ``skip_global`` leaves out global-config files (they run every suite).
    """
    return [
        path
        for path in paths
        if path.endswith(".py")
        and suite_root(path) is None
        and not path.startswith(NO_SUITE_ALLOWED_PREFIXES)
        and not is_test_only(path)
        and not (skip_global and is_global_config(path))
    ]


def changed_test_packages(paths: list[str]) -> list[str]:
    """Map changed files to the package roots whose test suites cover them.

    Any change under ``openbb_platform`` also runs the shared suites.
    """
    roots = set()
    for path in paths:
        if is_skipped_doc(path):
            continue
        root = suite_root(path)
        if root:
            roots.add(root)
        if root and root.startswith("openbb_platform/"):
            roots.update(SHARED_SUITES)
    return sorted(roots)


def _module_of(path: str) -> str | None:
    """Return the top-level import name a package file belongs to."""
    root = package_root(path)
    if not root:
        return None
    rest = path[len(root) + 1 :].split("/")
    if len(rest) < 2 or rest[0] in _NOT_MODULES or not rest[0].isidentifier():
        return None
    return rest[0]


_SKIPPED_PARTS = ("node_modules", ".venv")


class SourceTree:
    """The files suite selection reads: a directory or a git revision.

    Selection must depend only on the commit (#1474). Scanning the shared
    run tree picked up files earlier jobs generated (``openbb.build()``
    writes ``openbb/package/*.py`` naming every extension), so a full run
    selected 65 suites where a ``--jobs`` run of the same head selected 19.
    ``from_git`` sees only what ``rev`` tracks, with its committed content.
    """

    def __init__(self, files: list[str], root: Path | None = None) -> None:
        self.files = sorted(files)
        self._files = set(self.files)
        self.root = root
        self.repo: Path | None = None
        self.rev = ""
        self._text: dict[str, str] | None = None
        self._dirs = {
            "/".join(parts[:i])
            for parts in (f.split("/") for f in self.files)
            for i in range(1, len(parts))
        }

    @classmethod
    def from_dir(cls, root: Path) -> SourceTree:
        """Return every file under ``root`` (tests' synthetic trees)."""
        files = [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]
        return cls(files, root)

    @classmethod
    def from_git(cls, repo: Path, rev: str) -> SourceTree:
        """Return the files git ``rev`` tracks, read from its blobs."""
        out = git(repo, "ls-tree", "-r", "-z", "--name-only", rev)
        tree = cls([f for f in out.split("\0") if f])
        tree.repo, tree.rev = repo, rev
        return tree

    @classmethod
    def of(cls, tree: Path | SourceTree) -> SourceTree:
        """Return ``tree`` as a ``SourceTree``."""
        return tree if isinstance(tree, SourceTree) else cls.from_dir(tree)

    def is_file(self, rel: str) -> bool:
        """Return True if ``rel`` is a file of this tree."""
        if self.root is not None:
            return (self.root / rel).is_file()
        return rel in self._files

    def is_dir(self, rel: str) -> bool:
        """Return True if ``rel`` is a directory of this tree."""
        if self.root is not None:
            return (self.root / rel).is_dir()
        return rel in self._dirs

    def children(self, rel: str) -> list[str]:
        """Return the names of the subdirectories of ``rel``, sorted."""
        if self.root is not None:
            base = self.root / rel
            return sorted(d.name for d in base.iterdir() if d.is_dir())
        prefix = rel.rstrip("/") + "/"
        return sorted(
            d[len(prefix) :]
            for d in self._dirs
            if d.startswith(prefix) and "/" not in d[len(prefix) :]
        )

    def python_files(self, rel: str) -> list[str]:
        """Return the ``.py`` files under ``rel`` outside vendored dirs."""
        prefix = rel.rstrip("/") + "/"
        return [
            f
            for f in self.files
            if f.startswith(prefix)
            and f.endswith(".py")
            and not any(part in _SKIPPED_PARTS for part in f.split("/"))
        ]

    def read(self, rel: str) -> str | None:
        """Return the text of ``rel``, or None when it is not a file."""
        if self.root is not None:
            try:
                return (self.root / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
        return self._text_index().get(rel)

    def _text_index(self) -> dict[str, str]:
        """Read every tracked ``.py``/``.toml`` blob in one ``cat-file`` call."""
        if self._text is None:
            wanted = [f for f in self.files if f.endswith((".py", ".toml"))]
            self._text = dict.fromkeys(self.files, "")
            self._text.update(zip(wanted, _cat_blobs(self.repo, self.rev, wanted)))
        return self._text


def _cat_blobs(repo: Path | None, rev: str, paths: list[str]) -> list[str]:
    """Return the text of ``rev:path`` for each path, in order."""
    if not paths or repo is None:
        return []
    completed = subprocess.run(  # noqa: S603
        ["git", "-c", "core.autocrlf=false", "cat-file", "--batch"],  # noqa: S607
        cwd=repo,
        input="".join(f"{rev}:{path}\n" for path in paths).encode("utf-8"),
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise LocalCiError(f"git cat-file --batch: {completed.stderr!r}")
    data, pos, texts = completed.stdout, 0, []
    for _ in paths:
        end = data.index(b"\n", pos)
        header = data[pos:end].split()
        pos = end + 1
        if len(header) < 3 or header[-1] == b"missing":
            texts.append("")
            continue
        size = int(header[2])
        texts.append(data[pos : pos + size].decode("utf-8", errors="replace"))
        pos += size + 1
    return texts


def import_names(text: str, provider_re: re.Pattern[str] | None = None) -> set[str]:
    """Return the top-level names ``text`` imports or names in a module string.

    Covers ``from a import``, every name of ``import a, b.c as d``, quoted
    ``"openbb_x.y"`` strings (``mock.patch``, ``import_module``) and, given
    ``provider_re``, quoted provider names as ``provider:<name>`` tokens.
    """
    names = set(_FROM_RE.findall(text))
    for match in _IMPORT_RE.findall(text):
        for part in match.split(","):
            words = part.split()
            name = words[0].split(".", 1)[0] if words else ""
            if name.isidentifier():
                names.add(name)
    names.update(_QUOTED_MODULE_RE.findall(text))
    if provider_re is not None:
        names.update(PROVIDER_PREFIX + name for name in provider_re.findall(text))
    return names


def provider_names(directory: Path) -> set[str]:
    """Return the names a provider package registers (entry points + its dir)."""
    return _provider_names(SourceTree.of(directory.parent), directory.name)


def _provider_names(source: SourceTree, rel: str) -> set[str]:
    names = {rel.rsplit("/", 1)[-1]}
    text = source.read(f"{rel}/pyproject.toml")
    if text is None:
        return names
    for section in _PROVIDER_SECTION_RE.findall(text):
        names.update(_ENTRY_NAME_RE.findall(section))
    return names


def provider_token(path: str) -> str | None:
    """Return the ``provider:<dir>`` token of a changed provider file.

    Any non-test file under the provider root counts, including its
    ``pyproject.toml`` (an entry-point rename changes what ``provider="..."``
    loads). A provider's tests do not propagate.
    """
    root = package_root(path)
    if not root or not root.startswith("openbb_platform/providers/"):
        return None
    if is_test_only(path):
        return None
    return PROVIDER_PREFIX + root.rsplit("/", 1)[1]


@dataclass
class PackageGraph:
    """Static import graph between ``openbb_platform`` packages.

    ``owner`` maps each top-level import name a package provides to its
    package root; ``src`` maps that module to the top-level names its own
    files import; ``uses`` maps each package root to every name any of its
    files (library, tests, conftest) imports, plus a ``provider:<dir>`` token
    for each provider it names in a string (``provider="fmp"``).
    """

    owner: dict[str, str]
    src: dict[str, set[str]]
    uses: dict[str, set[str]]


def base_provider_aliases(repo: Path, rev: str) -> dict[str, str]:
    """Return ``{provider name: dir}`` for the providers at git ``rev``.

    Read through git, so providers the head deleted or renamed still count.
    """
    prefix = "openbb_platform/providers/"
    aliases: dict[str, str] = {}
    listing = git(repo, "ls-tree", "--name-only", rev, prefix, check=False)
    for entry in listing.splitlines():
        directory = entry.rstrip("/").rsplit("/", 1)[-1]
        if not directory:
            continue
        text = git(
            repo, "show", f"{rev}:{prefix}{directory}/pyproject.toml", check=False
        )
        if not text:
            continue
        names = {directory}
        for section in _PROVIDER_SECTION_RE.findall(text):
            names.update(_ENTRY_NAME_RE.findall(section))
        aliases.update(dict.fromkeys(names, directory))
    return aliases


def package_graph(
    tree: Path | SourceTree, base_aliases: dict[str, str] | None = None
) -> PackageGraph:
    """Scan every package under ``tree/openbb_platform`` for its imports.

    ``base_aliases`` (``base_provider_aliases``) adds the provider names of the
    merge base; the head's names win a clash.
    """
    source = SourceTree.of(tree)
    graph = PackageGraph({}, {}, {})
    dirs = ["openbb_platform/core"]
    for parent in _PACKAGE_PARENTS:
        base = parent.rstrip("/")
        if source.is_dir(base):
            dirs += [f"{base}/{name}" for name in source.children(base)]
    dirs = [d for d in dirs if source.is_file(f"{d}/pyproject.toml")]
    # Providers load through entry points, so ``provider="fmp"`` is a use.
    alias: dict[str, str] = dict(base_aliases or {})
    for directory in dirs:
        parent, _, name = directory.rpartition("/")
        if parent.endswith("/providers"):
            alias.update(dict.fromkeys(_provider_names(source, directory), name))
    provider_re = None
    if alias:
        alternatives = "|".join(re.escape(name) for name in sorted(alias))
        provider_re = re.compile(rf"""["']({alternatives})["']""")
    for root in dirs:
        uses: set[str] = set()
        for path in source.python_files(root):
            names = {
                (
                    PROVIDER_PREFIX + alias[name[len(PROVIDER_PREFIX) :]]
                    if name.startswith(PROVIDER_PREFIX)
                    else name
                )
                for name in import_names(source.read(path) or "", provider_re)
            }
            uses |= names
            module = path[len(root) + 1 :].split("/", 1)[0]
            if module not in _NOT_MODULES and source.is_file(
                f"{root}/{module}/__init__.py"
            ):
                graph.owner.setdefault(module, root)
                # A provider mention is a direct use only: core naming "fmp"
                # in a default must not make every package depend on fmp.
                graph.src.setdefault(module, set()).update(
                    name for name in names if not name.startswith(PROVIDER_PREFIX)
                )
        graph.uses[root] = uses
    return graph


def dependent_packages(graph: PackageGraph, modules: set[str]) -> set[str]:
    """Return the package roots that import ``modules``, transitively.

    A package any of whose files imports a changed module runs its suite. A
    module whose own code imports a changed module counts as changed too, so
    packages built on it run as well; sibling modules of the same package
    (``openbb_core`` beside ``openbb_core_journal``) do not.
    """
    changed = set(modules)
    grew = True
    while grew:
        added = {
            module
            for module, names in graph.src.items()
            if module not in changed and names & changed
        }
        changed |= added
        grew = bool(added)
    return {root for root, names in graph.uses.items() if names & changed}


def script_test_roots(tree: Path | SourceTree, paths: list[str]) -> set[str]:
    """Return suite roots whose tests import or load a changed ``scripts/`` file."""
    stems = {
        Path(path).stem
        for path in paths
        if path.startswith("scripts/")
        and not path.startswith("scripts/tests/")
        and path.endswith(".py")
    }
    if not stems:
        return set()
    names = "|".join(re.escape(stem) for stem in sorted(stems))
    pattern = re.compile(
        rf"\b(?:from|import)[ \t]+(?:scripts\.)?(?:{names})\b|\b(?:{names})\.py\b"
    )
    roots: set[str] = set()
    source = SourceTree.of(tree)
    for top in ("openbb_platform", "Analysis", "scripts"):
        if not source.is_dir(top):
            continue
        for path in source.python_files(top):
            parts = path.split("/")
            name = parts[-1]
            if "tests" not in parts or not (
                name.startswith("test_") or name == "conftest.py"
            ):
                continue
            text = source.read(path)
            if text is None:
                continue
            root = suite_root(path)
            if root and pattern.search(text):
                roots.add(root)
    return roots


def affected_test_packages(
    tree: Path | SourceTree,
    paths: list[str],
    base_aliases: dict[str, str] | None = None,
) -> list[str]:
    """Return changed packages plus their importers and the scripts' tests.

    A change inside ``openbb_core`` reaches every package, so it runs every
    suite; ``openbb_core_journal`` or a provider reaches only its importers.
    Pass ``SourceTree.from_git`` so untracked or generated files and local
    edits cannot change the selection (#1474).
    """
    source = SourceTree.of(tree)
    paths = [path for path in paths if not is_skipped_doc(path)]
    roots = set(changed_test_packages(paths))
    modules = {module for path in paths if (module := _module_of(path))}
    modules |= {token for path in paths if (token := provider_token(path))}
    everything = any(is_global_config(path) for path in paths)
    if modules or everything:
        graph = package_graph(source, base_aliases)
        roots |= dependent_packages(graph, modules)
        if everything:
            roots |= set(graph.uses) | set(EXTRA_SUITES)
    roots |= script_test_roots(source, paths)
    if any(root.startswith("openbb_platform/") for root in roots):
        roots.update(SHARED_SUITES)
    return sorted(roots)


def suite_dir(root: str) -> str:
    """Return the tests directory pytest runs for a package root."""
    return root if root.endswith("/tests") else f"{root}/tests"


def remap_editable_lines(lines: list[str]) -> list[str]:
    """Return the ``openbb_platform/...`` dirs named by editable ``.pth`` lines."""
    out: list[str] = []
    for line in lines:
        text = line.strip().replace("\\", "/").rstrip("/")
        if not text or text.startswith(("#", "import")):
            continue
        _, sep, rest = text.partition("/openbb_platform/")
        rel = f"openbb_platform/{rest}"
        if sep and rest and rel not in out:
            out.append(rel)
    return out


def editable_package_dirs(python: Path) -> list[str]:
    """Return the repo-relative package dirs ``python``'s venv has editable."""
    venv = python.parent.parent
    lines: list[str] = []
    for pth in sorted(
        [
            *venv.glob("Lib/site-packages/*.pth"),
            *venv.glob("lib/python*/site-packages/*.pth"),
        ]
    ):
        lines += pth.read_text(encoding="utf-8", errors="replace").splitlines()
    return remap_editable_lines(lines)


def portfolio_python(repo: Path) -> Path | str:
    """Return the main checkout's ``.venv_portfolio`` interpreter or a reason."""
    override = os.environ.get("LOCAL_CI_PORTFOLIO_PYTHON")
    if override:
        path = Path(override)
    else:
        common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        path = Path(common).parent / ".venv_portfolio" / BIN / f"python{EXE}"
    if path.is_file():
        return path
    return (
        f"no portfolio interpreter at {path} "
        "(create .venv_portfolio per CLAUDE.md or set LOCAL_CI_PORTFOLIO_PYTHON)"
    )


def isolated_test_env(
    base: dict[str, str], home: Path, pythonpath: list[str], report: Path
) -> dict[str, str]:
    """Return ``base`` with temp homes, dead DB/MySQL settings and a fake key."""
    env = {k: v for k, v in base.items() if k != "FMP_CACHED_TESTS_ALLOW_REAL_DB"}
    settings = home / ".openbb_platform"
    settings.mkdir(parents=True, exist_ok=True)
    fake = {"fmp_api_key": "MOCK_API_KEY", "fmp_cached_api_key": "MOCK_API_KEY"}
    (settings / "user_settings.json").write_text(
        json.dumps({"credentials": fake}), encoding="utf-8"
    )
    dummy = {"HOST": "127.0.0.1", "PORT": "1", "USER": "nobody", "PASSWORD": "x"}
    for prefix in ("DB", "MYSQL"):
        env.update({f"{prefix}_{name}": value for name, value in dummy.items()})
    env["DB_NAME"] = env["MYSQL_DATABASE"] = "nonexistent"
    # Backstop for clients the plugin cannot patch (libcurl, Proactor
    # ConnectEx): every proxy-aware HTTP stack goes to a dead loopback port.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env[name] = env[name.lower()] = DEAD_PROXY
    env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
    env["HOME"] = env["USERPROFILE"] = str(home)
    env["APPDATA"] = str(home / "AppData" / "Roaming")
    env["LOCALAPPDATA"] = str(home / "AppData" / "Local")
    env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    env["LOCAL_CI_PYTEST_REPORT"] = str(report)
    return env


@dataclass
class SuiteRun:
    """Outcome of one package's pytest run, as the injected plugin reports it."""

    passed: int = 0
    skipped: int = 0
    failed: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    seconds: float = 0.0
    collected: int = 0
    exitstatus: int = 0
    messages: dict[str, str] = field(default_factory=dict)


def load_suite_report(path: Path, returncode: int) -> SuiteRun:
    """Read the plugin's JSON report; a missing or aborted run is a failure."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return SuiteRun(failed=[f"<pytest exit {returncode}, no report>"])
    run = SuiteRun(
        passed=int(data.get("passed", 0)),
        skipped=int(data.get("skipped", 0)),
        failed=list(data.get("failed", [])),
        blocked=list(data.get("blocked", [])),
        collected=int(data.get("collected", 0)),
        exitstatus=int(data.get("exitstatus", returncode)),
        messages=dict(data.get("messages", {})),
    )
    if run.exitstatus in (2, 3, 4):  # interrupted, internal error, usage error
        run.failed.append(f"<pytest exit {run.exitstatus}>")
    elif returncode != run.exitstatus:
        # The report was written, then the process hung at shutdown (timeout,
        # 124) or crashed: the session's own status cannot be trusted.
        run.failed.append(f"<pytest exit {returncode}>")
    return run


NO_TESTS_COLLECTED = 5


def needs_base_run(run: SuiteRun) -> bool:
    """Return True when head's outcome needs the merge base to judge it."""
    return bool(run.failed) or run.exitstatus == NO_TESTS_COLLECTED


def new_failures(
    base: dict[str, SuiteRun], head: dict[str, SuiteRun]
) -> dict[str, list[str]]:
    """Return, per package, head failures that did not fail on the base.

    An aborted head session (``<pytest exit N...>``) is never excused by the
    base: the suite did not run, so the gate cannot pass on it. Exit 5 (no
    tests collected) fails when the base collected tests in the same suite.
    """
    out = {}
    for root, run in head.items():
        before = set(base[root].failed) if root in base else set()
        new = [
            nodeid
            for nodeid in run.failed
            if nodeid not in before or nodeid.startswith("<pytest exit")
        ]
        if (
            run.exitstatus == NO_TESTS_COLLECTED
            and root in base
            and base[root].collected > 0
        ):
            new.append(
                f"<pytest exit 5: no tests collected; base collected "
                f"{base[root].collected}>"
            )
        if new:
            out[root] = new
    return out


def changed_failures(
    base: dict[str, SuiteRun], head: dict[str, SuiteRun]
) -> dict[str, list[str]]:
    """Return tests failing on both sides whose first failure line differs."""
    out = {}
    for root, run in head.items():
        if root not in base:
            continue
        before = base[root].messages
        changed = [
            nodeid
            for nodeid in run.failed
            if nodeid in base[root].failed
            and nodeid in before
            and nodeid in run.messages
            and before[nodeid] != run.messages[nodeid]
        ]
        if changed:
            out[root] = changed
    return out


def unit_test_result(
    key: str, head: dict[str, SuiteRun], base: dict[str, SuiteRun]
) -> Result:
    """Return PASS unless head has failures the merge base does not have."""
    new = new_failures(base, head)
    n_new = sum(len(ids) for ids in new.values())
    passed = sum(run.passed for run in head.values())
    skipped = sum(run.skipped for run in head.values())
    failed = sum(len(run.failed) for run in head.values())
    summary = (
        f"{len(head)} packages: {passed} passed, {skipped} skipped, "
        f"{failed} failed ({failed - n_new} pre-existing, {n_new} new)"
    )
    blocked = sorted({host for run in head.values() for host in run.blocked})
    if blocked:
        summary += f"; blocked network: {', '.join(blocked)}"
    lines = [summary]
    for root, run in head.items():
        lines.append(
            f"  {root}: {run.passed} passed, {len(run.failed)} failed, "
            f"{len(new.get(root, []))} new ({run.seconds:.0f}s"
            + (f"; base {base[root].seconds:.0f}s)" if root in base else ")")
        )
    if new:
        lines.append("New failures (not failing on the merge base):")
        lines += [f"  {nodeid}" for ids in new.values() for nodeid in ids]
    changed = changed_failures(base, head)
    if changed:
        lines.append("Changed failures (failing on both, new message; not gating):")
        for root, ids in changed.items():
            for nodeid in ids:
                lines.append(f"  {nodeid}")
                lines.append(f"    base: {base[root].messages[nodeid]}")
                lines.append(f"    head: {head[root].messages[nodeid]}")
    return Result(key, FAIL if new else PASS, "\n".join(lines))


def _recorder_plugins(ctx: Context, python: Path) -> Path:
    """Install the cassette plugins once into a cached ``--target`` dir."""
    spec = "\n".join([str(python), *RECORDER_PLUGINS])
    target = ctx.cache / "pp" / hashlib.sha256(spec.encode()).hexdigest()[:10]
    stamp = target / ".local-ci-ready"
    if stamp.exists():
        return target
    shutil.rmtree(target, ignore_errors=True)
    argv = [str(python), "-m", "pip", "install", "--no-deps", "--target"]
    code, out = run_cmd(
        [*argv, str(target), *RECORDER_PLUGINS], cwd=ctx.cache, env=ctx.env()
    )
    if code != 0:
        raise LocalCiError(f"pytest plugins: {_tail(out, 10)}")
    stamp.write_text(spec, encoding="utf-8")
    return target


UNIT_WORKERS_ENV = "LOCAL_CI_UNIT_WORKERS"
_LOG_LOCK = threading.Lock()
_OPENBB_PACKAGE = "openbb_platform/core/openbb"


def unit_workers(env: dict[str, str] | None = None) -> int:
    """Return the suite pool size: ``LOCAL_CI_UNIT_WORKERS`` or CPUs / 2."""
    raw = (os.environ if env is None else env).get(UNIT_WORKERS_ENV, "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError as exc:
            raise LocalCiError(f"{UNIT_WORKERS_ENV}={raw!r} is not an integer") from exc
    return max(1, (os.cpu_count() or 2) // 2)


def run_pool(
    tasks: dict[str, Callable[[], SuiteRun]], workers: int
) -> dict[str, SuiteRun]:
    """Run ``tasks`` on at most ``workers`` threads, keeping the key order.

    A task that raises becomes an aborted suite (never excused by the base),
    so a crash in one suite cannot drop it from the verdict.
    """

    def guarded(key: str) -> SuiteRun:
        try:
            return tasks[key]()
        except Exception as exc:  # noqa: BLE001  pylint: disable=broad-except
            detail = "".join(traceback.format_exception_only(type(exc), exc)).strip()
            return SuiteRun(failed=[f"<pytest exit 127: local CI error: {detail}>"])

    if workers <= 1 or len(tasks) <= 1:
        return {key: guarded(key) for key in tasks}
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="suite")
    try:
        futures = {key: pool.submit(guarded, key) for key in tasks}
        return {key: future.result() for key, future in futures.items()}
    finally:
        # On an interrupt, drop queued suites instead of waiting for them.
        pool.shutdown(wait=False, cancel_futures=True)


def private_openbb(tree: Path, home: Path) -> Path | None:
    """Copy ``tree``'s ``openbb`` package under ``home``; return its parent.

    ``import openbb`` auto-builds into its own directory, rewriting
    ``assets/reference.json`` and ``package/*.py``. Each suite imports its
    own copy (first on ``PYTHONPATH``), so concurrent suites never read
    another suite's half-written build or race on the checkout's files.
    """
    src = tree / _OPENBB_PACKAGE
    if not (src / "__init__.py").is_file():
        return None
    parent = home / "pkgs"
    shutil.copytree(
        src,
        parent / "openbb",
        ignore=shutil.ignore_patterns("__pycache__", ".build.lock"),
    )
    return parent


def _append_log(ctx: Context, text: str) -> None:
    log = ctx.work / "logs" / "portfolio-unit-tests.log"
    with _LOG_LOCK:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as handle:
            handle.write(text)


def _progress(text: str) -> None:
    with _LOG_LOCK:
        sys.stdout.write(f"   {text}\n")
        sys.stdout.flush()


def warm_openbb(ctx: Context, python: Path, tree: Path, paths: list[str]) -> str:
    """Build ``tree``'s ``openbb`` package once, before suites copy it."""
    if not (tree / _OPENBB_PACKAGE / "__init__.py").is_file():
        return ""
    home = Path(tempfile.mkdtemp(prefix="ut-warm-", dir=ctx.work))
    env = isolated_test_env(ctx.env(), home, paths, home / "unused.json")
    start = time.monotonic()
    code, out = run_cmd(
        [str(python), "-c", "import openbb"],
        cwd=tree,
        env=env,
        timeout=900,
        own_console=True,
    )
    _append_log(ctx, f"## {tree.name} warm openbb build (exit {code})\n{out}\n")
    seconds = time.monotonic() - start
    _progress(f"{tree.name} openbb warm build: exit {code} ({seconds:.0f}s)")
    if code != 0:
        return f"{tree.name}: openbb warm build exit {code}; each suite builds its own"
    return f"{tree.name}: openbb warm build {seconds:.0f}s"


def base_rerun_ids(run: SuiteRun) -> list[str]:
    """Return head's real failing node ids (not ``<pytest exit ...>`` markers)."""
    return [nodeid for nodeid in run.failed if not nodeid.startswith("<")]


def base_rerun_targets(tree: Path, ids: list[str]) -> list[str]:
    """Return the files (or dirs) of ``ids`` that exist in ``tree``, in order."""
    targets: list[str] = []
    for nodeid in ids:
        path = nodeid.split("::", 1)[0]
        if path not in targets and (tree / path).exists():
            targets.append(path)
    return targets


def base_plan(run: SuiteRun) -> str | None:
    """Return what the merge base must run for a head suite.

    ``"select"``: re-run only head's failing node ids, never the whole suite.
    ``"collect"``: head collected nothing (exit 5); the base only needs
    ``--collect-only`` to say whether it had tests. ``None``: no base run.
    """
    if base_rerun_ids(run):
        return "select"
    if run.exitstatus == NO_TESTS_COLLECTED:
        return "collect"
    return None


def run_unit_suite(  # pylint: disable=too-many-arguments,too-many-locals
    ctx: Context,
    python: Path,
    tree: Path,
    root: str,
    paths: list[str],
    *,
    select: list[str] | None = None,
    collect_only: bool = False,
) -> SuiteRun:
    """Run one package's unit tests in ``tree`` with the isolated environment.

    Each run gets its own temp HOME, report file and ``openbb`` copy.
    ``select`` runs only those node ids (relative to ``tree``; ids whose file
    is missing in ``tree`` are skipped); ``collect_only`` only counts tests.
    """
    home = Path(tempfile.mkdtemp(prefix="ut-", dir=ctx.work))
    pythonpath = [*paths]
    if root.startswith("openbb_platform/"):
        pythonpath.append(str(tree / root))
    elif root == "cli/tests":
        pythonpath.append(str(tree / "cli"))
    private = private_openbb(tree, home)
    if private:
        pythonpath.insert(0, str(private))
    report = home / "pytest-report.json"
    env = isolated_test_env(ctx.env(), home, pythonpath, report)
    targets = [suite_dir(root)]
    if select is not None:
        targets = base_rerun_targets(tree, select)
        if not targets:
            return SuiteRun()
        selection = home / "select.json"
        selection.write_text(json.dumps(select), encoding="utf-8")
        env["LOCAL_CI_PYTEST_SELECT"] = str(selection)
    argv = [str(python), "-m", "pytest", *targets, "-q", "-m"]
    argv += [UNIT_TEST_MARKS, "-p", "local_ci_pytest_plugin", "-p", "no:cacheprovider"]
    argv += ["--continue-on-collection-errors"]
    if collect_only:
        argv.append("--collect-only")
    start = time.monotonic()
    code, out = run_cmd(
        argv, cwd=tree, env=env, timeout=UNIT_SUITE_TIMEOUT, own_console=True
    )
    mode = "collect" if collect_only else "all" if select is None else "failed ids"
    _append_log(ctx, f"## {tree.name} {root} [{mode}] (exit {code})\n{out}\n")
    run = load_suite_report(report, code)
    run.seconds = time.monotonic() - start
    _progress(
        f"{tree.name} {root} [{mode}]: exit {code}, {run.passed} passed, "
        f"{len(run.failed)} failed, {run.seconds:.0f}s"
    )
    return run


def tree_status(tree: Path) -> set[str]:
    """Return the ``git status --porcelain`` lines of ``tree``."""
    completed = subprocess.run(  # noqa: S603
        ["git", "status", "--porcelain", "--untracked-files=all"],  # noqa: S607
        cwd=tree,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return set(completed.stdout.splitlines())


def run_suites(
    tasks: dict[str, Callable[[], SuiteRun]], tree: Path, workers: int
) -> tuple[dict[str, SuiteRun], list[str]]:
    """Run suites in the pool; return the runs and files they left changed."""
    before = tree_status(tree)
    runs = run_pool(tasks, workers)
    return runs, sorted(tree_status(tree) - before)


def longest_first(roots: list[str], path: Path) -> list[str]:
    """Order ``roots`` by their last recorded duration, longest first.

    Starting the slowest suites first keeps the pool's makespan close to the
    longest suite. Unknown suites count as slow (they start early).
    """
    try:
        seconds = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        seconds = {}
    if not isinstance(seconds, dict):
        seconds = {}
    return sorted(roots, key=lambda root: -float(seconds.get(root, 1e9)))


def save_durations(path: Path, runs: dict[str, SuiteRun]) -> None:
    """Merge the head runs' durations into the cache ``longest_first`` reads."""
    try:
        seconds = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        seconds = {}
    if not isinstance(seconds, dict):
        seconds = {}
    seconds.update({root: round(run.seconds, 1) for root, run in runs.items()})
    path.write_text(json.dumps(seconds, indent=1, sort_keys=True), encoding="utf-8")


def no_suite_result(key: str, changed: list[str]) -> Result:
    """Return the result when no suite ran: FAIL if code changed.

    A changed ``.py`` file that no suite covers (outside
    ``NO_SUITE_ALLOWED_PREFIXES`` and test-only paths) is a mapping gap, not
    evidence that nothing needs testing.
    """
    sources = unmapped_sources(changed)
    if sources:
        return Result(
            key,
            FAIL,
            "no unit-test suite mapped for changed sources: " + ", ".join(sources[:10]),
        )
    return Result(key, PASS, "no changed package has a unit-test suite")


def unit_test_selection(
    repo: Path, base: str, head: str
) -> tuple[list[str], list[str]]:
    """Return ``(changed paths, suite roots)`` for ``base...head``.

    Reads only git: the diff from the merge base and ``head``'s committed
    files. Files earlier jobs generate in the shared run tree, and a dirty
    working tree, cannot change which suites run (#1474).
    """
    changed = changed_paths(repo, base, head)
    merge_base = git(repo, "merge-base", base, head)
    source = SourceTree.from_git(repo, head)
    roots = [
        root
        for root in affected_test_packages(
            source, changed, base_provider_aliases(repo, merge_base)
        )
        if source.is_dir(suite_dir(root))
    ]
    return changed, roots


def _portfolio_unit_tests(  # pylint: disable=too-many-locals
    ctx: Context, sel: Selected
) -> Result:
    """Run affected suites on head in a pool; re-run head's failures on the base."""
    changed, roots = unit_test_selection(ctx.repo, ctx.base, ctx.head)
    merge_base = git(ctx.repo, "merge-base", ctx.base, ctx.head)
    if not roots:
        return no_suite_result(sel.key, changed)
    gaps = unmapped_sources(changed, skip_global=True)
    python = portfolio_python(ctx.repo)
    if isinstance(python, str):
        return Result(sel.key, NOT_REPRODUCIBLE, python)
    workers = unit_workers()
    plugin_dir = ctx.work / "ut-plugin"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_PYTEST_PLUGIN, plugin_dir / _PYTEST_PLUGIN.name)
    plugins = [str(plugin_dir), str(_recorder_plugins(ctx, python))]
    editable = editable_package_dirs(python)

    def paths(tree: Path) -> list[str]:
        # Shadow the venv's editable installs (main checkout) with ``tree``.
        return plugins + [str(tree / rel) for rel in editable if (tree / rel).is_dir()]

    _progress(f"{len(roots)} suites on {workers} workers: {', '.join(roots)}")
    notes = [warm_openbb(ctx, python, ctx.tree, paths(ctx.tree))]
    suite = functools.partial(run_unit_suite, ctx, python)
    durations = ctx.cache / "unit-suite-seconds.json"
    head, touched = run_suites(
        {
            r: functools.partial(suite, ctx.tree, r, paths(ctx.tree))
            for r in longest_first(roots, durations)
        },
        ctx.tree,
        workers,
    )
    head = {root: head[root] for root in roots}
    save_durations(durations, head)
    base: dict[str, SuiteRun] = {}
    plans = {root: plan for root, run in head.items() if (plan := base_plan(run))}
    if plans:
        with checkout(ctx.repo, merge_base, ctx.work / "ut-base") as tree:
            notes.append(warm_openbb(ctx, python, tree, paths(tree)))
            tasks: dict[str, Callable[[], SuiteRun]] = {
                root: functools.partial(
                    suite,
                    tree,
                    root,
                    paths(tree),
                    select=base_rerun_ids(head[root]) if plan == "select" else None,
                    collect_only=plan == "collect",
                )
                for root, plan in plans.items()
                if (tree / suite_dir(root)).is_dir()
            }
            base, base_touched = run_suites(tasks, tree, workers)
            touched += [f"base {line}" for line in base_touched]
    result = unit_test_result(sel.key, head, base)
    if gaps:
        result.status = FAIL
        result.detail += (
            "\nno unit-test suite mapped for changed sources: " + ", ".join(gaps[:10])
        )
    (ctx.cache / "last-unit-runs.json").write_text(
        json.dumps(
            {
                "workers": workers,
                "head": {root: run.__dict__ for root, run in head.items()},
                "base": {root: run.__dict__ for root, run in base.items()},
            },
            indent=1,
        ),
        encoding="utf-8",
    )
    notes = [note for note in notes if note]
    if touched:
        notes.append(
            f"tests left {len(touched)} changed files in the shared checkout: "
            + "; ".join(touched[:10])
        )
    if notes:
        result.detail += "\n" + "\n".join(f"  note: {note}" for note in notes)
    return result


RUNNERS: dict[tuple[str, str], Callable[[Context, Selected], Result]] = {
    ("portfolio-mcp-coverage", "compare-portfolio-inventories"): _compare_inventories,
    ("portfolio-mcp-coverage", "verify-workspace-contract"): _workspace_contract,
    ("general-linting", "code-linting"): _code_linting,
    ("general-linting", "markdown-link-check"): _markdown_lint,
    ("general-linting", "json-yaml-validate"): _json_yaml,
    ("portfolio-unit-tests", "changed-packages"): _portfolio_unit_tests,
    ("portfolio-intel-closes-syntax", "check-closes-syntax"): lambda ctx, sel: _rekey(
        run_closes_syntax(ctx.tree, ctx.head_branch, ctx.pr_body), sel
    ),
    ("pr_description", "pr-description"): lambda ctx, sel: _rekey(
        run_pr_description(ctx.pr_body), sel
    ),
    ("portfolio-intel-auto-close-tests", "fixtures"): _bash_script_job(
        ".github/scripts/test-auto-close-cited-issues.sh"
    ),
    ("dual-mcp-lock", "lock-check"): _lock_check,
    ("portfolio-mcp-coverage", "reject-unsupported-interpreter"): _reject_314,
    ("portfolio-mcp-coverage", "replay-portfolio-profile"): _replay_profile,
    ("browser-test-harness", "standalone-harness"): _harness_job,
    ("browser-test-harness", "fixture-drift-check"): _harness_job,
    ("backtest-tests", "tests"): _backtest_tests,
}


def _rekey(result: Result, sel: Selected) -> Result:
    result.key = sel.key
    return result


def _not_reproducible_reason(sel: Selected) -> str:
    job = sel.workflow.jobs.get(sel.job_id) or {}
    uses = sorted(
        {
            str(s.get("uses", "")).split("@", maxsplit=1)[0]
            for s in job.get("steps") or []
            if s.get("uses")
        }
    )
    runs_on = job.get("runs-on", "?")
    return f"no local runner (runs-on {runs_on}; uses {', '.join(uses) or 'none'})"


def run_job(ctx: Context, sel: Selected) -> Result:
    """Run one selected job and time it."""
    if not sel.triggered:
        return Result(sel.key, SKIPPED, sel.reason)
    runner = RUNNERS.get((sel.workflow.stem, sel.job_id))
    if runner is None:
        return Result(sel.key, NOT_REPRODUCIBLE, _not_reproducible_reason(sel))
    start = time.monotonic()
    try:
        result = runner(ctx, sel)
    except LocalCiError as exc:
        result = Result(sel.key, FAIL, redact(str(exc)))
    except Exception as exc:  # noqa: BLE001  pylint: disable=broad-except
        # Never exit silently: an unexpected crash is this job's FAIL.
        tail = _tail("".join(traceback.format_exception(exc)), 15)
        result = Result(sel.key, FAIL, redact(f"local CI crashed: {exc!r}\n{tail}"))
    except KeyboardInterrupt:
        result = Result(
            sel.key,
            FAIL,
            "interrupted (Ctrl+C/Ctrl+Break or a console control event); "
            "gate NOT passed",
        )
        result.seconds = time.monotonic() - start
        raise JobInterrupted(result) from None
    result.seconds = time.monotonic() - start
    return result


@contextlib.contextmanager
def break_raises_interrupt() -> Iterator[None]:
    """Turn Ctrl+Break (Windows ``SIGBREAK``) into ``KeyboardInterrupt``.

    Python's default ``SIGBREAK`` action ends the process at once, with no
    report; raising lets the current job report FAIL and the table print.
    """
    sigbreak = getattr(signal, "SIGBREAK", None)
    if sigbreak is None or threading.current_thread() is not threading.main_thread():
        yield
        return

    def interrupt(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    previous = signal.signal(sigbreak, interrupt)
    try:
        yield
    finally:
        signal.signal(sigbreak, previous)


def _unallowed_not_reproducible(
    results: list[Result], allow: list[str] | None
) -> list[str]:
    patterns = allow or []
    return [
        r.key
        for r in results
        if r.status == NOT_REPRODUCIBLE
        and not any(key_matches(r.key, p) for p in patterns)
    ]


def exit_code(
    results: list[Result], allow_not_reproducible: list[str] | None = None
) -> int:
    """Return 1 on any FAIL, 2 on un-allowed NOT-REPRODUCIBLE, else 0."""
    if any(r.status == FAIL for r in results):
        return 1
    return 2 if _unallowed_not_reproducible(results, allow_not_reproducible) else 0


def not_reproducible_summary(
    results: list[Result], allow_not_reproducible: list[str] | None = None
) -> str:
    """Return a summary line naming un-allowed NOT-REPRODUCIBLE jobs, or ''."""
    keys = _unallowed_not_reproducible(results, allow_not_reproducible)
    if not keys:
        return ""
    return (
        f"NOT-REPRODUCIBLE (gate NOT passed, exit 2): {', '.join(keys)}. "
        "Run them in CI/docker, or pass --allow-not-reproducible KEY to accept."
    )


def render_table(results: list[Result]) -> str:
    """Return a fixed-width PASS/FAIL table (first detail line per job)."""
    width = max([len(r.key) for r in results] + [3])
    lines = [f"{'JOB':<{width}}  {'STATUS':<16}  {'TIME':>7}  DETAIL"]
    for r in results:
        first = (r.detail.splitlines() or [""])[0][:110]
        lines.append(f"{r.key:<{width}}  {r.status:<16}  {r.seconds:>6.0f}s  {first}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument(
        "--base", default="origin/portfolio", help="base ref (default origin/portfolio)"
    )
    parser.add_argument(
        "--base-branch", help="branch name for filters (default: --base without remote)"
    )
    parser.add_argument("--head", default="HEAD")
    parser.add_argument(
        "--head-branch", help="head branch name (default: current branch)"
    )
    parser.add_argument(
        "--include-worktree", action="store_true", help="test uncommitted changes too"
    )
    parser.add_argument("--merged-with", help="test head merged with this ref")
    parser.add_argument("--pr-body-file", type=Path)
    parser.add_argument(
        "--jobs", action="append", default=[], help="comma-separated job keys/globs"
    )
    parser.add_argument(
        "--allow-not-reproducible",
        action="append",
        default=[],
        metavar="KEY",
        help=(
            "job allowed to be NOT-REPRODUCIBLE (repeatable): job id, "
            "stem, stem:job[matrix] key or glob, e.g. "
            "markdown-link-check or 'general-linting:*'"
        ),
    )
    parser.add_argument(
        "--list", action="store_true", help="only show the job selection"
    )
    parser.add_argument(
        "--cache-dir", type=Path, help="default <repo>/.dev-cycle/local-ci"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:  # pylint: disable=too-many-locals
    """Select, run and report the pull-request jobs."""
    # A native crash of this process shows in Git Bash only as exit 127 (an
    # NTSTATUS it cannot map); dump the Python stacks to stderr first.
    faulthandler.enable()
    args = _parse_args(argv)
    repo = Path(git(args.repo, "rev-parse", "--show-toplevel"))
    base = git(repo, "rev-parse", "--verify", f"{args.base}^{{commit}}")
    base_branch = args.base_branch or re.sub(r"^(refs/remotes/)?[^/]+/", "", args.base)
    head_branch = args.head_branch or git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    head = (
        snapshot_worktree(repo)
        if args.include_worktree
        else git(repo, "rev-parse", "--verify", args.head)
    )
    body = args.pr_body_file.read_text(encoding="utf-8") if args.pr_body_file else None
    patterns = [p.strip() for group in args.jobs for p in group.split(",") if p.strip()]
    cache = (args.cache_dir or repo / ".dev-cycle" / "local-ci").resolve()
    cache.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="local-ci-"))
    try:
        with contextlib.ExitStack() as stack:
            if args.merged_with:
                head, tree = stack.enter_context(
                    merged_snapshot(repo, head, args.merged_with)
                )
            else:
                tree = stack.enter_context(checkout(repo, head, work / "head"))
            changed = changed_paths(repo, base, head)
            workflows = load_workflows(tree / ".github" / "workflows")
            selected = filter_jobs(
                select_jobs(
                    workflows,
                    base_branch=base_branch,
                    changed=changed,
                    head_branch=head_branch,
                ),
                patterns,
            )
            sys.stdout.write(
                f"base {base_branch} {base[:10]}  head {head_branch} {head[:10]}  changed {len(changed)}\n"
            )
            if args.list:
                for sel in selected:
                    sys.stdout.write(
                        f"{'RUN ' if sel.triggered else 'skip'}  {sel.key}  {sel.reason}\n"
                    )
                return 0
            ctx = Context(
                repo, tree, work, cache, base, head, base_branch, head_branch, body
            )
            results = []
            with break_raises_interrupt():
                for sel in selected:
                    sys.stdout.write(f"-> {sel.key}\n")
                    sys.stdout.flush()
                    try:
                        results.append(run_job(ctx, sel))
                    except JobInterrupted as exc:
                        results.append(exc.result)
                        break
            report = [r.__dict__ for r in results]
            (cache / "last-report.json").write_text(
                json.dumps(report, indent=2), encoding="utf-8"
            )
            sys.stdout.write(render_table(results) + "\n")
            for r in results:
                if r.status == FAIL:
                    sys.stdout.write(f"\n--- {r.key} ---\n{r.detail}\n")
            allow = list(args.allow_not_reproducible)
            summary = not_reproducible_summary(results, allow)
            if summary:
                sys.stdout.write("\n" + summary + "\n")
            return exit_code(results, allow)
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
