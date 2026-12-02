"""Unit tests for ``scripts/local_ci.py`` (#1275 local CI-equivalent gate).

Fake workflow YAML and throwaway git repositories only: nothing here reads the
real workflows, installs packages, or touches the network.
"""

from __future__ import annotations

import functools
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import local_ci  # noqa: E402  pylint: disable=wrong-import-position

# ---------------------------------------------------------------------------
# Workflow and path-filter selection
# ---------------------------------------------------------------------------

FAKE_WORKFLOWS = {
    "lint.yml": """
        name: Lint
        on:
          pull_request:
            types: [opened, synchronize, edited]
        jobs:
          code:
            name: Code Linting
            runs-on: ubuntu-latest
            steps: [{run: "true"}]
        """,
    "mcp.yml": """
        name: MCP
        on:
          pull_request:
            branches:
              - portfolio
            paths:
              - "openbb_platform/**"
              - "third_party/workspace"
        jobs:
          replay:
            name: Replay (Python ${{ matrix.python-version }})
            runs-on: ubuntu-latest
            strategy:
              matrix:
                python-version: ["3.12", "3.13"]
            steps: [{run: "true"}]
        """,
    "ignore.yml": """
        on:
          pull_request:
            paths-ignore:
              - "docs/**"
        jobs:
          any:
            runs-on: ubuntu-latest
            steps: [{run: "true"}]
        """,
    "negate.yml": """
        on:
          pull_request:
            paths:
              - "src/**"
              - "!src/**/*.md"
        jobs:
          src:
            runs-on: ubuntu-latest
            steps: [{run: "true"}]
        """,
    "dispatch.yml": """
        on:
          workflow_dispatch:
        jobs:
          manual:
            runs-on: ubuntu-latest
            steps: [{run: "true"}]
        """,
    "harness.yml": """
        on:
          pull_request:
            branches: [portfolio, develop]
          workflow_dispatch:
        jobs:
          standalone:
            if: github.event_name == 'pull_request' || github.event.inputs.mode == 'standalone'
            runs-on: ubuntu-latest
            steps: [{run: "true"}]
          workspace:
            if: github.event_name == 'workflow_dispatch' && github.event.inputs.mode == 'workspace'
            runs-on: ubuntu-latest
            steps: [{run: "true"}]
        """,
    "closed-only.yml": """
        on:
          pull_request:
            types: [labeled]
        jobs:
          label:
            runs-on: ubuntu-latest
            steps: [{run: "true"}]
        """,
}


@pytest.fixture(name="workflows")
def _workflows(tmp_path: Path) -> list:
    """Write the fake workflow files and load them."""
    for name, body in FAKE_WORKFLOWS.items():
        (tmp_path / name).write_text(textwrap.dedent(body), encoding="utf-8")
    return local_ci.load_workflows(tmp_path)


def _triggered(workflows: list, base: str, changed: list[str]) -> dict[str, bool]:
    return {
        sel.key: sel.triggered
        for sel in local_ci.select_jobs(workflows, base_branch=base, changed=changed)
    }


def test_on_key_parsed_even_though_yaml_reads_it_as_true(workflows: list) -> None:
    """PyYAML turns ``on:`` into ``True``; the loader must still see triggers."""
    lint = next(wf for wf in workflows if wf.stem == "lint")
    assert "pull_request" in lint.triggers


def test_path_filter_and_branch_filter_select_jobs(workflows: list) -> None:
    """Jobs run only when base branch and changed paths match the filters."""
    got = _triggered(workflows, "portfolio", ["openbb_platform/x/a.py"])
    assert got["lint:code"] is True
    assert got["mcp:replay[3.12]"] is True
    assert got["mcp:replay[3.13]"] is True
    assert got["ignore:any"] is True
    assert got["negate:src"] is False
    assert got["dispatch:manual"] is False
    assert got["harness:standalone"] is True
    assert got["harness:workspace"] is False
    assert got["closed-only:label"] is False


def test_paths_not_matching_skip_the_workflow(workflows: list) -> None:
    """A docs-only change skips path-filtered and paths-ignore workflows."""
    got = _triggered(workflows, "portfolio", ["docs/readme.md"])
    assert got["mcp:replay[3.12]"] is False
    assert got["ignore:any"] is False
    assert got["lint:code"] is True


def test_branch_filter_rejects_other_base(workflows: list) -> None:
    """``branches: [portfolio]`` does not run for a PR into develop."""
    got = _triggered(workflows, "develop", ["openbb_platform/x/a.py"])
    assert got["mcp:replay[3.12]"] is False
    assert got["harness:standalone"] is True


def test_submodule_path_and_negation(workflows: list) -> None:
    """An exact submodule path matches; a later ``!`` pattern excludes."""
    got = _triggered(workflows, "portfolio", ["third_party/workspace"])
    assert got["mcp:replay[3.12]"] is True
    got = _triggered(workflows, "main", ["src/pkg/doc.md", "src/pkg/a.py"])
    assert got["negate:src"] is True


def test_selection_reason_explains_skip(workflows: list) -> None:
    """A skipped job says why."""
    sel = {
        s.key: s
        for s in local_ci.select_jobs(
            workflows, base_branch="portfolio", changed=["docs/a.md"]
        )
    }
    assert "paths" in sel["mcp:replay[3.12]"].reason
    assert "workflow_dispatch" in sel["dispatch:manual"].reason or (
        "pull_request" in sel["dispatch:manual"].reason
    )


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("openbb_platform/**", "openbb_platform/a/b/c.py", True),
        ("scripts/*.py", "scripts/a.py", True),
        ("scripts/*.py", "scripts/tests/a.py", False),
        ("**.md", "docs/x/readme.md", True),
        ("third_party/workspace", "third_party/workspace", True),
        ("third_party/workspace", "third_party/workspace2", False),
        ("desktop/**", "desktopx/a", False),
        ("feat/pi-*", "feat/pi-release", True),
        ("[ab]x", "bx", True),
        # ``**/`` also matches zero directories (#1274 review CODE-1).
        ("src/**/*.md", "src/README.md", True),
        ("src/**/*.md", "src/a/b/README.md", True),
        ("src/**/*.md", "srcx/README.md", False),
        ("**/README.md", "README.md", True),
        ("**/README.md", "docs/README.md", True),
        ("**/README.md", "docs/xREADME.md", False),
    ],
)
def test_github_glob(pattern: str, path: str, expected: bool) -> None:
    """GitHub filter globs: ``*`` stops at ``/``, ``**`` crosses it."""
    assert local_ci.github_glob_match(pattern, path) is expected


@pytest.mark.parametrize(
    ("patterns", "path", "expected"),
    [
        (["src/**", "!src/**/*.md"], "src/README.md", False),
        (["src/**", "!src/**/*.md"], "src/a/README.md", False),
        (["src/**", "!src/**/*.md"], "src/a.py", True),
        (["**", "!**/README.md"], "README.md", False),
        (["**", "!**/README.md", "README.md"], "README.md", True),
    ],
)
def test_filter_negation_with_zero_directory_globstar(
    patterns: list[str], path: str, expected: bool
) -> None:
    """A ``!`` pattern with ``**/`` excludes files at depth zero too."""
    assert local_ci._filter_hits(patterns, path) is expected  # noqa: SLF001


def test_markdown_lint_mounts_the_tree_read_only(tmp_path: Path) -> None:
    """The markdown-lint container sees the tree read-only, with no network."""
    argv = local_ci.markdown_lint_docker_argv("docker", tmp_path)
    mounts = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-v"]
    assert mounts == [f"{tmp_path}:/github/workspace:ro"]
    assert argv[argv.index("--network") + 1] == "none"


def test_jobs_option_filters_by_key_glob(workflows: list) -> None:
    """``--jobs`` patterns match full keys, workflow stems or job ids."""
    selected = local_ci.select_jobs(
        workflows, base_branch="portfolio", changed=["openbb_platform/a.py"]
    )
    keys = [s.key for s in local_ci.filter_jobs(selected, ["mcp:replay[3.13]"])]
    assert keys == ["mcp:replay[3.13]"]
    keys = [s.key for s in local_ci.filter_jobs(selected, ["mcp"])]
    assert keys == ["mcp:replay[3.12]", "mcp:replay[3.13]"]
    keys = [s.key for s in local_ci.filter_jobs(selected, ["code"])]
    assert keys == ["lint:code"]


