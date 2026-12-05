"""Shared account and number masking for labels that leave a module.

Rule: count ALL digits in a label, ignoring separators (spaces, dots, dashes,
slashes). With more than 4 digits the label is masked down to ``****NNNN``
(the last 4) and no other digit survives in the free text.
"""

from __future__ import annotations

import re

MAX_DIGITS = 4
# A digit run, possibly split by separators ("4111-1111", "1.234.567", "12 34").
_DIGIT_RUN = re.compile(r"\d+(?:[\s.\-/,_]*\d+)*")


def digit_count(text: str | None) -> int:
    """Return the number of digits in ``text``, separators ignored."""
    return sum(ch.isdigit() for ch in (text or ""))


def is_masked_ok(text: str | None) -> bool:
    """Return True when ``text`` carries at most 4 digits."""
    return digit_count(text) <= MAX_DIGITS


def strip_digits(text: str | None) -> str:
    """Return ``text`` with every digit run (and its separators) removed."""
    out = _DIGIT_RUN.sub(" ", text or "")
    return re.sub(r"\s+", " ", out).strip(" -")


def mask_label(text: str | None) -> str:
    """Return the label unchanged with <= 4 digits, else words plus ``****NNNN``."""
    label = (text or "").strip()
    if is_masked_ok(label):
        return label
    last4 = "".join(ch for ch in label if ch.isdigit())[-MAX_DIGITS:]
    words = strip_digits(label)
    return f"{words} ****{last4}".strip()
