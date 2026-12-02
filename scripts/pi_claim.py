#!/usr/bin/env python3
"""Claim, heartbeat, release, and reclaim Project 1 issues.

Usage:
  python scripts/pi_claim.py <issue> in-progress   # claim (initial)
  python scripts/pi_claim.py <issue> heartbeat     # ping (every <=10 min)
  python scripts/pi_claim.py <issue> release       # drop claim (back to Todo)
  python scripts/pi_claim.py <issue> reclaim       # take an abandoned claim
  python scripts/pi_claim.py <issue> done          # explicit Done (rare)
  python scripts/pi_claim.py <issue> todo          # reset
  python scripts/pi_claim.py --list-stale          # In Progress items w/ last hb > 2h
  python scripts/pi_claim.py --status <issue>      # show current claim state
  python scripts/pi_claim.py --mine                # my In Progress claims: ok / DUE / STALE

Heartbeat protocol (see CLAUDE.md 'Coordination'):
  - Claimed items MUST heartbeat every <=10 min while owned
  - Items w/ last heartbeat > 2h are considered abandoned
  - Reclaim posts an audit comment naming the old owner + reason

Storage: heartbeat state is posted as a hidden HTML comment on the
issue body (invisible in rendered markdown but grep-able for any
agent). Format:

  <!-- pi-claim: owner=<who> hb=<ISO8601Z> action=<claim|heartbeat|reclaim> -->

The most recent such comment is the source of truth. This lives on
the issue timeline so it works across sessions/agents/machines and
never needs a separate DB.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = "rashmijain02/OpenBB"
REPO_ROOT = Path(__file__).resolve().parents[1]
ITEMS_JSON = REPO_ROOT / "scripts" / "pi_project_items.json"

PROJECT_ID = "PVT_kwHOAE4h8M4BqDs2"
STATUS_FIELD_ID = "PVTSSF_lAHOAE4h8M4BqDs2zhocetk"
STATUS_OPTIONS = {
    "todo": "f75ad846",
    "in-progress": "47fc9ee4",
    "done": "98236657",
}

HEARTBEAT_INTERVAL_MIN = 10
STALE_HOURS = 2
_COMMENTS_PER_PAGE = 100

HB_MARKER_RE = re.compile(
    r"<!--\s*pi-claim:\s*owner=(?P<owner>\S+)\s+hb=(?P<hb>\S+)\s+action=(?P<action>\S+)\s*-->"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


# ---------------------------------------------------------------------------
# Small gh CLI helpers
# ---------------------------------------------------------------------------


def gh(*args: str, check: bool = True) -> str:
    """Run gh CLI, return stdout. Raises on non-zero when check=True."""
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed:\n{r.stderr}")
    return r.stdout


def gh_json(*args: str) -> object:
    return json.loads(gh(*args))


def whoami() -> str:
    """Return the authenticated GH login. Hard-fails on auth error.

    Returning a shared 'unknown-agent' sentinel on auth error would let
    two different crashing agents both post as 'unknown-agent' and blur
    each other's claims. Better to abort so the caller sees a clear
    error and fixes their gh auth.
    """
    return json.loads(gh("api", "user"))["login"]


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> datetime | None:
    """Parse an ISO8601Z timestamp; return None on malformed input.

    Never raises. A malformed hb marker (planted by a hostile comment
    author, or corrupted by a client) MUST not abort the whole scan.
    Callers treat None as 'unparseable marker, skip'.
    """
    try:
        return datetime.strptime(s.rstrip("Z"), "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except (ValueError, TypeError, AttributeError):
        return None


# Comments from these association buckets are the ONLY ones trusted to
# carry claim/heartbeat markers. Anyone with issue-comment permission
# (i.e. FIRST_TIME_CONTRIBUTOR, NONE, MANNEQUIN, etc.) can plant a
# marker that impersonates any owner and would otherwise steal or block
# a claim. Restrict to actual repo collaborators.
_TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def _hb_marker_from_comment(comment: dict) -> dict | None:
    """Extract a claim marker from a comment IF the author is trusted.

    Returns None when either (a) the comment carries no marker, or
    (b) the marker exists but the comment author isn't a trusted
    collaborator. This is the anti-impersonation guard: without it,
    any account that can post a repo issue comment can spoof `owner=`
    and hijack claim state.
    """
    body = comment.get("body") or ""
    m = HB_MARKER_RE.search(body)
    if not m:
        return None
    assoc = comment.get("author_association")
    if assoc not in _TRUSTED_ASSOCIATIONS:
        # Silently ignore untrusted markers; they don't count for
        # anything. (Do not warn — a hostile comment could otherwise
        # spam the operator via warning noise.)
        return None
    d = m.groupdict()
    # Also validate the timestamp is parseable — a malformed hb=... in
    # an otherwise trusted comment shouldn't abort the scan.
    if parse_iso(d.get("hb", "")) is None:
        return None
    return d


# ---------------------------------------------------------------------------
# Item resolution
# ---------------------------------------------------------------------------


def item_id_for(issue: str) -> str:
    """Look up the Project 1 item_id for an issue number."""
    issue_number = int(issue)
    if ITEMS_JSON.exists():
        mapping = json.loads(ITEMS_JSON.read_text(encoding="utf-8"))
        entry = mapping.get(str(issue_number))
        if entry:
            return entry["item_id"] if isinstance(entry, dict) else entry

    for item in _project_items():
        content = item.get("content") or {}
        if content.get("number") == issue_number:
            return item["id"]
    raise RuntimeError(f"issue #{issue} is not in Project 1")


# ---------------------------------------------------------------------------
# Status mutation
# ---------------------------------------------------------------------------


def set_status(issue: str, status: str) -> None:
    item = item_id_for(issue)
    option = STATUS_OPTIONS[status]
    query = f"""
    mutation {{
      updateProjectV2ItemFieldValue(input: {{
        projectId: "{PROJECT_ID}",
        itemId: "{item}",
        fieldId: "{STATUS_FIELD_ID}",
        value: {{ singleSelectOptionId: "{option}" }}
      }}) {{ projectV2Item {{ id }} }}
    }}
    """.strip()
    gh("api", "graphql", "-f", f"query={query}")


# ---------------------------------------------------------------------------
# Heartbeat comment protocol
# ---------------------------------------------------------------------------


def latest_heartbeat(issue: str) -> tuple[dict | None, str | None]:
    """Return (parsed hb dict, comment id) for the most recent TRUSTED hb comment.

    A hb dict has keys: owner, hb (ISO8601Z str), action.

    Only comments from OWNER/MEMBER/COLLABORATOR authors are trusted
    (see `_hb_marker_from_comment`). Untrusted or malformed markers
    are silently skipped, so a hostile impersonation attempt returns
    the same result as no marker at all.
    """
    # The comments API returns oldest-first and caps a page at 100, so the
    # newest heartbeat can sit on any later page. Walk every page (stop on
    # the first short page) and keep the last trusted marker seen. This is
    # preferred over the Link-header "last page" shortcut because the last
    # page may hold no trusted marker, forcing a backward walk anyway.
    latest: tuple[dict | None, str | None] = (None, None)
    page = 1
    while True:
        data = gh_json(
            "api",
            f"/repos/{REPO}/issues/{issue}/comments?per_page={_COMMENTS_PER_PAGE}&page={page}",
        )
        for c in data:
            hb = _hb_marker_from_comment(c)
            if hb is not None:
                latest = (hb, str(c["id"]))
        if len(data) < _COMMENTS_PER_PAGE:
            return latest
        page += 1


def _sanitize_note(note: str | None) -> str:
    """Strip markdown/HTML sequences that could inject/end a claim marker.

    Notes end up embedded in the rendered portion of a claim comment
    (below the HTML-comment marker). Left raw, a hostile note like
    `--> <!-- pi-claim: owner=attacker hb=... -->` could break out of
    an HTML comment on a future edit and plant a spoof marker.
    Belt-and-suspenders on top of the trusted-author filter.
    """
    if not note:
        return ""
    # Reject any marker-shaped content.
    for bad in ("-->", "<!--", "pi-claim:"):
        note = note.replace(bad, "[stripped]")
    # Collapse whitespace and cap length so a long note doesn't hide
    # the marker in comment previews.
    note = " ".join(note.split())[:280]
    return note


def post_heartbeat_comment(issue: str, action: str, note: str | None = None) -> None:
    """Post a hb comment. `action` in {claim, heartbeat, release, reclaim, done}."""
    owner = whoami()
    note = _sanitize_note(note)
    body = f"<!-- pi-claim: owner={owner} hb={now_iso()} action={action} -->\n"
    if action == "claim":
        body += f"🟢 **Claimed** by `{owner}` at {now_iso()}. Will heartbeat every ≤{HEARTBEAT_INTERVAL_MIN} min."
    elif action == "heartbeat":
        # Silent heartbeat — no rendered content. Marker only.
        body += ""
    elif action == "release":
        reason = f" ({note})" if note else ""
        body += f"🟡 **Released** by `{owner}` at {now_iso()}.{reason} Back to Todo."
    elif action == "reclaim":
        body += f"🔄 **Reclaimed** by `{owner}` at {now_iso()}.{f' Reason: {note}' if note else ''}"
    elif action == "done":
        body += f"✅ **Marked done** by `{owner}` at {now_iso()}."
    gh(
        "api",
        f"/repos/{REPO}/issues/{issue}/comments",
        "-f",
        f"body={body}",
        "-X",
        "POST",
    )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _age(hb: dict) -> timedelta:
    """Compute age of a hb marker. Guaranteed non-None thanks to the
    filter in `_hb_marker_from_comment`, but we defend anyway.
    """
    ts = parse_iso(hb.get("hb", ""))
    if ts is None:
        # Should be unreachable — the marker filter already validated.
        # Treat as infinitely-stale so a bad marker doesn't hold a claim.
        return timedelta(days=365)
    return datetime.now(timezone.utc) - ts


def cmd_status(issue: str) -> int:
    hb, _ = latest_heartbeat(issue)
    if not hb:
        print(f"#{issue}: no heartbeat comment yet")
        return 0
    age = _age(hb)
    stale = age > timedelta(hours=STALE_HOURS)
    print(
        f"#{issue}: owner={hb['owner']}  last={hb['hb']}  "
        f"age={int(age.total_seconds() // 60)}min  "
        f"action={hb['action']}  {'STALE' if stale else 'fresh'}"
    )
    return 0


def _project_items() -> list[dict]:
    """Return every Project 1 item, following the GraphQL connection."""
    items: list[dict] = []
    cursor: str | None = None
    query = """
    query($cursor: String) {
      user(login: "rashmijain02") {
        projectV2(number: 1) {
          items(first: 100, after: $cursor) {
            nodes {
              id
              content { ... on Issue { number title } }
              fieldValues(first: 20) {
                nodes {
                  ... on ProjectV2ItemFieldSingleSelectValue {
                    name
                    field { ... on ProjectV2FieldCommon { name } }
                  }
                }
              }
            }
            pageInfo { hasNextPage endCursor }
          }
        }
      }
    }
    """
    while True:
        args = ["api", "graphql", "-f", f"query={query}"]
        if cursor is not None:
            args.extend(("-f", f"cursor={cursor}"))
        data = gh_json(*args)
        connection = data["data"]["user"]["projectV2"]["items"]
        items.extend(connection["nodes"])
        page_info = connection["pageInfo"]
        if not page_info["hasNextPage"]:
            return items
        cursor = page_info["endCursor"]
        if not cursor:
            raise RuntimeError(
                "Project item pagination reported another page without a cursor"
            )


def cmd_list_stale() -> int:
    """Print all In Progress items whose last heartbeat > 2h (or missing)."""
    in_progress = []
    for n in _project_items():
        c = n.get("content") or {}
        num = c.get("number")
        if not num:
            continue
        if _item_status(n) == "In Progress":
            in_progress.append((num, _display_title(c)))

    printed = 0
    for num, title in in_progress:
        hb, _ = latest_heartbeat(str(num))
        if not hb:
            print(f"  #{num:>4}  NO-HEARTBEAT  {title}")
            printed += 1
            continue
        age = _age(hb)
        if age > timedelta(hours=STALE_HOURS):
            print(
                f"  #{num:>4}  owner={hb['owner']:<20}  "
                f"age={int(age.total_seconds() // 60)}min (STALE)  {title}"
            )
            printed += 1
    if not printed:
        print(
            f"no stale claims (all {len(in_progress)} In Progress items heartbeat within {STALE_HOURS}h)"
        )
    return 0


def _display_title(content: dict) -> str:
    """Return an issue title safe to print: 60 chars, control chars as '?'.

    Titles are remote input; raw C0/C1 control characters could carry
    terminal escape sequences (title spoofing, screen clears).
    """
    return _CONTROL_CHARS_RE.sub("?", content.get("title") or "")[:60]


def _item_status(item: dict) -> str | None:
    """Return a project item's single-select Status value, if any."""
    for fv in (item.get("fieldValues") or {}).get("nodes", []):
        if (fv.get("field") or {}).get("name") == "Status":
            return fv.get("name")
    return None