# ---------------------------------------------------------------------------
# Temp git repository helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        [  # noqa: S607
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "core.autocrlf=false",
            *args,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _write(repo: Path, rel: str, text: str = "x = 1\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture(name="repo")
def _repo(tmp_path: Path) -> Path:
    """Build a repo with ``base`` and a ``feat`` branch that diverged from it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "base")
    _write(repo, "openbb_platform/a/old.py")
    _write(repo, "openbb_platform/a/keep.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "feat")
    for rel in (
        "openbb_platform/a/new.py",
        "openbb_platform/a/tests/test_new.py",
        "openbb_platform/a/latests.py",
        "openbb_platform/tools/tool.py",
        "openbb_platform/core/openbb/package/gen.py",
        "openbb_platform/a/integration_x.py",
        "cli/c.py",
        "scripts/s.py",
        "openbb_platform/a/readme.md",
    ):
        _write(repo, rel)
    _write(repo, "openbb_platform/a/keep.py", "x = 2\n")
    (repo / "openbb_platform/a/old.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "feat")
    _git(repo, "checkout", "-q", "base")
    _write(repo, "openbb_platform/base_only.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base advances")
    _git(repo, "checkout", "-q", "feat")
    return repo


def test_diff_files_matches_workflow_pipeline(repo: Path) -> None:
    """Three-dot diff, no deletions, py under openbb_platform|cli, exclusions."""
    files = local_ci.compute_diff_files(repo, "base", "feat")
    assert files == [
        "cli/c.py",
        "openbb_platform/a/keep.py",
        "openbb_platform/a/new.py",
    ]


def test_lint_filter_is_substring_grep_like_ci() -> None:
    """``grep -v tests`` drops any path containing ``tests`` (e.g. latests.py)."""
    assert local_ci.lint_diff_filter(
        ["openbb_platform/x/latests.py", "openbb_platform/x/ok.py", "scripts/s.py"]
    ) == ["openbb_platform/x/ok.py"]


def test_changed_paths_include_deletions_for_path_filters(repo: Path) -> None:
    """Path filters see every changed path, deletions included, base-only not."""
    changed = local_ci.changed_paths(repo, "base", "feat")
    assert "openbb_platform/a/old.py" in changed
    assert "scripts/s.py" in changed
    assert "openbb_platform/base_only.py" not in changed


def test_merged_snapshot_builds_temp_tree_and_cleans_up(repo: Path) -> None:
    """``--merged-with`` tests head+other in a detached worktree, then removes it."""
    refs_before = _git(repo, "for-each-ref")
    with local_ci.merged_snapshot(repo, "feat", "base") as (commit, path):
        assert (path / "openbb_platform/base_only.py").is_file()
        assert (path / "openbb_platform/a/new.py").is_file()
        assert _git(repo, "rev-parse", f"{commit}^1") == _git(repo, "rev-parse", "feat")
    assert not path.exists()
    assert _git(repo, "for-each-ref") == refs_before
    assert str(path) not in _git(repo, "worktree", "list")


def test_merged_snapshot_conflict_raises(repo: Path) -> None:
    """A conflicting merge is reported, not silently tested."""
    _git(repo, "checkout", "-q", "base")
    _write(repo, "openbb_platform/a/keep.py", "x = 3\n")
    _git(repo, "commit", "-q", "-am", "conflict")
    with (
        pytest.raises(local_ci.LocalCiError, match="conflict"),
        local_ci.merged_snapshot(repo, "feat", "base"),
    ):
        pass


# ---------------------------------------------------------------------------
# Closes-syntax and PR description
# ---------------------------------------------------------------------------

FAKE_CHECK = """\
check_closes_syntax() {
  local body
  body=$(cat)
  if printf '%s' "$body" | grep -qiE '^closes #[0-9]+$'; then
    return 0
  fi
  echo "::error title=Missing Closes clause::" >&2
  return 1
}
"""
FAKE_SELFTEST = "#!/usr/bin/env bash\necho 'PASS: 1/1'\nexit 0\n"


@pytest.fixture(name="tree")
def _tree(tmp_path: Path) -> Path:
    scripts = tmp_path / "tree" / ".github" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "closes-syntax-check.sh").write_bytes(FAKE_CHECK.encode())
    (scripts / "test-closes-syntax.sh").write_bytes(FAKE_SELFTEST.encode())
    return tmp_path / "tree"


def test_closes_syntax_valid_body_passes(tree: Path) -> None:
    """A well-formed body on an in-scope branch passes."""
    result = local_ci.run_closes_syntax(tree, "feat/pi-x-gh-1", "Closes #12\n")
    assert result.status == local_ci.PASS, result.detail


def test_closes_syntax_bad_body_fails(tree: Path) -> None:
    """A body without a Closes clause fails with the script's error."""
    result = local_ci.run_closes_syntax(tree, "feat/pi-x-gh-1", "no clause here")
    assert result.status == local_ci.FAIL
    assert "Missing Closes clause" in result.detail


def test_closes_syntax_out_of_scope_branch_passes_without_check(tree: Path) -> None:
    """Non portfolio-intel heads skip the check, as the workflow does."""
    result = local_ci.run_closes_syntax(tree, "fix/other", "no clause")
    assert result.status == local_ci.PASS
    assert "out of scope" in result.detail


def test_closes_syntax_scope_is_case_insensitive(tree: Path) -> None:
    """``shopt -s nocasematch``: FEAT/PI-* is in scope."""
    result = local_ci.run_closes_syntax(tree, "FEAT/PI-X", "no clause")
    assert result.status == local_ci.FAIL


def test_closes_syntax_without_body_is_not_reproducible(tree: Path) -> None:
    """No ``--pr-body-file`` means the job cannot be replayed."""
    result = local_ci.run_closes_syntax(tree, "feat/pi-x", None)
    assert result.status == local_ci.NOT_REPRODUCIBLE
    assert "--pr-body-file" in result.detail


def test_closes_syntax_body_is_data_not_shell(tree: Path) -> None:
    """Backticks and ``$(...)`` in the body are never executed."""
    marker = tree / "pwned"
    body = f"Closes #1\n$(touch '{marker.as_posix()}')\n`touch '{marker.as_posix()}'`\n"
    local_ci.run_closes_syntax(tree, "feat/pi-x", body)
    assert not marker.exists()


@pytest.mark.parametrize(
    ("body", "status"),
    [("Summary\n", "PASS"), (" \n\t\n", "FAIL"), (None, "NOT-REPRODUCIBLE")],
)
def test_pr_description(body: str | None, status: str) -> None:
    """Whitespace-only bodies fail; a missing body cannot be checked."""
    assert local_ci.run_pr_description(body).status == status


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def test_exit_code_fails_only_on_reproducible_failures() -> None:
    """SKIPPED never fails the gate; FAIL is 1 and beats NOT-REPRODUCIBLE."""
    ok = [
        local_ci.Result("a", local_ci.PASS),
        local_ci.Result("b", local_ci.SKIPPED),
    ]
    nr = local_ci.Result("c", local_ci.NOT_REPRODUCIBLE, "docker")
    assert local_ci.exit_code(ok) == 0
    assert local_ci.exit_code([*ok, local_ci.Result("d", local_ci.FAIL)]) == 1
    assert local_ci.exit_code([*ok, nr, local_ci.Result("d", local_ci.FAIL)]) == 1


def test_exit_code_not_reproducible_is_2_unless_allowed() -> None:
    """A triggered NOT-REPRODUCIBLE job is not a pass: exit 2 unless allowed."""
    ok = local_ci.Result("a", local_ci.PASS)
    nr = local_ci.Result("markdown", local_ci.NOT_REPRODUCIBLE, "docker")
    nr2 = local_ci.Result("labels", local_ci.NOT_REPRODUCIBLE, "gh")
    assert local_ci.exit_code([ok, nr]) == 2
    assert local_ci.exit_code([ok, nr], allow_not_reproducible=["markdown"]) == 0
    assert local_ci.exit_code([ok, nr], allow_not_reproducible=["mark*"]) == 0
    assert local_ci.exit_code([ok, nr, nr2], allow_not_reproducible=["markdown"]) == 2
    both = ["markdown", "labels"]
    assert local_ci.exit_code([ok, nr, nr2], allow_not_reproducible=both) == 0


_REAL_KEYS = [
    "general-linting:markdown-link-check",
    "portfolio-mcp-coverage:replay-portfolio-profile[3.12]",
    "gh-pr-labels:label",
]


def _real_nr() -> list[local_ci.Result]:
    return [local_ci.Result(k, local_ci.NOT_REPRODUCIBLE, "x") for k in _REAL_KEYS]


@pytest.mark.parametrize(
    "pattern",
    [
        "markdown-link-check",  # bare job id
        "general-linting",  # workflow stem
        "general-linting:markdown-link-check",  # exact key
        "general-linting:markdown-*",  # glob
    ],
)
def test_allow_not_reproducible_matches_real_keys(pattern: str) -> None:
    """Bare job id, stem, exact key and glob all allow a real-format key."""
    nr = [local_ci.Result(_REAL_KEYS[0], local_ci.NOT_REPRODUCIBLE, "x")]
    assert local_ci.exit_code(nr, allow_not_reproducible=[pattern]) == 0


@pytest.mark.parametrize(
    "pattern",
    [
        "portfolio-mcp-coverage:replay-portfolio-profile[3.12]",  # exact key
        "portfolio-mcp-coverage:replay-portfolio-profile",  # sans matrix
        "replay-portfolio-profile",  # bare job id
        "portfolio-mcp-coverage",  # stem
        "portfolio-mcp-coverage:replay-*",  # glob
    ],
)
def test_allow_not_reproducible_matches_matrix_key(pattern: str) -> None:
    """A matrix key is allowed by itself, without suffix, id, stem or glob."""
    nr = [local_ci.Result(_REAL_KEYS[1], local_ci.NOT_REPRODUCIBLE, "x")]
    assert local_ci.exit_code(nr, allow_not_reproducible=[pattern]) == 0


def test_allow_not_reproducible_non_match_and_fail() -> None:
    """Unmatched keys stay exit 2; a FAIL still wins with exit 1."""
    nr = _real_nr()
    assert local_ci.exit_code(nr, allow_not_reproducible=["label"]) == 2
    assert local_ci.exit_code(nr, allow_not_reproducible=["nope"]) == 2
    allowed = ["markdown-link-check", "replay-portfolio-profile", "label"]
    assert local_ci.exit_code(nr, allow_not_reproducible=allowed) == 0
    fail = local_ci.Result("x:y", local_ci.FAIL)
    assert local_ci.exit_code([*nr, fail], allow_not_reproducible=allowed) == 1


def test_not_reproducible_summary_names_jobs() -> None:
    """The summary line names every job that could not be reproduced."""
    results = [local_ci.Result("markdown", local_ci.NOT_REPRODUCIBLE, "docker")]
    line = local_ci.not_reproducible_summary(results, [])
    assert "markdown" in line and "NOT-REPRODUCIBLE" in line
    assert local_ci.not_reproducible_summary(results, ["markdown"]) == ""


def test_redact_hides_secret_env_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """Output never echoes the value of a credential-like environment variable."""
    monkeypatch.setenv("FMP_API_KEY", "sekrit-value-123")
    text = local_ci.redact("token sekrit-value-123 leaked")
    assert "sekrit-value-123" not in text


def test_hermetic_env_scrubs_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Jobs never inherit provider, database or proxy credentials."""
    for name in ("FMP_API_KEY", "DB_PASSWORD", "HTTPS_PROXY", "OPENBB_TOKEN"):
        monkeypatch.setenv(name, "x")
    env = local_ci.hermetic_env(tmp_path)
    assert not {"FMP_API_KEY", "DB_PASSWORD", "HTTPS_PROXY", "OPENBB_TOKEN"} & set(env)
    assert env["HOME"] == str(tmp_path)
    assert env["USERPROFILE"] == str(tmp_path)


# ---------------------------------------------------------------------------
# Fidelity: Linux container jobs, inventory install order, submodule
# ---------------------------------------------------------------------------

HARNESS_JOB = """
on:
  pull_request:
    branches: [portfolio]
env:
  TOP: "1"
jobs:
  standalone:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        story: [portfolio, techtrade]
    steps:
      - uses: actions/checkout@v4
      - name: Set up Python 3.12
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Install widget_backend dependencies
        run: |
          python -m pip install --upgrade pip
          pip install -e openbb_platform/core
      - name: Run unit tests
        working-directory: openbb_platform/tools/browser_test_harness
        env:
          PI_PAPER_DB: "${{ runner.temp }}/pi-paper-unit.db"
        run: pytest tests/ -v --tb=short
      - name: Run ${{ matrix.story }} story (standalone mode)
        env:
          PI_WIDGET_BACKEND_TOKEN: ""
        run: python -m harness.run --story ${{ matrix.story }}
      - name: Upload report artifact
        if: always()
        uses: actions/upload-artifact@v4
"""


def _harness_selected(tmp_path: Path) -> list:
    (tmp_path / "harness.yml").write_text(
        textwrap.dedent(HARNESS_JOB), encoding="utf-8"
    )
    return local_ci.select_jobs(
        local_ci.load_workflows(tmp_path), base_branch="portfolio", changed=["x"]
    )


def test_container_plan_mirrors_workflow_steps(tmp_path: Path) -> None:
    """Image from setup-python; run steps verbatim; network only while installing."""
    sel = _harness_selected(tmp_path)[1]
    image, steps = local_ci.container_plan(sel)
    assert image == "python:3.12"
    assert [s.name for s in steps] == [
        "Install widget_backend dependencies",
        "Run unit tests",
        "Run techtrade story (standalone mode)",
    ]
    assert [s.network for s in steps] == [True, False, False]
    assert "pip install -e openbb_platform/core" in steps[0].script
    assert steps[1].workdir == "openbb_platform/tools/browser_test_harness"
    assert steps[1].env["PI_PAPER_DB"] == "/tmp/pi-paper-unit.db"  # noqa: S108
    assert steps[1].env["TOP"] == "1"
    assert steps[2].script.strip().endswith("--story techtrade")
    assert steps[2].env["PI_WIDGET_BACKEND_TOKEN"] == ""


def test_container_plan_rejects_unknown_expressions(tmp_path: Path) -> None:
    """A ``${{ secrets.X }}`` the container cannot reproduce is refused."""
    text = HARNESS_JOB.replace("pytest tests/", "pytest ${{ secrets.TOKEN }}")
    (tmp_path / "harness.yml").write_text(textwrap.dedent(text), encoding="utf-8")
    sel = local_ci.select_jobs(
        local_ci.load_workflows(tmp_path), base_branch="portfolio", changed=["x"]
    )[0]
    with pytest.raises(local_ci.LocalCiError, match="secrets"):
        local_ci.container_plan(sel)


def test_docker_run_args_are_read_only_and_networkless_by_default() -> None:
    """The tree is mounted read-only; memory is capped; nothing else is mounted rw."""
    args = local_ci.docker_run_args("c1", "python:3.12", Path("T"), Path("P"))
    joined = " ".join(args)
    assert f"{Path('T')}:/src:ro" in joined
    assert "--memory" in args
    assert args[args.index("--network") + 1] == "none"
    assert args[-3:] == ["python:3.12", "sleep", "infinity"]


def test_host_readiness_timeout_is_not_reproducible() -> None:
    """Only a connection-level readiness failure is environmental."""
    ready = local_ci.Result(
        "k",
        local_ci.FAIL,
        "Backend did not become ready in 10.0s "
        "(last error: ConnectError('refused'), last status: None)",
    )
    assert local_ci.host_harness_verdict(ready).status == local_ci.NOT_REPRODUCIBLE
    other = local_ci.Result("k", local_ci.FAIL, "AssertionError: shape")
    assert local_ci.host_harness_verdict(other).status == local_ci.FAIL


@pytest.mark.parametrize(
    "detail",
    [
        # Server alive but /widgets.json answered non-200.
        "Backend did not become ready in 10.0s (last error: None, last status: 500)",
        # No signal at all (e.g. a hang with an erroring server).
        "Backend did not become ready in 10.0s (last error: None, last status: None)",
        # Process died during setup.
        "uvicorn exited with code 1 during setup. stderr: boom",
    ],
)
def test_host_readiness_real_failures_stay_fail(detail: str) -> None:
    """A non-200, a dead process or a bare hang is a genuine FAIL."""
    res = local_ci.Result("k", local_ci.FAIL, detail)
    assert local_ci.host_harness_verdict(res).status == local_ci.FAIL


METADATA_STEP = """\
set -euo pipefail
for source in base head; do
  environment="$RUNNER_TEMP/$source-venv"
  python -m venv "$environment"
  "$environment/bin/python" -m pip install --upgrade pip
  "$environment/bin/python" -m pip install \
    -e "$GITHUB_WORKSPACE/$source/openbb_platform/core" \
    -e "$GITHUB_WORKSPACE/$source/openbb_platform/extensions/agents"
  "$environment/bin/python" \
    "$GITHUB_WORKSPACE/$source/scripts/pi_install.py"
  "$environment/bin/python" -m pip install \
    -e "$GITHUB_WORKSPACE/$source/openbb_platform/extensions/fmp_trading[agent]"
  "$environment/bin/python" -c \
    "import openbb; openbb.build()"
done
"""


def test_metadata_env_commands_keep_workflow_order() -> None:
    """fmp_trading[agent] installs only after pi_install, exactly as scripted."""
    tree, venv = Path("TREE"), Path("VENV")
    py = local_ci.venv_tool(venv, "python")
    cmds = local_ci.metadata_env_commands(METADATA_STEP, tree, venv, "HOSTPY")
    assert cmds == [
        ["HOSTPY", "-m", "venv", str(venv)],
        [py, "-m", "pip", "install", "--upgrade", "pip"],
        [
            py,
            "-m",
            "pip",
            "install",
            "-e",
            str(tree / "openbb_platform/core"),
            "-e",
            str(tree / "openbb_platform/extensions/agents"),
        ],
        [py, str(tree / "scripts/pi_install.py")],
        [
            py,
            "-m",
            "pip",
            "install",
            "-e",
            str(tree / "openbb_platform/extensions/fmp_trading") + "[agent]",
        ],
        [py, "-c", "import openbb; openbb.build()"],
    ]


def test_populate_submodule_from_local_objects(tmp_path: Path) -> None:
    """The pinned submodule commit is checked out from local objects only."""
    sub = tmp_path / "sub"
    sub.mkdir()
    _git(sub, "init", "-q", "-b", "main")
    _write(sub, "pinned.txt", "v1\n")
    _git(sub, "add", "-A")
    _git(sub, "commit", "-q", "-m", "v1")
    pinned = _git(sub, "rev-parse", "HEAD")
    _write(sub, "pinned.txt", "v2\n")
    _git(sub, "commit", "-q", "-am", "v2")
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    _git(
        main,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(sub),
        "third_party/ws",
    )
    _git(main, "-C", "third_party/ws", "checkout", "-q", pinned)
    _git(main, "add", "-A")
    _git(main, "commit", "-q", "-m", "pin")
    commit = _git(main, "rev-parse", "HEAD")
    modules = main / ".git" / "modules" / "third_party" / "ws"
    before = _git(main, "--git-dir", str(modules), "worktree", "list")
    tree = tmp_path / "tree"
    (tree / "third_party" / "ws").mkdir(parents=True)
    local_ci.populate_submodule(main, commit, "third_party/ws", tree)
    assert (tree / "third_party/ws/pinned.txt").read_text(encoding="utf-8") == "v1\n"
    assert _git(main, "--git-dir", str(modules), "worktree", "list") == before


def test_backtest_venv_label_tracks_core_and_extension_sources(tmp_path: Path) -> None:
    """A PR changing openbb_core (or backtest code) must not reuse a stale venv."""
    ext = "openbb_platform/extensions/backtest"
    core_file = tmp_path / "openbb_platform" / "core" / "openbb_core" / "mod.py"
    ext_file = tmp_path / ext / "openbb_backtest" / "mod.py"
    for path in (core_file, ext_file, tmp_path / ext / "pyproject.toml"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("v1", encoding="utf-8")
    base = local_ci.backtest_venv_label(tmp_path, ext)
    assert local_ci.backtest_venv_label(tmp_path, ext) == base

    core_file.write_text("v2", encoding="utf-8")
    after_core = local_ci.backtest_venv_label(tmp_path, ext)
    assert after_core != base

    ext_file.write_text("v2", encoding="utf-8")
    assert local_ci.backtest_venv_label(tmp_path, ext) != after_core


# ---------------------------------------------------------------------------
# Portfolio unit tests (#1460): package mapping, isolation, baseline diff
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (
            ["openbb_platform/extensions/backtest/openbb_backtest/a.py"],
            ["openbb_platform/extensions/backtest"],
        ),
        (
            ["openbb_platform/providers/fmp_cached/tests/test_x.py"],
            ["openbb_platform/providers/fmp_cached"],
        ),
        (
            ["openbb_platform/tools/portfolio_export/x/y.py"],
            ["openbb_platform/tools/portfolio_export"],
        ),
        (["openbb_platform/core/openbb_core/app/a.py"], ["openbb_platform/core"]),
        (["scripts/local_ci.py", "scripts/tests/test_x.py"], ["scripts/tests"]),
        (["Analysis/stock_analysis.py"], ["Analysis/tests"]),
        # Docs, top-level files and unrelated trees map to nothing.
        (
            [
                "openbb_platform/extensions/backtest/README.md",
                "openbb_platform/extensions/README.md",
                "openbb_platform/pyproject.toml",
                "docs/x.py",
                "scripts",
                ".github/workflows/portfolio-unit-tests.yml",
            ],
            [],
        ),
        # Sorted and de-duplicated across packages.
        (
            [
                "openbb_platform/providers/fmp/b.py",
                "openbb_platform/extensions/techtrade/a.py",
                "openbb_platform/providers/fmp/c/d.py",
            ],
            [
                "openbb_platform/extensions/techtrade",
                "openbb_platform/providers/fmp",
            ],
        ),
    ],
)
def test_changed_test_packages_maps_paths_to_package_roots(
    paths: list[str], expected: list[str]
) -> None:
    """Each changed file maps to the package root whose suite covers it."""
    roots = local_ci.changed_test_packages(paths)
    assert [root for root in roots if root not in local_ci.SHARED_SUITES] == expected


@pytest.mark.parametrize(
    ("paths", "shared"),
    [
        (["openbb_platform/extensions/backtest/openbb_backtest/a.py"], True),
        (["openbb_platform/core/tests/test_a.py"], True),
        (["openbb_platform/providers/tests/test_x.py"], True),
        (["openbb_platform/tools/portfolio_utils/x/y.py"], True),
        (["scripts/local_ci.py", "Analysis/stock_analysis.py"], False),
        (["openbb_platform/extensions/backtest/README.md"], False),
    ],
)
def test_changed_test_packages_adds_shared_suites_for_platform_changes(
    paths: list[str], shared: bool
) -> None:
    """Any ``openbb_platform`` change also runs the three cross-package suites."""
    roots = local_ci.changed_test_packages(paths)
    present = [root for root in local_ci.SHARED_SUITES if root in roots]
    assert present == (list(local_ci.SHARED_SUITES) if shared else [])
    assert local_ci.SHARED_SUITES == (
        "openbb_platform/tests",
        "openbb_platform/extensions/tests",
        "openbb_platform/providers/tests",
    )


def _put(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")


def _fake_platform(tree: Path) -> None:
    """Core (two modules) plus packages with known import edges."""
    plat = tree / "openbb_platform"
    _put(plat / "core/pyproject.toml")
    _put(plat / "core/openbb_core/__init__.py")
    _put(plat / "core/openbb_core/app.py", "import json\n")
    _put(plat / "core/openbb_core_journal/__init__.py")
    _put(plat / "core/openbb_core_journal/reader.py", "from openbb_core import x\n")
    _put(plat / "core/tests/test_core.py", "import openbb_core\n")
    # journal_user's library imports the journal; built_on imports journal_user.
    _put(plat / "extensions/journal_user/pyproject.toml")
    _put(plat / "extensions/journal_user/openbb_ju/__init__.py")
    _put(
        plat / "extensions/journal_user/openbb_ju/a.py",
        "import openbb_core\nfrom openbb_core_journal.reader import r\n",
    )
    _put(plat / "extensions/built_on/pyproject.toml")
    _put(plat / "extensions/built_on/openbb_bo/__init__.py")
    _put(plat / "extensions/built_on/openbb_bo/b.py", "  from openbb_ju import a\n")
    # top sits three levels above the journal: journal <- ju <- bo <- top.
    _put(plat / "extensions/top/pyproject.toml")
    _put(plat / "extensions/top/openbb_top/__init__.py")
    _put(plat / "extensions/top/openbb_top/t.py", "import openbb_bo\n")
    # core_only uses only openbb_core; its "scripts" dir is not an import name.
    _put(plat / "extensions/core_only/pyproject.toml")
    _put(plat / "extensions/core_only/openbb_co/__init__.py")
    _put(plat / "extensions/core_only/openbb_co/c.py", "import openbb_core\n")
    _put(plat / "extensions/core_only/scripts/__init__.py")
    _put(plat / "extensions/core_only/scripts/s.py", "x = 1\n")
    # test_user's tests import journal_user; its library does not.
    _put(plat / "providers/test_user/pyproject.toml")
    _put(plat / "providers/test_user/openbb_tu/__init__.py")
    _put(plat / "providers/test_user/openbb_tu/d.py", "import openbb_core\n")
    _put(plat / "providers/test_user/openbb_tu/e.py", "x = 'import openbb_ju'\n")
    _put(
        plat / "providers/test_user/tests/test_d.py",
        "import scripts\nfrom openbb_ju import a\n",
    )
    # tu_user's library imports test_user, which only *tests* against ju.
    _put(plat / "extensions/tu_user/pyproject.toml")
    _put(plat / "extensions/tu_user/openbb_tuu/__init__.py")
    _put(plat / "extensions/tu_user/openbb_tuu/u.py", "import openbb_tu\n")


def _platform_roots(roots: list[str]) -> list[str]:
    return [root for root in roots if root not in local_ci.SHARED_SUITES]


def test_affected_packages_follow_imports_of_the_changed_module(
    tmp_path: Path,
) -> None:
    """A journal change runs its importers (transitively), not all of core's."""
    _fake_platform(tmp_path)
    roots = local_ci.affected_test_packages(
        tmp_path, ["openbb_platform/core/openbb_core_journal/reader.py"]
    )
    assert _platform_roots(roots) == [
        "openbb_platform/core",
        "openbb_platform/extensions/built_on",
        "openbb_platform/extensions/journal_user",
        "openbb_platform/extensions/top",
        "openbb_platform/providers/test_user",
    ]
    assert set(local_ci.SHARED_SUITES) <= set(roots)


def test_affected_packages_for_openbb_core_are_every_package(tmp_path: Path) -> None:
    """``openbb_core`` is imported everywhere, so every package runs."""
    _fake_platform(tmp_path)
    roots = local_ci.affected_test_packages(
        tmp_path, ["openbb_platform/core/openbb_core/app.py"]
    )
    assert _platform_roots(roots) == [
        "openbb_platform/core",
        "openbb_platform/extensions/built_on",
        "openbb_platform/extensions/core_only",
        "openbb_platform/extensions/journal_user",
        "openbb_platform/extensions/top",
        "openbb_platform/extensions/tu_user",
        "openbb_platform/providers/test_user",
    ]


def test_affected_packages_ignore_test_only_and_non_module_files(
    tmp_path: Path,
) -> None:
    """Tests, ``scripts`` dirs and pyproject changes reach no other package."""
    _fake_platform(tmp_path)
    for path in (
        "openbb_platform/core/tests/test_core.py",
        "openbb_platform/extensions/core_only/scripts/s.py",
        "openbb_platform/extensions/journal_user/pyproject.toml",
    ):
        roots = _platform_roots(local_ci.affected_test_packages(tmp_path, [path]))
        assert roots == [local_ci.package_root(path)], path


def test_affected_packages_test_imports_do_not_propagate(tmp_path: Path) -> None:
    """A package whose *tests* import a changed module runs, but not its users."""
    _fake_platform(tmp_path)
    roots = local_ci.affected_test_packages(
        tmp_path, ["openbb_platform/extensions/built_on/openbb_bo/b.py"]
    )
    assert _platform_roots(roots) == [
        "openbb_platform/extensions/built_on",
        "openbb_platform/extensions/top",
    ]
    roots = local_ci.affected_test_packages(
        tmp_path, ["openbb_platform/extensions/journal_user/openbb_ju/a.py"]
    )
    assert _platform_roots(roots) == [
        "openbb_platform/extensions/built_on",
        "openbb_platform/extensions/journal_user",
        "openbb_platform/extensions/top",
        "openbb_platform/providers/test_user",
    ]


def test_script_changes_run_the_tests_that_import_them(tmp_path: Path) -> None:
    """Tests importing or loading a changed script run; name prefixes do not."""
    _fake_platform(tmp_path)
    _put(tmp_path / "scripts/foo.py")
    _put(tmp_path / "scripts/tests/test_other.py")
    _put(
        tmp_path / "openbb_platform/extensions/core_only/tests/test_c.py",
        "from scripts import foo\n",
    )
    _put(
        tmp_path / "Analysis/tests/conftest.py",
        "SPEC = ROOT / 'scripts' / 'foo.py'\n",
    )
    _put(
        tmp_path / "openbb_platform/providers/test_user/tests/test_e.py",
        "import foobar\nfrom scripts import foo_helper\n",
    )
    _put(
        tmp_path / "openbb_platform/extensions/built_on/openbb_bo/uses.py",
        "import foo\n",
    )
    assert local_ci.script_test_roots(tmp_path, ["scripts/foo.py"]) == {
        "openbb_platform/extensions/core_only",
        "Analysis/tests",
    }
    assert local_ci.script_test_roots(tmp_path, ["scripts/tests/test_x.py"]) == set()
    roots = local_ci.affected_test_packages(tmp_path, ["scripts/foo.py"])
    assert roots == sorted(
        {
            "Analysis/tests",
            "openbb_platform/extensions/core_only",
            "scripts/tests",
            *local_ci.SHARED_SUITES,
        }
    )


_FAKE_PACKAGES = [
    "openbb_platform/core",
    "openbb_platform/extensions/built_on",
    "openbb_platform/extensions/core_only",
    "openbb_platform/extensions/journal_user",
    "openbb_platform/extensions/top",
    "openbb_platform/extensions/tu_user",
    "openbb_platform/providers/test_user",
]


def test_obbject_extensions_are_packages_with_importers(tmp_path: Path) -> None:
    """``obbject_extensions/charting`` is a package; its importers run too."""
    _fake_platform(tmp_path)
    plat = tmp_path / "openbb_platform"
    _put(plat / "obbject_extensions/charting/pyproject.toml")
    _put(plat / "obbject_extensions/charting/openbb_charting/__init__.py")
    _put(plat / "obbject_extensions/charting/openbb_charting/c.py", "x = 1\n")
    _put(plat / "core/openbb_core/chart.py", "from openbb_charting import c\n")
    path = "openbb_platform/obbject_extensions/charting/openbb_charting/c.py"
    assert local_ci.suite_root(path) == "openbb_platform/obbject_extensions/charting"
    roots = _platform_roots(local_ci.affected_test_packages(tmp_path, [path]))
    assert roots == sorted(
        [*_FAKE_PACKAGES, "openbb_platform/obbject_extensions/charting"]
    )


@pytest.mark.parametrize(
    "path",
    [
        "conftest.py",
        "pytest.ini",
        "pyproject.toml",
        "openbb_platform/conftest.py",
        "openbb_platform/pyproject.toml",
        "openbb_platform/extensions/stray.py",
    ],
)
def test_global_config_changes_run_every_suite(tmp_path: Path, path: str) -> None:
    """Root pytest config and platform files outside a package run all suites."""
    _fake_platform(tmp_path)
    roots = local_ci.affected_test_packages(tmp_path, [path])
    assert roots == sorted(
        {*_FAKE_PACKAGES, *local_ci.SHARED_SUITES, *local_ci.EXTRA_SUITES}
    )


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "openbb_platform/README.md",
        "openbb_platform/extensions/journal_user/README.md",
        "openbb_platform/extensions/journal_user/docs/x.py",
        "openbb_platform/tests/test_x.py",
        "scripts/x.ps1",
    ],
)
def test_non_global_files_do_not_run_every_suite(path: str) -> None:
    """Docs, package files and shared-suite files are not global config."""
    assert not local_ci.is_global_config(path)


