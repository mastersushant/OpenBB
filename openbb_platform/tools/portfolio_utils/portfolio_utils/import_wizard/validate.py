"""Validate an uploaded document before any importer sees it (#1488).

Checks, in order: allow-listed extension, size limit, content type sniffed
from the bytes (must match the extension), then per format:

* CSV: no NUL bytes, a strict text encoding (UTF-8, UTF-8 with BOM, or
  Windows-1252), row/column/cell limits, and no formula-like cells
  (``=``, ``@`` or a sign followed by non-numeric text; CSV injection).
* XLSX: the ZIP container is enumerated first; macros (``vbaProject.bin``,
  macro-enabled content types), external links, ActiveX/OLE embeddings and
  unsafe member paths are rejected. Cells are read as values only
  (openpyxl ``read_only=True, data_only=True, keep_vba=False,
  keep_links=False``): formulas are never evaluated, cached values are used.
* ZIP: enumerated first; unsafe paths (absolute, drive letters,
  backslashes, ``..``), symlinks, encryption, nested archives, too many
  members, oversize members and suspicious compression ratios are
  rejected. Members are read in memory with a hard byte cap (never
  extracted to disk). Exactly one CSV/XLSX member may be imported; PDFs
  inside are kept as evidence only.
* PDF: evidence only (no extraction in v1); active content (JavaScript,
  launch actions, embedded files, XFA, rich media) is rejected.
* YAML (owner configuration, #1493): strict UTF-8, one document, a mapping
  at the top, no anchors/aliases (billion-laughs), no explicit tags, no
  duplicate keys, bounded depth and node count; parsed with PyYAML's safe
  loader only. The tree is returned in ``Validated.tree``.

Failures return ``Validated(ok=False, reason=...)``; the reason never
contains file content.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import PurePosixPath
from typing import Any

import yaml

MIME = {
    ".csv": "text/csv",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".zip": "application/zip",
    ".pdf": "application/pdf",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
}
TABULAR = (".csv", ".xlsx")
ENCODINGS = ("utf-8-sig", "cp1252")

_FORMULA_LIKE = re.compile(r"^\s*[=@]")
_SIGNED_NUMERIC = re.compile(r"^\s*[+-]\s*\(?\$?\s*[\d,]*\.?\d*\s*%?\)?\s*$")
_DASHES = re.compile(r"^-{2,3}$")
_PDF_ACTIVE = re.compile(rb"/(?:JavaScript|JS|Launch|EmbeddedFile|RichMedia|XFA)\b")
_XLSX_FORBIDDEN = (
    "vbaproject",
    "externallink",
    "activex",
    "embeddings/",
    "oleobject",
    "macrosheets/",
    "dialogsheets/",
)


@dataclass(frozen=True)
class Limits:
    """Size and shape limits (defaults suit monthly bank/brokerage exports)."""

    max_bytes: int = 10 * 1024 * 1024
    max_rows: int = 50_000
    max_cols: int = 64
    max_cell_chars: int = 2_000
    zip_max_members: int = 20
    zip_max_total_bytes: int = 50 * 1024 * 1024
    zip_max_ratio: int = 100
    yaml_max_depth: int = 8
    yaml_max_nodes: int = 50_000


@dataclass
class Validated:
    """Outcome of :func:`validate`. ``rows`` is only set for tabular files."""

    ok: bool
    ext: str = ""
    mime: str = ""
    kind: str = ""  # "csv" | "xlsx" | "pdf"
    reason: str = ""
    encoding: str = ""
    rows: list[list[str]] = field(default_factory=list)
    tree: Any = None  # parsed YAML (kind == "yaml" only)
    warnings: list[str] = field(default_factory=list)


def safe_extension(filename: str) -> str:
    """Return the lower-case, allow-listed extension of a client file name.

    The name itself is never used as a path; only its suffix is kept.
    """
    base = (filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    ext = PurePosixPath(base).suffix.lower()
    return ext if ext in MIME else ""


def _fail(reason: str, ext: str = "") -> Validated:
    return Validated(ok=False, ext=ext, mime=MIME.get(ext, ""), reason=reason)


def sniff(data: bytes) -> str:
    """Content type from magic bytes: ``zip``, ``pdf``, ``text`` or ``binary``."""
    if data.startswith(b"PK\x03\x04") or data.startswith(b"PK\x05\x06"):
        return "zip"
    if data.lstrip()[:5] == b"%PDF-":
        return "pdf"
    if b"\x00" in data[:65536]:
        return "binary"
    return "text"


def validate(data: bytes, filename: str, limits: Limits | None = None) -> Validated:
    """Validate ``data`` uploaded as ``filename``; never raises on bad input."""
    limits = limits or Limits()
    ext = safe_extension(filename)
    if not ext:
        return _fail("unsupported file type (allowed: .csv, .xlsx, .zip, .pdf, .yaml)")
    if not data:
        return _fail("empty file", ext)
    if len(data) > limits.max_bytes:
        return _fail(f"file larger than the {limits.max_bytes} byte limit", ext)
    sniffed = sniff(data)
    expected = {
        ".csv": "text",
        ".xlsx": "zip",
        ".zip": "zip",
        ".pdf": "pdf",
        ".yaml": "text",
        ".yml": "text",
    }[ext]
    if sniffed != expected:
        return _fail("content does not match the file extension", ext)
    try:
        if ext == ".csv":
            result = _validate_csv(data, limits)
        elif ext == ".xlsx":
            result = _validate_xlsx(data, limits)
        elif ext == ".zip":
            result = _validate_zip(data, limits)
        elif ext in (".yaml", ".yml"):
            result = _validate_yaml(data, limits)
        else:
            result = _validate_pdf(data)
    except (
        zipfile.BadZipFile,
        ValueError,
        KeyError,
        OSError,
        EOFError,
        TypeError,
    ) as exc:
        # openpyxl/zipfile raise a variety of errors on malformed files.
        return _fail(f"unreadable or malformed file ({type(exc).__name__})", ext)
    result.ext = ext
    result.mime = MIME[ext]
    return result


def formula_like(cell: str) -> bool:
    """Return True for spreadsheet-formula-like text (CSV injection)."""
    if _FORMULA_LIKE.match(cell):
        return True
    stripped = cell.strip()
    if _DASHES.match(stripped):
        return False  # Fidelity's "--" (no value): no formula can follow
    return stripped[:1] in ("+", "-") and not _SIGNED_NUMERIC.match(stripped)


def _check_rows(rows: list[list[str]], limits: Limits) -> str:
    """Return a quarantine reason for bad tabular content, else ``""``."""
    if len(rows) > limits.max_rows:
        return f"more than {limits.max_rows} rows"
    if sum(1 for r in rows if any(c.strip() for c in r)) < 2:
        return "no data rows"
    for row in rows:
        if len(row) > limits.max_cols:
            return f"more than {limits.max_cols} columns"
        for cell in row:
            if len(cell) > limits.max_cell_chars:
                return "cell longer than the limit"
            if formula_like(cell):
                return "formula-like cell content (possible CSV injection)"
    return ""


def _validate_csv(data: bytes, limits: Limits) -> Validated:
    if b"\x00" in data:
        return _fail("binary content in a CSV file")
    text = None
    encoding = ""
    for encoding in ENCODINGS:
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return _fail("unsupported text encoding")
    csv.field_size_limit(limits.max_cell_chars + 1)
    try:
        rows = [list(r) for r in csv.reader(io.StringIO(text, newline=""))]
    except csv.Error:
        return _fail("malformed CSV structure")
    reason = _check_rows(rows, limits)
    if reason:
        return _fail(reason)
    return Validated(ok=True, kind="csv", encoding=encoding, rows=rows)


def _unsafe_member(info: zipfile.ZipInfo) -> str:
    """Reason a ZIP member is unsafe, else ``""``."""
    name = info.filename
    if not name or name.startswith("/") or "\\" in name or ":" in name:
        return "unsafe path in archive"
    if any(part == ".." for part in name.split("/")):
        return "unsafe path in archive"
    mode = (info.external_attr >> 16) & 0o170000
    if mode == 0o120000:
        return "symlink in archive"
    if info.flag_bits & 0x1:
        return "encrypted archive member"
    return ""


def _check_container(zf: zipfile.ZipFile, limits: Limits) -> str:
    infos = zf.infolist()
    if len(infos) > max(limits.zip_max_members, 1) * 50:
        return "too many archive members"
    total = 0
    for info in infos:
        reason = _unsafe_member(info)
        if reason:
            return reason
        total += info.file_size
        if total > limits.zip_max_total_bytes:
            return "archive expands beyond the decompression limit"
        if (
            info.compress_size
            and info.file_size / info.compress_size > limits.zip_max_ratio
        ):
            return "suspicious compression ratio"
    return ""


def _read_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo, cap: int) -> bytes:
    """Read one member with a hard cap (headers may lie about sizes)."""
    with zf.open(info) as handle:
        data = handle.read(cap + 1)
    if len(data) > cap:
        raise ValueError("member exceeds cap")
    return data


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%m/%d/%Y")
    if isinstance(value, date):
        return value.strftime("%m/%d/%Y")
    if isinstance(value, float):
        return (
            format(value, "f").rstrip("0").rstrip(".") if value % 1 else str(int(value))
        )
    return str(value)


def _validate_xlsx(data: bytes, limits: Limits) -> Validated:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        reason = _check_container(zf, limits)
        if reason:
            return _fail(reason)
        names = [i.filename.lower() for i in zf.infolist()]
        if any(any(bad in n for bad in _XLSX_FORBIDDEN) for n in names):
            return _fail("workbook has macros, external links or embedded objects")
        if "[content_types].xml" not in names:
            return _fail("not an XLSX workbook")
        ctypes = _read_member(
            zf, zf.getinfo("[Content_Types].xml"), limits.max_bytes
        ).lower()
        if b"macroenabled" in ctypes or b"vbaproject" in ctypes:
            return _fail("workbook has macros, external links or embedded objects")
        has_formulas = any(
            n.startswith("xl/worksheets/")
            and re.search(
                rb"<f[ >/]", _read_member(zf, info, limits.zip_max_total_bytes)
            )
            for n, info in zip(names, zf.infolist())
        )
    # Imported late: only workbook uploads need openpyxl.
    import openpyxl  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    workbook = openpyxl.load_workbook(
        io.BytesIO(data),
        read_only=True,
        data_only=True,
        keep_vba=False,
        keep_links=False,
    )
    try:
        sheet = workbook.worksheets[0]
        rows: list[list[str]] = []
        for values in sheet.iter_rows(values_only=True):
            if len(rows) >= limits.max_rows + 1:
                break
            rows.append([_cell_text(v) for v in values[: limits.max_cols + 1]])
    finally:
        workbook.close()
    while rows and not any(c.strip() for c in rows[-1]):
        rows.pop()
    reason = _check_rows(rows, limits)
    if reason:
        return _fail(reason)
    warnings = (
        ["workbook contains formulas: cached values used, nothing evaluated"]
        if has_formulas
        else []
    )
    return Validated(ok=True, kind="xlsx", rows=rows, warnings=warnings)


def _validate_zip(data: bytes, limits: Limits) -> Validated:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > limits.zip_max_members:
            return _fail("too many archive members")
        reason = _check_container(zf, limits)
        if reason:
            return _fail(reason)
        tabular: list[tuple[zipfile.ZipInfo, str]] = []
        pdfs: list[zipfile.ZipInfo] = []
        for info in infos:
            ext = PurePosixPath(info.filename).suffix.lower()
            if ext in TABULAR:
                tabular.append((info, ext))
            elif ext == ".pdf":
                pdfs.append(info)
            else:
                return _fail("unsupported or nested file inside the archive")
        if len(tabular) > 1:
            return _fail("archive holds more than one CSV/XLSX; upload them separately")
        for info in pdfs:
            inner = _validate_pdf(_read_member(zf, info, limits.max_bytes))
            if not inner.ok:
                return _fail(f"archive member rejected: {inner.reason}")
        if not tabular:
            if not pdfs:
                return _fail("empty archive")
            return Validated(
                ok=True, kind="pdf", warnings=["PDFs are kept as evidence only"]
            )
        info, ext = tabular[0]
        member = _read_member(zf, info, limits.max_bytes)
    inner = validate(member, f"member{ext}", limits)
    if not inner.ok:
        return _fail(f"archive member rejected: {inner.reason}")
    inner.warnings.append("imported from the single CSV/XLSX inside the archive")
    return inner


def _validate_pdf(data: bytes) -> Validated:
    if _PDF_ACTIVE.search(data):
        return _fail("PDF has active content (scripts, launch actions or attachments)")
    return Validated(ok=True, kind="pdf", warnings=["PDFs are kept as evidence only"])


class _UnhashableKey(Exception):
    """A YAML mapping key is not a plain scalar."""


class _StrictLoader(yaml.SafeLoader):  # pylint: disable=too-many-ancestors
    """Safe loader that refuses duplicate mapping keys."""

    def construct_mapping(self, node: Any, deep: bool = False) -> Any:
        seen = set()
        for key_node, _ in node.value:
            if not isinstance(key_node, yaml.ScalarNode):
                raise _UnhashableKey()
            key = self.construct_object(key_node, deep=deep)
            if key in seen:
                raise ValueError("duplicate key")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def _yaml_shape(node: Any, depth: int, limits: Limits, count: list[int]) -> str:
    count[0] += 1
    if depth > limits.yaml_max_depth:
        return "YAML nested too deeply"
    if count[0] > limits.yaml_max_nodes:
        return "YAML has too many entries"
    children: list[Any] = []
    if isinstance(node, yaml.MappingNode):
        children = [n for pair in node.value for n in pair]
    elif isinstance(node, yaml.SequenceNode):
        children = list(node.value)
    for child in children:
        reason = _yaml_shape(child, depth + 1, limits, count)
        if reason:
            return reason
    return ""


def _validate_yaml(data: bytes, limits: Limits) -> Validated:  # noqa: PLR0911
    if b"\x00" in data:
        return _fail("binary content in a YAML file")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _fail("YAML must be UTF-8 text")
    try:
        for token in yaml.scan(text, Loader=yaml.SafeLoader):
            if isinstance(token, (yaml.AnchorToken, yaml.AliasToken)):
                return _fail("YAML anchors and aliases are not allowed")
            if isinstance(token, yaml.TagToken):
                return _fail("YAML tags are not allowed")
        node = yaml.compose(text, Loader=yaml.SafeLoader)
        if not isinstance(node, yaml.MappingNode):
            return _fail("YAML must be a mapping at the top level")
        reason = _yaml_shape(node, 0, limits, [0])
        if reason:
            return _fail(reason)
        tree = yaml.load(text, Loader=_StrictLoader)  # noqa: S506  # nosec B506
    except _UnhashableKey:
        return _fail("YAML mapping keys must be plain scalars")
    except yaml.YAMLError:
        return _fail("malformed YAML")
    except RecursionError:
        return _fail("YAML nested too deeply")
    except ValueError:
        return _fail("YAML has duplicate keys")
    except TypeError:  # defensive: e.g. an unhashable key reaching a dict
        return _fail("YAML mapping keys must be plain scalars")
    if _has_formula(tree):
        return _fail("formula-like text (possible CSV injection)")
    return Validated(ok=True, kind="yaml", encoding="utf-8", tree=tree)


def _has_formula(value: Any) -> bool:
    if isinstance(value, str):
        return formula_like(value)
    if isinstance(value, dict):
        return any(_has_formula(k) or _has_formula(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_has_formula(v) for v in value)
    return False