def _urgency(age: timedelta) -> str:
    """Classify a heartbeat age on the unrounded value: ok, DUE or STALE."""
    if age > timedelta(hours=STALE_HOURS):
        return "STALE"
    if age > timedelta(minutes=HEARTBEAT_INTERVAL_MIN):
        return "DUE"
    return "ok"


def cmd_mine() -> int:
    """List In Progress items whose latest trusted heartbeat owner is me.

    Read-only: identity, project items and issue comments are fetched;
    nothing is written. Ownership follows the latest trusted marker
    (even a release/done marker), not issue assignment. Each row shows
    the heartbeat age and whether a heartbeat is due.
    """
    me = whoami()
    rows = []
    for item in _project_items():
        content = item.get("content") or {}
        number = content.get("number")
        if not number or _item_status(item) != "In Progress":
            continue
        hb, _ = latest_heartbeat(str(number))
        if not hb or hb["owner"] != me:
            continue
        rows.append((number, _display_title(content), _age(hb)))

    if not rows:
        print(f"no In Progress claims for {me}")
        return 0
    for number, title, age in rows:
        print(
            f"  #{number:>4}  age={int(age.total_seconds() // 60)}min "
            f"({_urgency(age)})  {title}"
        )
    return 0


def cmd_transition(issue: str, action: str, note: str | None = None) -> int:
    """Combined status + comment transition."""
    if action == "in-progress" or action == "claim":
        set_status(issue, "in-progress")
        post_heartbeat_comment(issue, "claim")
        print(f"#{issue} -> Status=in-progress (claimed by {whoami()})")

    elif action == "heartbeat":
        # Verify claim is still ours (or nobody's) before heartbeating
        hb, _ = latest_heartbeat(issue)
        me = whoami()
        if (
            hb
            and hb["owner"] != me
            and hb["action"] in ("claim", "heartbeat", "reclaim")
        ):
            age = _age(hb)
            if age < timedelta(hours=STALE_HOURS):
                print(
                    f"WARNING: #{issue} is claimed by {hb['owner']} "
                    f"(last hb {int(age.total_seconds() // 60)}min ago). "
                    f"Not heartbeating over another agent's fresh claim."
                )
                return 3
        post_heartbeat_comment(issue, "heartbeat")
        print(f"#{issue} heartbeat by {me}")

    elif action == "release":
        set_status(issue, "todo")
        post_heartbeat_comment(issue, "release", note=note)
        print(f"#{issue} -> Status=todo (released)")

    elif action == "reclaim":
        hb, _ = latest_heartbeat(issue)
        if hb:
            age = _age(hb)
            if age < timedelta(hours=STALE_HOURS):
                print(
                    f"REFUSED: #{issue} last heartbeat only "
                    f"{int(age.total_seconds() // 60)}min ago by {hb['owner']}. "
                    f"Only stale claims (>={STALE_HOURS}h) can be reclaimed."
                )
                return 3
            old_owner = hb["owner"]
            note = (
                note
                or f"previous owner {old_owner} last hb {hb['hb']} (>{STALE_HOURS}h stale)"
            )
        set_status(issue, "in-progress")
        post_heartbeat_comment(issue, "reclaim", note=note)
        print(f"#{issue} reclaimed by {whoami()}")

    elif action == "done":
        set_status(issue, "done")
        post_heartbeat_comment(issue, "done")
        print(f"#{issue} -> Status=done")

    elif action == "todo":
        set_status(issue, "todo")
        print(f"#{issue} -> Status=todo (no comment posted)")

    else:
        print(f"unknown action: {action}")
        return 2
    return 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("issue", nargs="?")
    p.add_argument("action", nargs="?")
    p.add_argument("--note", default=None)
    p.add_argument("--list-stale", action="store_true")
    p.add_argument("--status", metavar="ISSUE")
    p.add_argument("--mine", action="store_true")
    p.add_argument("-h", "--help", action="store_true")
    a = p.parse_args()

    if a.help or (not a.issue and not a.list_stale and not a.status and not a.mine):
        print(__doc__)
        return 0

    if a.mine:
        conflicts = [
            name
            for name, used in (
                ("an issue or action", a.issue is not None or a.action is not None),
                ("--note", a.note is not None),
                ("--list-stale", a.list_stale),
                ("--status", a.status is not None),
            )
            if used
        ]
        if conflicts:
            print(
                f"usage error: --mine cannot be combined with {', '.join(conflicts)}",
                file=sys.stderr,
            )
            return 2
        try:
            return cmd_mine()
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1

    if a.list_stale:
        return cmd_list_stale()

    if a.status:
        return cmd_status(str(int(a.status)))

    issue = str(int(a.issue))
    action = (a.action or "").lower().strip()

    if action in {
        "in-progress",
        "claim",
        "heartbeat",
        "release",
        "reclaim",
        "done",
        "todo",
    }:
        try:
            return cmd_transition(issue, action, note=a.note)
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1

    print(f"unknown action: {action!r}")
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
