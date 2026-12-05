"""``openbb-import``: command-line client for the import wizard (#1519).

Exit codes: 0 ok, 2 validation/quarantine/bad input, 3 auth, 4 unavailable.
The token comes only from the file named by ``OPENBB_IMPORT_TOKEN_FILE``.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any, NoReturn

from .client import (
    ENV_CA_BUNDLE,
    ENV_TOKEN_FILE,
    ENV_URL,
    EXIT_OK,
    EXIT_UNAVAILABLE,
    EXIT_VALIDATION,
    QUARANTINE_STATES,
    SOURCES,
    ImportClient,
    ImportClientError,
    ValidationError,
    load_config,
)

LOG = logging.getLogger("openbb_import_client")


class _Parser(argparse.ArgumentParser):
    """Argument parser whose errors never echo argv (it may hold a secret)."""

    def error(self, message: str) -> NoReturn:
        if "unrecognized arguments" in message:
            message = (
                "unrecognized arguments (the token is read from a file, never argv)"
            )
        elif "invalid choice" in message:
            message = "invalid command"
        self.print_usage(sys.stderr)
        self.exit(EXIT_VALIDATION, f"{self.prog}: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    """CLI definition."""
    common = _Parser(add_help=False)
    common.add_argument(
        "--url", help=f"gateway base URL, e.g. https://host/import (default ${ENV_URL})"
    )
    common.add_argument(
        "--ca-bundle",
        help=f"CA bundle for the gateway's certificate (default ${ENV_CA_BUNDLE})",
    )
    common.add_argument(
        "--timeout", type=float, default=30.0, help="seconds per request"
    )
    common.add_argument("--json", action="store_true", help="machine-readable output")
    common.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="log request paths and status codes",
    )

    parser = _Parser(
        prog="openbb-import",
        description=(
            "Script the document import wizard. The bearer token is read from "
            f"the file named by ${ENV_TOKEN_FILE}."
        ),
        epilog="Exit codes: 0 ok, 2 validation/quarantine, 3 auth, 4 unavailable.",
    )
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    up = sub.add_parser(
        "upload", parents=[common], help="upload a file and validate it"
    )
    up.add_argument("file")
    up.add_argument(
        "--source",
        required=True,
        help=f"{', '.join(SOURCES)}, template:<kind> or institution:doc_type",
    )
    up.add_argument("--owner", default="", help="owner for new accounts")
    up.add_argument(
        "--account-label", default="", help="account label (last 4 digits at most)"
    )
    up.add_argument("--as-of", default="", help="YYYY-MM-DD when the file has no date")
    up.add_argument("--no-wait", action="store_true", help="return once queued")
    up.add_argument("--wait-timeout", type=float, default=60.0)

    st = sub.add_parser("status", parents=[common], help="list uploads, or one upload")
    st.add_argument("upload_id", nargs="?")

    pv = sub.add_parser(
        "preview", parents=[common], help="counts, reasons, masked labels"
    )
    pv.add_argument("upload_id")

    ac = sub.add_parser("accept", parents=[common], help="accept a validated upload")
    ac.add_argument("upload_id")

    tp = sub.add_parser(
        "templates", parents=[common], help="list or download blank templates"
    )
    tp.add_argument("--download", metavar="DIR", help="write blank copies into DIR")
    tp.add_argument("--kind", action="append", help="only this kind (repeatable)")
    tp.add_argument("--force", action="store_true", help="overwrite existing files")

    sub.add_parser("receipts", parents=[common], help="list accepted-upload receipts")
    return parser


# ---- rendering ---------------------------------------------------------------


def _table(rows: list[dict[str, Any]], columns: list[str]) -> str:
    if not rows:
        return "(none)"
    cells = [[str(r.get(c, "")) for c in columns] for r in rows]
    widths = [
        max(len(c), *(len(row[i]) for row in cells)) for i, c in enumerate(columns)
    ]
    lines = ["  ".join(c.ljust(w) for c, w in zip(columns, widths))]
    lines.append("  ".join("-" * w for w in widths))
    lines += ["  ".join(v.ljust(w) for v, w in zip(row, widths)) for row in cells]
    return "\n".join(lines)


def _summary_text(s: dict[str, Any]) -> str:
    lines = [
        f"upload     {s.get('upload_id', '')}",
        f"state      {s.get('state', '')}",
        f"document   {s.get('institution', '')}:{s.get('doc_type', '')}",
        f"account    {s.get('account', '')}",
        f"sha256     {s.get('sha256', '')}",
        f"importer   {s.get('importer', '')}",
        f"rows       {s.get('rows', 0)} ({s.get('clean_rows', 0)} without corrections)",
    ]
    for key, val in sorted((s.get("counts") or {}).items()):
        lines.append(f"count      {key}: {val}")
    for kind, n in sorted((s.get("flag_counts") or {}).items()):
        lines.append(f"flagged    {kind}: {n} rows")
    for text, n in (s.get("reasons") or {}).items():
        lines.append(f"reason     {n} x {text}")
    if s.get("reason"):
        lines.append(f"quarantine {s['reason']}")
    for msg in s.get("messages") or []:
        lines.append(f"note       {msg}")
    lines.append(f"accept     {'ready' if s.get('ready_to_accept') else 'not ready'}")
    return "\n".join(lines)


def _emit(args: argparse.Namespace, data: Any, text: str) -> None:
    out = json.dumps(data, indent=2, sort_keys=True) if args.json else text
    sys.stdout.write(out + "\n")


def _summary_exit(summary: dict[str, Any]) -> int:
    return EXIT_VALIDATION if summary.get("state") in QUARANTINE_STATES else EXIT_OK


# ---- commands ----------------------------------------------------------------


def _cmd_upload(client: ImportClient, args: argparse.Namespace) -> int:
    upload_id = client.upload(
        args.file,
        args.source,
        owner=args.owner,
        account_label=args.account_label,
        as_of=args.as_of,
    )
    if args.no_wait:
        _emit(args, {"upload_id": upload_id, "state": "queued"}, f"{upload_id} queued")
        return EXIT_OK
    summary = client.wait(upload_id, timeout=args.wait_timeout)
    _emit(args, summary, _summary_text(summary))
    return _summary_exit(summary)


def _cmd_status(client: ImportClient, args: argparse.Namespace) -> int:
    if args.upload_id:
        summary = client.summary(args.upload_id)
        _emit(args, summary, _summary_text(summary))
        return _summary_exit(summary)
    rows = client.status()
    cols = [
        "upload_id",
        "institution",
        "doc_type",
        "account",
        "period",
        "status",
        "received",
    ]
    _emit(args, rows, _table(rows, cols))
    return EXIT_OK


def _cmd_preview(client: ImportClient, args: argparse.Namespace) -> int:
    summary = client.summary(args.upload_id)
    _emit(args, summary, _summary_text(summary))
    return _summary_exit(summary)


def _cmd_accept(client: ImportClient, args: argparse.Namespace) -> int:
    result = client.accept(args.upload_id)
    _emit(args, result, result["message"] or f"{result['upload_id']} accepted")
    return EXIT_OK


def _cmd_templates(client: ImportClient, args: argparse.Namespace) -> int:
    rows = client.templates()
    if args.kind:
        wanted = set(args.kind)
        rows = [r for r in rows if r["kind"] in wanted]
        if not rows:
            raise ValidationError("no template matches --kind")
    if not args.download:
        _emit(args, rows, _table(rows, ["source", "filename", "label"]))
        return EXIT_OK
    dest = Path(args.download)
    dest.mkdir(parents=True, exist_ok=True)
    targets = [(r, dest / Path(str(r.get("filename") or "")).name) for r in rows]
    clash = [p.name for _, p in targets if p.exists()]
    if clash and not args.force:
        raise ValidationError(f"would overwrite {', '.join(clash)} (use --force)")
    written = []
    for row, path in targets:
        if not path.name:
            continue
        path.write_text(client.template(row["kind"]), encoding="utf-8", newline="\n")
        written.append({"kind": row["kind"], "file": path.name})
    _emit(args, written, "\n".join(f"wrote {w['file']}" for w in written) or "(none)")
    return EXIT_OK


def _cmd_receipts(client: ImportClient, args: argparse.Namespace) -> int:
    rows = client.receipts()
    cols = [
        "accepted_at",
        "document",
        "period",
        "published",
        "skipped",
        "target",
        "file_sha256",
        "receipt_id",
    ]
    _emit(args, rows, _table(rows, cols))
    return EXIT_OK


COMMANDS = {
    "upload": _cmd_upload,
    "status": _cmd_status,
    "preview": _cmd_preview,
    "accept": _cmd_accept,
    "templates": _cmd_templates,
    "receipts": _cmd_receipts,
}


def main(argv: list[str] | None = None) -> int:
    """Entry point for the ``openbb-import`` console script."""
    args = build_parser().parse_args(argv)
    if args.verbose:
        logging.basicConfig(level=logging.DEBUG, format="%(levelname)s %(message)s")
    try:
        client = ImportClient(
            load_config(
                base_url=args.url, ca_bundle=args.ca_bundle, timeout=args.timeout
            )
        )
        return COMMANDS[args.command](client, args)
    except ImportClientError as exc:
        sys.stderr.write(f"openbb-import: {exc}\n")
        return exc.exit_code
    except (OSError, UnicodeError):
        # Backstop for the exit-code contract; never echo details (paths,
        # token or file contents).
        sys.stderr.write("openbb-import: local file or connection error\n")
        return EXIT_UNAVAILABLE


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