def test_no_suite_for_changed_platform_source_is_a_failure() -> None:
    """A platform ``.py`` change with no suite fails; docs-only changes pass."""
    fail = local_ci.no_suite_result("k", ["openbb_platform/x/y.py", "README.md"])
    assert fail.status == local_ci.FAIL
    assert "openbb_platform/x/y.py" in fail.detail
    ok = local_ci.no_suite_result("k", ["docs/a.md", "openbb_platform/README.md"])
    assert ok.status == local_ci.PASS


def test_import_names_cover_every_import_form() -> None:
    """``import a, b``, ``mock.patch`` and ``import_module`` strings all count."""
    text = textwrap.dedent("""\
        import json, openbb_ju.a as ju, openbb_bo  # trailing
        from openbb_top import t
        patch("openbb_tu.d.fetch")
        importlib.import_module('openbb_co')
        x = "import openbb_tuu"
        y = "openbb_not_a_module_ref is text"
        """)
    assert local_ci.import_names(text) == {
        "json",
        "openbb_ju",
        "openbb_bo",
        "openbb_top",
        "openbb_tu",
        "openbb_co",
    }


def test_affected_packages_follow_patch_strings_and_later_imports(
    tmp_path: Path,
) -> None:
    """Tests that only ``mock.patch`` or ``import x, ju`` a module still run."""
    _fake_platform(tmp_path)
    plat = tmp_path / "openbb_platform"
    _put(
        plat / "extensions/core_only/tests/test_patch.py",
        "from unittest import mock\nP = mock.patch('openbb_ju.a.r')\n",
    )
    _put(plat / "extensions/tu_user/tests/test_two.py", "import json, openbb_ju\n")
    roots = local_ci.affected_test_packages(
        tmp_path, ["openbb_platform/extensions/journal_user/openbb_ju/a.py"]
    )
    assert _platform_roots(roots) == [
        "openbb_platform/extensions/built_on",
        "openbb_platform/extensions/core_only",
        "openbb_platform/extensions/journal_user",
        "openbb_platform/extensions/top",
        "openbb_platform/extensions/tu_user",
        "openbb_platform/providers/test_user",
    ]


