# Changelog

All notable changes to `openbb-fmp-trading`. Version stays at 0.1.0 until the
first tagged release.

## [Unreleased] - 0.1.0

### Added
- Extension scaffold, core data models, RiskManager with 8 gates, BandwidthMeter
  and `doctor` (Phase 1).
- `openbb_core_journal` NDJSON event journal and MySQL-backed state store.
- Market-hours execution: `IntradaySession`, tick loop, paper broker, flat-by-close,
  Tier-1 caching through `fmp_cached` (Phase 2).
- Agentic layer behind the `[agent]` extra: pre-open and post-close turns, Claude
  backend with deterministic fallback, token/cost caps, configurable LLM base URL,
  stdio MCP server and Jinja narrator (Phase 3).
- AlertManager v1 (price threshold, percent change, volume spike) with the NG7
  dual sink, alert CLI/router with a persisted `alerts.json`, and `market_snapshot`
  (Phase 4).
- Reporting and replay: `report()` for Markdown, JSON and XLSX, deterministic
  `replay()`, and the `openbb-daytrade` CLI (Phase 5).
- XLSX report: techtrade's 6-sheet base workbook plus IntradayFills, Vetoes,
  PerSymbolPnL, TickSummary, AlertLog and PositionLedger sheets.
- Optional extras `xlsxwriter` and `validation` in `pyproject.toml`.

### Security
- Report writes refuse symlinks and escape from the output jail; agent base URL
  rejects userinfo and requires https off loopback; tool results are treated as
  untrusted.
