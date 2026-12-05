"""Versioned, cited US tax tables for the advisor tax estimate (#1505, AC-14).

Every number below is copied from the cited IRS publication (or statute) for
that tax year; nothing is extrapolated or indexed here. A year that is not in
a table has no data: callers report it as ``unavailable``, never as a guess.

The owner confirms the bracket and limit years in use (``TABLE_VERSION`` is
shown with every estimate). To add a year, copy the figures from the IRS
revenue procedure / notice, cite it in ``source`` and bump ``TABLE_VERSION``.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

TABLE_VERSION = "2026-12-05.2"

# Filing statuses the tables cover. ``qss`` (qualifying surviving spouse)
# uses the joint table, as the revenue procedures' Table 1 does.
FILING_STATUSES = ("single", "mfj", "mfs", "hoh", "qss")
TABLE_STATUS = {"single": "single", "mfj": "mfj", "mfs": "mfs", "hoh": "hoh"}
TABLE_STATUS["qss"] = "mfj"

D = Decimal


@dataclass(frozen=True)
class FederalYear:
    """One tax year's federal figures (ordinary brackets, deduction, 1(h))."""

    source: str
    # status -> ((upper bound of the bracket or None for the top, rate), ...)
    brackets: dict[str, tuple[tuple[Decimal | None, Decimal], ...]]
    standard_deduction: dict[str, Decimal]
    # status -> (maximum zero rate amount, maximum 15 percent rate amount)
    capital_gains: dict[str, tuple[Decimal, Decimal]]


RATES = (D("0.10"), D("0.12"), D("0.22"), D("0.24"), D("0.32"), D("0.35"), D("0.37"))


def _b(*uppers: int) -> tuple[tuple[Decimal | None, Decimal], ...]:
    bounds: list[Decimal | None] = [D(u) for u in uppers]
    return tuple(zip([*bounds, None], RATES))


FEDERAL: dict[int, FederalYear] = {
    2025: FederalYear(
        source=(
            "Rev. Proc. 2024-40 sec. 3.01 (tax rate tables) and 3.03 (sec. 1(h)); "
            "standard deduction per Rev. Proc. 2025-32 sec. 3.01 (OBBBA, P.L. 119-21)"
        ),
        brackets={
            "mfj": _b(23_850, 96_950, 206_700, 394_600, 501_050, 751_600),
            "hoh": _b(17_000, 64_850, 103_350, 197_300, 250_500, 626_350),
            "single": _b(11_925, 48_475, 103_350, 197_300, 250_525, 626_350),
            "mfs": _b(11_925, 48_475, 103_350, 197_300, 250_525, 375_800),
        },
        standard_deduction={
            "mfj": D(31_500),
            "hoh": D(23_625),
            "single": D(15_750),
            "mfs": D(15_750),
        },
        capital_gains={
            "mfj": (D(96_700), D(600_050)),
            "mfs": (D(48_350), D(300_000)),
            "hoh": (D(64_750), D(566_700)),
            "single": (D(48_350), D(533_400)),
        },
    ),
    2026: FederalYear(
        source=(
            "Rev. Proc. 2025-32 sec. 4.01 (tax rate tables), 4.03 (sec. 1(h)) "
            "and 4.14 (standard deduction)"
        ),
        brackets={
            "mfj": _b(24_800, 100_800, 211_400, 403_550, 512_450, 768_700),
            "hoh": _b(17_700, 67_450, 105_700, 201_750, 256_200, 640_600),
            "single": _b(12_400, 50_400, 105_700, 201_775, 256_225, 640_600),
            "mfs": _b(12_400, 50_400, 105_700, 201_775, 256_225, 384_350),
        },
        standard_deduction={
            "mfj": D(32_200),
            "hoh": D(24_150),
            "single": D(16_100),
            "mfs": D(16_100),
        },
        capital_gains={
            "mfj": (D(98_900), D(613_700)),
            "mfs": (D(49_450), D(306_850)),
            "hoh": (D(66_200), D(579_600)),
            "single": (D(49_450), D(545_500)),
        },
    ),
}

# IRC sec. 1211(b): net capital loss deductible against ordinary income (not
# indexed); half for married filing separately.
CAPITAL_LOSS_LIMIT = {"mfs": D(1_500)}
CAPITAL_LOSS_LIMIT_DEFAULT = D(3_000)
CAPITAL_LOSS_SOURCE = "IRC sec. 1211(b)"