def _fake_provider(tree: Path) -> None:
    """Add a provider registered as ``fx_alias`` and used only by name."""
    plat = tree / "openbb_platform"
    _put(
        plat / "providers/fx/pyproject.toml",
        """\
        [tool.poetry.plugins."openbb_provider_extension"]
        fx_alias = "openbb_fx:fx_provider"

        [tool.poetry.plugins."openbb_core_extension"]
        not_a_provider = "openbb_fx.router:router"
        """,
    )
    _put(plat / "providers/fx/openbb_fx/__init__.py")
    _put(plat / "providers/fx/openbb_fx/f.py", "x = 1\n")
    _put(plat / "providers/fx/tests/test_f.py", "import openbb_fx\n")
    # by_alias tests call the provider by its entry-point name.
    _put(plat / "extensions/by_alias/pyproject.toml")
    _put(plat / "extensions/by_alias/openbb_ba/__init__.py")
    _put(plat / "extensions/by_alias/tests/test_a.py", "obb.x(provider='fx_alias')\n")
    # by_dir's library uses the dir name; on_by_dir imports by_dir.
    _put(plat / "extensions/by_dir/pyproject.toml")
    _put(plat / "extensions/by_dir/openbb_bd/__init__.py")
    _put(plat / "extensions/by_dir/openbb_bd/d.py", 'PROVIDER = "fx"\n')
    _put(plat / "extensions/on_by_dir/pyproject.toml")
    _put(plat / "extensions/on_by_dir/openbb_obd/__init__.py")
    _put(plat / "extensions/on_by_dir/openbb_obd/o.py", "import openbb_bd\n")
    # Unrelated strings: a longer name and the core extension's entry name.
    _put(plat / "extensions/other/pyproject.toml")
    _put(plat / "extensions/other/openbb_ot/__init__.py")
    _put(
        plat / "extensions/other/openbb_ot/o.py",
        "A = 'fx_other'\nB = 'not_a_provider'\nC = 'the fx'\n",
    )


