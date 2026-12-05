"""Portfolio Manager services over the owner configuration (#1487 program).

* :mod:`portfolio_utils.pm.rollup`: the bucket rollup engine (AC-09, #1500),
  reused by drift (AC-10) and rebalance (AC-16).
* :mod:`portfolio_utils.pm.performance`: TWR/MWR and the benchmark per group
  (AC-11, #1502).
* :mod:`portfolio_utils.pm.widgets`: the Workspace widgets and route handlers
  that the import-wizard backend serves under ``/pm/<view>``.
"""