# IRC sec. 1411(b): net investment income tax thresholds (not indexed). The
# estimate does not compute the NIIT; above the threshold it warns instead.
NIIT_THRESHOLD = {
    "single": D(200_000),
    "hoh": D(200_000),
    "mfj": D(250_000),
    "qss": D(250_000),
    "mfs": D(125_000),
}
NIIT_SOURCE = "IRC sec. 1411(b)"

# IRC sec. 6654(d)(1)(B)-(C): the required annual payment is the lesser of
# 90% of the current year's tax and 100% of the prior year's tax (110% when
# the prior year's AGI exceeded $150,000, or $75,000 married filing
# separately).
SAFE_HARBOR_CURRENT = D("0.90")
SAFE_HARBOR_PRIOR = D("1.00")
SAFE_HARBOR_PRIOR_HIGH_AGI = D("1.10")
SAFE_HARBOR_AGI = D(150_000)
SAFE_HARBOR_AGI_MFS = D(75_000)
SAFE_HARBOR_SOURCE = "IRC sec. 6654(d)(1)"

# Deductions that depend on age or blindness. No age or blindness input
# exists yet, so the estimate never applies them and lists them as missing.
# IRC sec. 63(f): additional standard deduction for 65+ or blind.
ADDITIONAL_DEDUCTION_SOURCE = "IRC sec. 63(f)"
# OBBBA (P.L. 119-21) sec. 70103: senior deduction for tax years 2025-2028.
SENIOR_DEDUCTION_YEARS = frozenset({2025, 2026, 2027, 2028})
SENIOR_DEDUCTION_SOURCE = "OBBBA (P.L. 119-21), IRC sec. 151(d)(5)(C)"


@dataclass(frozen=True)
class LimitsYear:
    """One year's contribution limits (per person; HSA family per family)."""

    source: str
    deferral_401k: Decimal  # sec. 402(g)(1): 401(k), 403(b), TSP
    catch_up_50: Decimal  # sec. 414(v)(2)(B)(i)
    catch_up_60_63: Decimal  # sec. 414(v)(2)(E)(i)
    ira: Decimal  # sec. 219(b)(5)(A): traditional + Roth combined
    ira_catch_up_50: Decimal  # sec. 219(b)(5)(B)
    hsa_self: Decimal  # sec. 223(b)(2)(A)
    hsa_family: Decimal  # sec. 223(b)(2)(B)
    hsa_catch_up_55: Decimal  # sec. 223(b)(3)(B), not indexed


LIMITS: dict[int, LimitsYear] = {
    2025: LimitsYear(
        source="IRS Notice 2024-80 (plans, IRA); Rev. Proc. 2024-25 (HSA); "
        "IRC sec. 223(b)(3)(B) (HSA catch-up)",
        deferral_401k=D(23_500),
        catch_up_50=D(7_500),
        catch_up_60_63=D(11_250),
        ira=D(7_000),
        ira_catch_up_50=D(1_000),
        hsa_self=D(4_300),
        hsa_family=D(8_550),
        hsa_catch_up_55=D(1_000),
    ),
    2026: LimitsYear(
        source="IRS Notice 2025-67 (plans, IRA); Rev. Proc. 2025-19 (HSA); "
        "IRC sec. 223(b)(3)(B) (HSA catch-up)",
        deferral_401k=D(24_500),
        catch_up_50=D(8_000),
        catch_up_60_63=D(11_250),
        ira=D(7_500),
        ira_catch_up_50=D(1_100),
        hsa_self=D(4_400),
        hsa_family=D(8_750),
        hsa_catch_up_55=D(1_000),
    ),
}

# States with no individual income tax on wages, interest, dividends or
# capital gains (state constitutions / statutes; Tennessee's Hall income tax
# was fully repealed for tax years beginning 1 January 2021). Any other state
# has no table here yet, so its estimate is ``unavailable``.
NO_INCOME_TAX_STATES = frozenset({"AK", "FL", "NV", "SD", "TN", "TX", "WY"})
NO_INCOME_TAX_SOURCE = "state levies no individual income tax"


def federal(year: int) -> FederalYear | None:
    """Return the year's federal table, or None (unavailable) when not in code."""
    return FEDERAL.get(year)


def limits(year: int) -> LimitsYear | None:
    """Return the year's contribution limits, or None (unavailable)."""
    return LIMITS.get(year)