def test_provider_changes_run_packages_that_name_the_provider(
    tmp_path: Path,
) -> None:
    """Entry-point providers are used by name; those direct users run.

    A name mention does not propagate: ``on_by_dir`` imports ``by_dir``,
    whose library only names the provider, so it does not run.
    """
    _fake_provider(tmp_path)
    assert local_ci.provider_names(tmp_path / "openbb_platform/providers/fx") == {
        "fx",
        "fx_alias",
    }
    roots = local_ci.affected_test_packages(
        tmp_path, ["openbb_platform/providers/fx/openbb_fx/f.py"]
    )
    assert _platform_roots(roots) == [
        "openbb_platform/extensions/by_alias",
        "openbb_platform/extensions/by_dir",
        "openbb_platform/providers/fx",
    ]
    # A provider's own tests reach no other package.
    roots = local_ci.affected_test_packages(
        tmp_path, ["openbb_platform/providers/fx/tests/test_f.py"]
    )
    assert _platform_roots(roots) == ["openbb_platform/providers/fx"]


def test_module_markdown_is_runtime_data_but_readmes_are_skipped(
    tmp_path: Path,
) -> None:
    """``SKILL.md`` inside a module runs its package; README/docs do not."""
    _fake_platform(tmp_path)
    skill = "openbb_platform/extensions/built_on/openbb_bo/skills/s/SKILL.md"
    assert _platform_roots(local_ci.affected_test_packages(tmp_path, [skill])) == [
        "openbb_platform/extensions/built_on",
        "openbb_platform/extensions/top",
    ]
    assert local_ci.changed_test_packages([skill]) == sorted(
        {"openbb_platform/extensions/built_on", *local_ci.SHARED_SUITES}
    )
    for doc in (
        "openbb_platform/extensions/built_on/README.md",
        "openbb_platform/extensions/built_on/docs/guide.md",
    ):
        assert local_ci.affected_test_packages(tmp_path, [doc]) == []


def test_suite_dir_is_package_tests_or_the_tests_root_itself() -> None:
    """Package roots run ``<root>/tests``; ``scripts/tests`` runs as is."""
    assert local_ci.suite_dir("openbb_platform/core") == "openbb_platform/core/tests"
    assert local_ci.suite_dir("scripts/tests") == "scripts/tests"
    assert local_ci.suite_dir("Analysis/tests") == "Analysis/tests"


def test_remap_editable_lines_keeps_only_openbb_platform_dirs() -> None:
    """Editable ``.pth`` entries become tree-relative package dirs."""
    lines = [
        "C:/repo/openbb_platform/core",
        "C:\\repo\\.worktrees\\x\\openbb_platform\\extensions\\fmp_cached_mcp\\",
        "C:/repo/openbb_platform/core",
        "import _virtualenv",
        "# comment",
        "win32\\lib",
        "",
    ]
    assert local_ci.remap_editable_lines(lines) == [
        "openbb_platform/core",
        "openbb_platform/extensions/fmp_cached_mcp",
    ]


def test_isolated_test_env_uses_dummy_databases_and_temp_homes(
    tmp_path: Path,
) -> None:
    """Every DB/MySQL setting is a dead dummy; homes are the temp dir."""
    base = {"FMP_CACHED_TESTS_ALLOW_REAL_DB": "1", "DB_HOST": "real", "PATH": "p"}
    env = local_ci.isolated_test_env(
        base, tmp_path, ["a", "b"], tmp_path / "report.json"
    )
    assert "FMP_CACHED_TESTS_ALLOW_REAL_DB" not in env
    assert env["PATH"] == "p"
    for prefix in ("DB", "MYSQL"):
        assert env[f"{prefix}_HOST"] == "127.0.0.1"
        assert env[f"{prefix}_PORT"] == "1"
        assert env[f"{prefix}_USER"] == "nobody"
        assert env[f"{prefix}_PASSWORD"] == "x"
    assert env["DB_NAME"] == env["MYSQL_DATABASE"] == "nonexistent"
    for name in ("HOME", "USERPROFILE"):
        assert env[name] == str(tmp_path)
    for name in ("APPDATA", "LOCALAPPDATA"):
        assert Path(env[name]).is_relative_to(tmp_path)
    assert env["PYTHONPATH"] == f"a{os.pathsep}b"
    assert env["LOCAL_CI_PYTEST_REPORT"] == str(tmp_path / "report.json")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        assert env[name] == env[name.lower()] == "http://127.0.0.1:9"
    assert env["NO_PROXY"] == env["no_proxy"] == "localhost,127.0.0.1,::1"


def test_isolated_test_env_overrides_an_inherited_proxy(tmp_path: Path) -> None:
    """A real proxy in the job env never reaches the tests."""
    base = {"HTTPS_PROXY": "http://corp:8080", "no_proxy": "*"}
    env = local_ci.isolated_test_env(base, tmp_path, [], tmp_path / "r.json")
    assert env["HTTPS_PROXY"] == env["https_proxy"] == local_ci.DEAD_PROXY
    assert env["no_proxy"] == "localhost,127.0.0.1,::1"
    settings = tmp_path / ".openbb_platform" / "user_settings.json"
    creds = json.loads(settings.read_text(encoding="utf-8"))["credentials"]
    assert set(creds.values()) == {"MOCK_API_KEY"}


def test_load_suite_report_reads_plugin_json(tmp_path: Path) -> None:
    """A normal report keeps counts and failing node ids."""
    report = tmp_path / "r.json"
    report.write_text(
        json.dumps(
            {
                "passed": 3,
                "skipped": 1,
                "failed": ["t.py::a"],
                "blocked": ["api.example"],
                "exitstatus": 1,
            }
        ),
        encoding="utf-8",
    )
    run = local_ci.load_suite_report(report, 1)
    assert (run.passed, run.skipped, run.failed) == (3, 1, ["t.py::a"])
    assert run.blocked == ["api.example"]


@pytest.mark.parametrize("status", [2, 3, 4])
def test_load_suite_report_marks_aborted_sessions(tmp_path: Path, status: int) -> None:
    """Interrupted, internal and usage errors count as a failure of the suite."""
    report = tmp_path / "r.json"
    report.write_text(json.dumps({"exitstatus": status}), encoding="utf-8")
    assert local_ci.load_suite_report(report, status).failed == [
        f"<pytest exit {status}>"
    ]


def test_load_suite_report_without_report_is_a_failure(tmp_path: Path) -> None:
    """No report (crash, timeout) is a suite failure, not a pass."""
    run = local_ci.load_suite_report(tmp_path / "missing.json", 127)
    assert run.failed == ["<pytest exit 127, no report>"]
    assert run.passed == 0


@pytest.mark.parametrize(("status", "code"), [(0, 124), (1, 3221225477), (5, 1)])
def test_load_suite_report_fails_when_process_exit_disagrees(
    tmp_path: Path, status: int, code: int
) -> None:
    """A report followed by a hang (124) or crash is not trusted as a pass."""
    report = tmp_path / "r.json"
    report.write_text(json.dumps({"passed": 4, "exitstatus": status}), encoding="utf-8")
    run = local_ci.load_suite_report(report, code)
    assert run.failed == [f"<pytest exit {code}>"]
    head = {"pkg/a": run}
    assert local_ci.new_failures({"pkg/a": run}, head) == {
        "pkg/a": [f"<pytest exit {code}>"]
    }
    assert local_ci.load_suite_report(report, status).failed == []


