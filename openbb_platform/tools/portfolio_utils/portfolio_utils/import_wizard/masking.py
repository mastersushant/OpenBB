"""Shared account-label masking (#1493 AC-02, mirrors #1492 AC-01).

A label may carry at most the last four numerals of an account number. Numerals
are counted over the WHOLE label, so separators (``1234-5678-9012``,
``123 456 789``) cannot hide a number. An unsafe label is replaced by
``Account (****NNNN)``.
"""

from __future__ import annotations

import re

MAX_LABEL_DIGITS = 4
_DIGIT = re.compile(r"\d")


def digit_count(label: str) -> int:
    """Total number of numerals in ``label`` (separators ignored)."""
    return len(_DIGIT.findall(label or ""))


def is_masked_ok(label: str) -> bool:
    """Return True when ``label`` carries at most 4 numerals in total."""
    return digit_count(label) <= MAX_LABEL_DIGITS


def mask_label(label: str) -> str:
    """``label`` unchanged when masked, else ``Account (****NNNN)`` (last 4)."""
    if is_masked_ok(label):
        return label
    nums = "".join(_DIGIT.findall(label))
    return f"Account (****{nums[-4:]})"
