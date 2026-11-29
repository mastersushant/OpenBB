r"""Tools/refresh_cusip_figi.py -- age-based FIGI refresh for sec_13f_cusip_map (#12).

Thin entry point: all logic lives in ``enrich_cusip_figi`` (``--refresh-stale``).

Usage
=====

    python -m portfolio_utils.refresh_cusip_figi --dry-run
    python -m portfolio_utils.refresh_cusip_figi --limit 100
    python -m portfolio_utils.refresh_cusip_figi --staleness-days 540 --limit 50

Accepts the same flags as ``enrich_cusip_figi.py --refresh-stale``.
"""

from __future__ import annotations

import sys

try:  # flat script (module dir on sys.path), the pattern the other tools use
    import enrich_cusip_figi
except ImportError:  # run as ``python -m portfolio_utils.refresh_cusip_figi``
    from portfolio_utils import enrich_cusip_figi


def main(argv: list[str] | None = None) -> int:
    """Run ``enrich_cusip_figi.main`` with ``--refresh-stale`` forced on."""
    args = list(sys.argv[1:] if argv is None else argv)
    if "--refresh-stale" not in args:
        args.insert(0, "--refresh-stale")
    return enrich_cusip_figi.main(args)


if __name__ == "__main__":
    sys.exit(main())