def _run(passed: int = 0, failed: tuple[str, ...] = ()) -> local_ci.SuiteRun:
    return local_ci.SuiteRun(passed=passed, failed=list(failed))


def test_new_failures_ignore_failures_already_on_base() -> None:
    """Only failures absent from the merge-base run count."""
    head = {
        "pkg/a": _run(5, ("t::old", "t::new")),
        "pkg/b": _run(2),
        "pkg/c": _run(0, ("t::brand_new_package",)),
    }
    base = {"pkg/a": _run(6, ("t::old", "t::fixed_on_head"))}
    assert local_ci.new_failures(base, head) == {
        "pkg/a": ["t::new"],
        "pkg/c": ["t::brand_new_package"],
    }


def test_new_failures_never_excuse_an_aborted_head_session() -> None:
    """A suite that did not run on head fails even if the base also aborted."""
    head = {"pkg/a": _run(0, ("<pytest exit 4>",))}
    base = {"pkg/a": _run(0, ("<pytest exit 4>",))}
    assert local_ci.new_failures(base, head) == {"pkg/a": ["<pytest exit 4>"]}


def test_load_suite_report_keeps_exit_5_collected_and_messages(
    tmp_path: Path,
) -> None:
    """Exit 5 is not itself a failure, but it is kept for the base comparison."""
    report = tmp_path / "r.json"
    report.write_text(
        json.dumps(
            {"exitstatus": 5, "collected": 0, "messages": {"t::a": "AssertionError"}}
        ),
        encoding="utf-8",
    )
    run = local_ci.load_suite_report(report, 5)
    assert (run.exitstatus, run.collected, run.failed) == (5, 0, [])
    assert run.messages == {"t::a": "AssertionError"}
    assert local_ci.needs_base_run(run)
    assert not local_ci.needs_base_run(local_ci.SuiteRun(passed=3))


def _collected(n: int, status: int = 0) -> local_ci.SuiteRun:
    return local_ci.SuiteRun(collected=n, exitstatus=status)


def test_exit_5_fails_when_the_base_collected_tests() -> None:
    """Head collecting nothing where the base collected tests is a failure."""
    head = {"pkg/a": _collected(0, 5)}
    new = local_ci.new_failures({"pkg/a": _collected(12)}, head)
    assert new == {"pkg/a": ["<pytest exit 5: no tests collected; base collected 12>"]}
    result = local_ci.unit_test_result("k", head, {"pkg/a": _collected(12)})
    assert result.status == local_ci.FAIL


def test_exit_5_passes_when_the_base_collected_nothing_too() -> None:
    """A suite whose tests are all deselected on both sides stays a pass."""
    head = {"pkg/a": _collected(0, 5), "pkg/new": _collected(0, 5)}
    assert local_ci.new_failures({"pkg/a": _collected(0, 5)}, head) == {}
    result = local_ci.unit_test_result("k", head, {"pkg/a": _collected(0, 5)})
    assert result.status == local_ci.PASS


def _failing(messages: dict[str, str]) -> local_ci.SuiteRun:
    return local_ci.SuiteRun(failed=list(messages), messages=dict(messages))


def test_changed_failure_messages_are_reported_but_not_gating() -> None:
    """A pre-existing failure whose first line changed is flagged, still PASS."""
    base = {"pkg/a": _failing({"t::x": "assert 1 == 2", "t::y": "KeyError: 'a'"})}
    head = {"pkg/a": _failing({"t::x": "assert 1 == 3", "t::y": "KeyError: 'a'"})}
    assert local_ci.changed_failures(base, head) == {"pkg/a": ["t::x"]}
    result = local_ci.unit_test_result("k", head, base)
    assert result.status == local_ci.PASS
    changed = result.detail.split("Changed failures", 1)[1]
    assert "t::x" in changed
    assert "base: assert 1 == 2" in changed
    assert "head: assert 1 == 3" in changed
    assert "t::y" not in changed


def test_unit_test_result_passes_on_pre_existing_failures_only() -> None:
    """Known failures on the base do not fail the gate but are reported."""
    head = {"pkg/a": _run(5, ("t::old",)), "pkg/b": _run(2)}
    base = {"pkg/a": _run(5, ("t::old",))}
    result = local_ci.unit_test_result("k", head, base)
    assert result.status == local_ci.PASS
    first = result.detail.splitlines()[0]
    assert "7 passed" in first
    assert "1 failed (1 pre-existing, 0 new)" in first


def test_unit_test_result_fails_on_new_failures_and_names_them() -> None:
    """A failure unique to head fails the job and is listed."""
    head = {"pkg/a": _run(5, ("t::old", "t::new"))}
    base = {"pkg/a": _run(5, ("t::old",))}
    result = local_ci.unit_test_result("k", head, base)
    assert result.status == local_ci.FAIL
    assert "1 new" in result.detail.splitlines()[0]
    assert "t::new" in result.detail
    assert "t::old" not in result.detail.split("New failures", 1)[1]


def test_unit_test_result_reports_blocked_hosts() -> None:
    """Refused network hosts are surfaced in the summary line."""
    run = _run(1)
    run.blocked = ["financialmodelingprep.com"]
    result = local_ci.unit_test_result("k", {"pkg/a": run}, {})
    assert "blocked network: financialmodelingprep.com" in result.detail


def test_portfolio_unit_tests_workflow_runs_for_portfolio_package_changes() -> None:
    """The real workflow triggers on portfolio PRs that touch a package."""
    workflows = local_ci.load_workflows(ROOT / ".github" / "workflows")
    key = "portfolio-unit-tests:changed-packages"

    def triggered(base: str, changed: list[str]) -> bool:
        sel = local_ci.select_jobs(workflows, base_branch=base, changed=changed)
        return next(s for s in sel if s.key == key).triggered

    assert triggered("portfolio", ["openbb_platform/extensions/x/a.py"])
    assert triggered("portfolio", ["Analysis/stock_analysis.py"])
    assert triggered("portfolio", ["scripts/local_ci.py"])
    assert not triggered("portfolio", ["docs/a.md"])
    assert not triggered("develop", ["openbb_platform/extensions/x/a.py"])
    assert ("portfolio-unit-tests", "changed-packages") in local_ci.RUNNERS


def test_pytest_plugin_blocks_network_and_records_outcomes(tmp_path: Path) -> None:
    """The injected plugin refuses remote hosts and writes failing node ids."""
    (tmp_path / "test_sample.py").write_text(
        textwrap.dedent("""
            import socket

            import pytest


            def test_ok():
                assert True


            def test_remote_refused():
                with pytest.raises(ConnectionRefusedError):
                    socket.create_connection(("example.invalid", 80), timeout=1)
                with pytest.raises(ConnectionRefusedError):
                    socket.create_connection(("192.0.2.1", 80), timeout=1)


            def test_loopback_allowed():
                server = socket.socket()
                server.bind(("127.0.0.1", 0))
                server.listen()
                with socket.create_connection(server.getsockname(), timeout=1):
                    pass
                server.close()


            def test_fails():
                assert False


            @pytest.mark.skip
            def test_skipped():
                pass


            @pytest.mark.live
            def test_live_deselected():
                assert False
            """),
        encoding="utf-8",
    )
    report = tmp_path / "report.json"
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "scripts"),
        "LOCAL_CI_PYTEST_REPORT": str(report),
    }
    completed = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "local_ci_pytest_plugin",
            "-p",
            "no:cacheprovider",
            # Packages with --strict-markers must accept local CI's -m (#1460).
            "--strict-markers",
            "-m",
            local_ci.UNIT_TEST_MARKS,
            "test_sample.py",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 1, completed.stdout + completed.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["passed"] == 3
    assert data["skipped"] == 1
    assert data["failed"] == ["test_sample.py::test_fails"]
    assert data["blocked"] == ["example.invalid", "192.0.2.1"]
    assert data["exitstatus"] == 1
    assert data["collected"] == 5
    assert data["messages"]["test_sample.py::test_fails"].startswith("assert False")


def _run_with_plugin(tmp_path: Path, source: str) -> dict:
    """Run ``source`` as a test module under the plugin; return its report."""
    (tmp_path / "test_net.py").write_text(textwrap.dedent(source), encoding="utf-8")
    report = tmp_path / "report.json"
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "scripts"),
        "LOCAL_CI_PYTEST_REPORT": str(report),
    }
    completed = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-q", "-p", "local_ci_pytest_plugin"]
        + ["-p", "no:cacheprovider", "test_net.py"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return json.loads(report.read_text(encoding="utf-8"))


def test_pytest_plugin_refuses_loopback_mysql_port_only(tmp_path: Path) -> None:
    """Loopback 3306 (the live MySQL) is refused; other loopback ports are not.

    The real ``connect`` is replaced by a recorder, so even a mutant plugin
    never opens a socket to the operator's MySQL.
    """
    data = _run_with_plugin(
        tmp_path,
        """
        import socket

        import pytest

        import local_ci_pytest_plugin as plugin

        CALLS = []


        @pytest.fixture(autouse=True)
        def no_real_connect(monkeypatch):
            monkeypatch.setattr(
                plugin, "_REAL_CONNECT", lambda sock, addr: CALLS.append(addr)
            )
            monkeypatch.setattr(
                plugin, "_REAL_CONNECT_EX", lambda sock, addr: CALLS.append(addr)
            )


        def test_mysql_port_refused():
            for connect in ("connect", "connect_ex"):
                with socket.socket() as sock:
                    with pytest.raises(plugin.NetworkBlockedError):
                        getattr(sock, connect)(("127.0.0.1", 3306))
            with socket.socket(socket.AF_INET6) as sock:
                with pytest.raises(plugin.NetworkBlockedError):
                    sock.connect(("::1", 3306, 0, 0))
            assert CALLS == []


        def test_other_loopback_ports_allowed():
            with socket.socket() as sock:
                sock.connect(("127.0.0.1", 3307))
                sock.connect_ex(("localhost", 8000))
            assert CALLS == [("127.0.0.1", 3307), ("localhost", 8000)]
        """,
    )
    assert data["blocked"] == ["127.0.0.1:3306", "::1:3306"]
    assert data["passed"] == 2


def test_pytest_plugin_blocks_curl_cffi_sessions(tmp_path: Path) -> None:
    """Libcurl resolves and connects in C, so curl_cffi sessions are guarded."""
    pytest.importorskip("curl_cffi")
    data = _run_with_plugin(
        tmp_path,
        """
        import asyncio
        import http.server
        import threading

        import pytest
        from curl_cffi import requests

        from local_ci_pytest_plugin import NetworkBlockedError


        def test_sync_remote_refused():
            with requests.Session() as session:
                with pytest.raises(NetworkBlockedError):
                    session.get("https://example.invalid/quote", timeout=2)
            with pytest.raises(NetworkBlockedError):
                requests.get("http://192.0.2.1/", timeout=2)


        def test_async_remote_refused():
            async def fetch():
                async with requests.AsyncSession() as session:
                    await session.get("https://example.invalid/quote", timeout=2)

            with pytest.raises(NetworkBlockedError):
                asyncio.run(fetch())


        def test_sync_loopback_allowed():
            server = http.server.HTTPServer(
                ("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]
                response = requests.get(f"http://127.0.0.1:{port}/", timeout=5)
                assert response.status_code == 200
            finally:
                server.shutdown()
        """,
    )
    assert data["passed"] == 3
    assert data["blocked"] == ["example.invalid", "192.0.2.1"]


# ---------------------------------------------------------------------------
# #1460 speed-up: base re-runs only head's failing ids; suites run in a pool
# ---------------------------------------------------------------------------


def test_base_plan_selects_failing_ids_or_collects_on_exit_5() -> None:
    """Failures re-run by id on the base; exit 5 only collects there."""
    failing = local_ci.SuiteRun(failed=["a/tests/test_x.py::test_y", "<pytest exit 2>"])
    assert local_ci.base_plan(failing) == "select"
    assert local_ci.base_rerun_ids(failing) == ["a/tests/test_x.py::test_y"]
    empty = local_ci.SuiteRun(exitstatus=local_ci.NO_TESTS_COLLECTED)
    assert local_ci.base_plan(empty) == "collect"
    assert local_ci.base_plan(local_ci.SuiteRun(passed=3)) is None
    # An aborted head with no real ids needs no base run: it fails regardless.
    assert local_ci.base_plan(local_ci.SuiteRun(failed=["<pytest exit 4>"])) is None


def test_base_rerun_targets_keep_existing_files_once(tmp_path: Path) -> None:
    """Base targets are the failing ids' files that exist on the base."""
    (tmp_path / "pkg" / "tests").mkdir(parents=True)
    (tmp_path / "pkg" / "tests" / "test_a.py").write_text("", encoding="utf-8")
    ids = [
        "pkg/tests/test_a.py::test_one[x-1]",
        "pkg/tests/test_a.py::TestK::test_two",
        "pkg/tests/test_new_on_head.py::test_three",
        "pkg/tests",
    ]
    assert local_ci.base_rerun_targets(tmp_path, ids) == [
        "pkg/tests/test_a.py",
        "pkg/tests",
    ]


def _suite_ctx(tmp_path: Path) -> local_ci.Context:
    work = tmp_path / "work"
    work.mkdir()
    return local_ci.Context(
        tmp_path, tmp_path / "tree", work, tmp_path / "cache", "b", "h", "p", "f", None
    )


def _suite_tree(tmp_path: Path) -> Path:
    tests = tmp_path / "tree" / "Analysis" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text(
        textwrap.dedent("""
            import pytest


            def test_ok():
                pass


            def test_bad():
                assert False


            @pytest.mark.parametrize("n", [1, 2])
            def test_param(n):
                assert n == 1
            """),
        encoding="utf-8",
    )
    return tmp_path / "tree"


def test_run_unit_suite_base_rerun_runs_only_the_selected_ids(tmp_path: Path) -> None:
    """The base re-run executes exactly head's failing ids, not the suite."""
    ctx = _suite_ctx(tmp_path)
    tree = _suite_tree(tmp_path)
    python = Path(sys.executable)
    paths = [str(ROOT / "scripts")]
    full = local_ci.run_unit_suite(ctx, python, tree, "Analysis", paths)
    assert full.passed == 2
    assert sorted(full.failed) == [
        "Analysis/tests/test_a.py::test_bad",
        "Analysis/tests/test_a.py::test_param[2]",
    ]
    ids = ["Analysis/tests/test_a.py::test_param[2]"]
    subset = local_ci.run_unit_suite(ctx, python, tree, "Analysis", paths, select=ids)
    assert subset.collected == 1
    assert subset.passed == 0
    assert subset.failed == ids
    missing = local_ci.run_unit_suite(
        ctx, python, tree, "Analysis", paths, select=["Analysis/tests/gone.py::t"]
    )
    assert missing == local_ci.SuiteRun()


def test_run_unit_suite_collect_only_counts_without_running(tmp_path: Path) -> None:
    """The exit-5 base check collects (``--collect-only``) without running."""
    ctx = _suite_ctx(tmp_path)
    tree = _suite_tree(tmp_path)
    run = local_ci.run_unit_suite(
        ctx,
        Path(sys.executable),
        tree,
        "Analysis",
        [str(ROOT / "scripts")],
        collect_only=True,
    )
    assert run.collected == 4
    assert run.passed == 0
    assert not run.failed


def test_selected_base_run_still_flags_head_only_failures() -> None:
    """A failing id that passes in the base subset run is new; others are not."""
    head = {
        "pkg": local_ci.SuiteRun(
            failed=["pkg/tests/test_a.py::old", "pkg/tests/test_a.py::new"]
        )
    }
    base = {"pkg": local_ci.SuiteRun(failed=["pkg/tests/test_a.py::old"], collected=2)}
    assert local_ci.new_failures(base, head) == {"pkg": ["pkg/tests/test_a.py::new"]}


def test_pytest_plugin_reports_ids_relative_to_the_checkout(tmp_path: Path) -> None:
    """Ids stay checkout-relative when a package ini moves pytest's rootdir."""
    pkg = tmp_path / "pkg"
    (pkg / "tests").mkdir(parents=True)
    (pkg / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (pkg / "tests" / "test_b.py").write_text(
        "def test_fail():\n    assert False\n\n\ndef test_ok():\n    pass\n",
        encoding="utf-8",
    )
    report = tmp_path / "report.json"
    selection = tmp_path / "select.json"
    selection.write_text(json.dumps(["pkg/tests/test_b.py::test_fail"]), "utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "scripts"),
        "LOCAL_CI_PYTEST_REPORT": str(report),
    }
    argv = [sys.executable, "-m", "pytest", "-q", "-p", "local_ci_pytest_plugin"]
    argv += ["-p", "no:cacheprovider", "pkg/tests"]
    for extra, passed in (({}, 1), ({"LOCAL_CI_PYTEST_SELECT": str(selection)}, 0)):
        completed = subprocess.run(  # noqa: S603
            argv,
            cwd=tmp_path,
            env={**env, **extra},
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 1, completed.stdout + completed.stderr
        data = json.loads(report.read_text(encoding="utf-8"))
        assert data["failed"] == ["pkg/tests/test_b.py::test_fail"]
        assert data["passed"] == passed


def test_cwd_nodeid_maps_rootdir_ids_to_the_checkout(tmp_path: Path) -> None:
    """Rootdir-relative ids become checkout-relative."""
    import local_ci_pytest_plugin as plugin  # pylint: disable=import-outside-toplevel

    root = str(tmp_path / "pkg")
    assert (
        plugin.cwd_nodeid("tests/test_a.py::T::t[x::y]", root, str(tmp_path))
        == "pkg/tests/test_a.py::T::t[x::y]"
    )
    assert plugin.cwd_nodeid("<collection>", "", str(tmp_path)) == "<collection>"
    # Outside the checkout: keep pytest's id.
    assert plugin.cwd_nodeid("t.py::t", str(tmp_path), root) == "t.py::t"


def test_unit_workers_default_half_the_cpus_and_env_override(monkeypatch) -> None:
    """The pool defaults to CPUs / 2; the env var overrides it."""
    monkeypatch.setattr(local_ci.os, "cpu_count", lambda: 24)
    assert local_ci.unit_workers({}) == 12
    monkeypatch.setattr(local_ci.os, "cpu_count", lambda: 1)
    assert local_ci.unit_workers({}) == 1
    assert local_ci.unit_workers({local_ci.UNIT_WORKERS_ENV: "3"}) == 3
    assert local_ci.unit_workers({local_ci.UNIT_WORKERS_ENV: "0"}) == 1
    with pytest.raises(local_ci.LocalCiError):
        local_ci.unit_workers({local_ci.UNIT_WORKERS_ENV: "many"})


def test_run_pool_bounds_concurrency_and_keeps_order() -> None:
    """At most ``workers`` suites run at once; results keep the input order."""
    lock = threading.Lock()
    state = {"active": 0, "peak": 0}

    def task(n: int) -> local_ci.SuiteRun:
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(0.05)
        with lock:
            state["active"] -= 1
        return local_ci.SuiteRun(passed=n)

    tasks = {f"s{n}": functools.partial(task, n) for n in range(8)}
    runs = local_ci.run_pool(tasks, 3)
    assert list(runs) == [f"s{n}" for n in range(8)]
    assert [run.passed for run in runs.values()] == list(range(8))
    assert state["peak"] == 3


def test_run_pool_turns_a_crashing_suite_into_an_aborted_run() -> None:
    """A suite whose runner raises is an aborted (always failing) run."""

    def boom() -> local_ci.SuiteRun:
        raise OSError("disk full")

    for workers in (1, 2):
        runs = local_ci.run_pool({"ok": local_ci.SuiteRun, "bad": boom}, workers)
        assert runs["ok"] == local_ci.SuiteRun()
        assert runs["bad"].failed[0].startswith("<pytest exit 127: local CI error")
        # Aborted markers are never excused by the base.
        base = {"bad": local_ci.SuiteRun(failed=list(runs["bad"].failed))}
        assert local_ci.new_failures(base, {"bad": runs["bad"]})


def test_private_openbb_copies_keep_suite_builds_out_of_the_checkout(
    tmp_path: Path,
) -> None:
    """Each suite's ``openbb`` auto-build writes only to its own copy."""
    src = tmp_path / "tree" / "openbb_platform" / "core" / "openbb"
    (src / "assets").mkdir(parents=True)
    (src / "__pycache__").mkdir()
    (src / "__init__.py").write_text("", encoding="utf-8")
    (src / "assets" / "reference.json").write_text("{}", encoding="utf-8")
    copies = []
    for name in ("a", "b"):
        parent = local_ci.private_openbb(tmp_path / "tree", tmp_path / name)
        assert parent == tmp_path / name / "pkgs"
        copy = parent / "openbb"
        assert not (copy / "__pycache__").exists()
        (copy / "assets" / "reference.json").write_text(name, encoding="utf-8")
        copies.append(copy)
    assert (src / "assets" / "reference.json").read_text(encoding="utf-8") == "{}"
    assert [
        (c / "assets" / "reference.json").read_text(encoding="utf-8") for c in copies
    ] == ["a", "b"]
    assert local_ci.private_openbb(tmp_path / "none", tmp_path / "c") is None


def test_run_unit_suite_puts_its_private_openbb_first(tmp_path: Path) -> None:
    """A suite imports its own ``openbb`` copy, never the shared checkout's."""
    ctx = _suite_ctx(tmp_path)
    tree = tmp_path / "tree"
    src = tree / "openbb_platform" / "core" / "openbb"
    src.mkdir(parents=True)
    (src / "__init__.py").write_text("", encoding="utf-8")
    tests = tree / "Analysis" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_where.py").write_text(
        textwrap.dedent("""
            from pathlib import Path

            import openbb


            def test_private_copy(tmp_path):
                here = Path(openbb.__file__).resolve()
                assert "openbb_platform" not in here.parts
                (here.parent / "built.txt").write_text("x")
            """),
        encoding="utf-8",
    )
    paths = [str(ROOT / "scripts"), str(tree / "openbb_platform" / "core")]
    run = local_ci.run_unit_suite(ctx, Path(sys.executable), tree, "Analysis", paths)
    assert (run.passed, run.failed) == (1, [])
    assert not (src / "built.txt").exists()


def test_longest_first_orders_by_cached_durations(tmp_path: Path) -> None:
    """Suites start longest first; unknown suites first of all."""
    cache = tmp_path / "seconds.json"
    roots = ["a", "b", "c", "new"]
    assert local_ci.longest_first(roots, cache) == roots
    local_ci.save_durations(
        cache,
        {
            "a": local_ci.SuiteRun(seconds=5),
            "b": local_ci.SuiteRun(seconds=700),
            "c": local_ci.SuiteRun(seconds=60),
        },
    )
    assert local_ci.longest_first(roots, cache) == ["new", "b", "c", "a"]


def test_run_job_reports_crashes_and_interrupts_as_fail(monkeypatch) -> None:
    """A crash or interrupt is a reported FAIL, never a silent exit."""
    workflow = local_ci.Workflow.__new__(local_ci.Workflow)
    workflow.stem = "crash-test"
    sel = local_ci.Selected.__new__(local_ci.Selected)
    sel.workflow, sel.job_id, sel.matrix, sel.triggered = workflow, "job", {}, True

    def crash(_ctx, _sel):
        raise ValueError("boom")

    def interrupt(_ctx, _sel):
        raise KeyboardInterrupt

    key = ("crash-test", "job")
    monkeypatch.setitem(local_ci.RUNNERS, key, crash)
    result = local_ci.run_job(None, sel)  # type: ignore[arg-type]
    assert result.status == local_ci.FAIL
    assert "local CI crashed: ValueError('boom')" in result.detail
    monkeypatch.setitem(local_ci.RUNNERS, key, interrupt)
    with pytest.raises(local_ci.JobInterrupted) as caught:
        local_ci.run_job(None, sel)  # type: ignore[arg-type]
    assert caught.value.result.status == local_ci.FAIL
    assert "gate NOT passed" in caught.value.result.detail


def test_run_cmd_own_console_runs_and_reports_timeouts(tmp_path: Path) -> None:
    """Suites run on their own console; a timeout is exit 124, not 127."""
    code, out = local_ci.run_cmd(
        [sys.executable, "-c", "print('hi')"], cwd=tmp_path, own_console=True
    )
    assert (code, out.strip()) == (0, "hi")
    code, out = local_ci.run_cmd(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        cwd=tmp_path,
        timeout=0.5,
        own_console=True,
    )
    assert code == 124
    assert "timed out" in out


@pytest.mark.parametrize(
    "path", ["cli/openbb_cli/cli.py", "cli/pyproject.toml", "cli/tests/test_cli.py"]
)
def test_cli_changes_map_to_cli_tests(path: str) -> None:
    """``cli/`` owns ``cli/tests``; the global run includes it."""
    assert local_ci.suite_root(path) == "cli/tests"
    assert local_ci.suite_dir("cli/tests") == "cli/tests"
    assert "cli/tests" in local_ci.EXTRA_SUITES


def test_cli_only_change_selects_cli_suite(tmp_path: Path) -> None:
    """A cli-only change runs ``cli/tests`` and is not a no-suite pass."""
    roots = local_ci.affected_test_packages(tmp_path, ["cli/openbb_cli/cli.py"])
    assert roots == ["cli/tests"]


@pytest.mark.parametrize(
    "path",
    [
        "services/api/main.py",
        "apps/web/server.py",
        ".github/scripts/x.py",
        "tools/y.py",
    ],
)
def test_unmapped_top_level_python_fails(path: str) -> None:
    """Any changed ``.py`` with no suite fails, whatever its top-level dir."""
    result = local_ci.no_suite_result("k", [path])
    assert result.status == local_ci.FAIL
    assert path in result.detail


@pytest.mark.parametrize(
    "path",
    [
        "docs/conf.py",
        "notebooks/a.py",
        "cookiecutter/x.py",
        "assets/s.py",
        "services/tests/test_a.py",
        "apps/integration/b.py",
        "services/conftest.py",
        "README.md",
        "services/data.json",
    ],
)
def test_allowlisted_no_suite_paths_pass(path: str) -> None:
    """Docs, templates, test-only files and non-Python files may map to no suite."""
    assert local_ci.no_suite_result("k", [path]).status == local_ci.PASS


def test_unmapped_sources_skip_global_only_when_asked() -> None:
    """Root ``conftest.py`` runs every suite, so it is not a mapping gap."""
    changed = ["conftest.py", "apps/a.py"]
    assert local_ci.unmapped_sources(changed, skip_global=True) == ["apps/a.py"]


def test_provider_pyproject_change_emits_provider_token() -> None:
    """Scenario A: an entry-point edit in a provider's pyproject is a use change."""
    base = "openbb_platform/providers/fx/"
    assert local_ci.provider_token(base + "pyproject.toml") == "provider:fx"
    assert local_ci.provider_token(base + "openbb_fx/f.py") == "provider:fx"
    assert local_ci.provider_token(base + "README.txt") == "provider:fx"
    assert local_ci.provider_token(base + "tests/test_f.py") is None


def test_provider_pyproject_change_runs_name_users(tmp_path: Path) -> None:
    """Scenario A end to end: an entry-point edit reruns its by-name users."""
    _fake_provider(tmp_path)
    roots = local_ci.affected_test_packages(
        tmp_path, ["openbb_platform/providers/fx/pyproject.toml"]
    )
    assert "openbb_platform/extensions/by_alias" in _platform_roots(roots)
    assert "openbb_platform/extensions/by_dir" in _platform_roots(roots)


def test_deleted_provider_names_come_from_merge_base(
    repo: Path, tmp_path: Path
) -> None:
    """Scenario B: names of a provider only the merge base has still map."""
    pyproject = (
        '[tool.poetry.plugins."openbb_provider_extension"]\n'
        'gone_alias = "openbb_gone:p"\n'
    )
    _git(repo, "checkout", "-q", "base")
    _write(repo, "openbb_platform/providers/gone/pyproject.toml", pyproject)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "provider")
    aliases = local_ci.base_provider_aliases(repo, "base")
    assert aliases == {"gone": "gone", "gone_alias": "gone"}

    head = tmp_path / "head"
    plat = head / "openbb_platform"
    _put(plat / "extensions/user/pyproject.toml")
    _put(plat / "extensions/user/openbb_user/__init__.py")
    _put(plat / "extensions/user/tests/test_u.py", "obb.x(provider='gone_alias')\n")
    deleted = ["openbb_platform/providers/gone/openbb_gone/p.py"]
    without = local_ci.affected_test_packages(head, deleted)
    assert "openbb_platform/extensions/user" not in without
    with_base = local_ci.affected_test_packages(head, deleted, aliases)
    assert "openbb_platform/extensions/user" in with_base


def test_unit_test_selection_reads_only_git_not_the_run_tree(tmp_path: Path) -> None:
    """#1474: generated files and a dirty tree do not change the selection.

    A full run picked 65 suites where ``--jobs`` picked 19: an earlier job's
    ``openbb.build()`` wrote ``openbb/package/*.py`` (naming every extension)
    into the shared tree the selection scanned.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "base")
    plat = "openbb_platform"
    for rel, text in (
        (f"{plat}/core/pyproject.toml", ""),
        (f"{plat}/core/openbb_core/__init__.py", ""),
        (f"{plat}/core/openbb/__init__.py", ""),
        (f"{plat}/core/openbb/package/__init__.py", ""),
        (f"{plat}/core/tests/test_core.py", "import openbb_core\n"),
        (f"{plat}/extensions/ext_a/pyproject.toml", ""),
        (f"{plat}/extensions/ext_a/openbb_a/__init__.py", ""),
        (f"{plat}/extensions/ext_a/tests/test_a.py", "import openbb_a\n"),
        (f"{plat}/extensions/ext_b/pyproject.toml", ""),
        (f"{plat}/extensions/ext_b/openbb_b/__init__.py", ""),
        (f"{plat}/extensions/ext_b/tests/test_b.py", "from openbb import obb\n"),
    ):
        _write(repo, rel, text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "feat")
    _write(repo, f"{plat}/extensions/ext_a/openbb_a/x.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change a")
    expected = ["openbb_platform/extensions/ext_a"]
    changed, clean = local_ci.unit_test_selection(repo, "base", "feat")
    assert changed == ["openbb_platform/extensions/ext_a/openbb_a/x.py"]
    assert clean == expected

    # What other jobs leave behind: an openbb build's generated package
    # module, an untracked package with tests, a root conftest, and an
    # uncommitted edit to a tracked test.
    _write(repo, f"{plat}/core/openbb/package/equity.py", "import openbb_a\n")
    _write(repo, f"{plat}/extensions/gen_c/pyproject.toml", "")
    _write(repo, f"{plat}/extensions/gen_c/tests/test_c.py", "import openbb_a\n")
    _write(repo, "conftest.py", "import openbb_a\n")
    _write(repo, f"{plat}/core/tests/test_core.py", "import openbb_a\n")
    assert _git(repo, "status", "--porcelain")
    # The run tree as the old filesystem scan saw it selects more suites ...
    dirty = local_ci.affected_test_packages(repo, changed)
    assert set(dirty) > set(expected)
    # ... the git-only selection does not.
    assert local_ci.unit_test_selection(repo, "base", "feat") == (changed, expected)
