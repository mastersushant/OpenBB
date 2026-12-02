"""
Complete Flattened Database Schema for FMP Cached Provider

Database tables with actual columns mapped from OpenBB model fields.
This enables proper relational queries and consistent DataFrame mapping.
Simple database-backed response persistence. Only truly ephemeral tables
(quotes, market hours, MCP ephemeral rows, complementary yields) are listed in
``CACHE_EXPIRY_RULES`` and pruned by ``prune_expired_cache``; every other table
is non-expiring. Durable tables (statements, ETF holdings, profile, peers,
institutional ownership) keep their rows for good: their reader TTL is a
refresh-after interval, not an expiry (#1302).
"""

# pylint: disable=too-many-lines

import logging
import os
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .database import auto_create_enabled, execute_query, safe_identifier

logger = logging.getLogger(__name__)


def get_table_name(base_name: str) -> str:
    """Get table name with test prefix if in test mode.

    Every ``base_name`` is validated by :func:`safe_identifier` BEFORE the
    ``test_`` prefix is applied (bd-9loj/20zx). ~60 create-table functions
    in this module f-string-interpolate the return value of this helper
    into ``CREATE TABLE`` DDL, so a structurally-enforced allowlist here
    protects the entire surface without changing any of the ~60 callers.

    Raises
    ------
    ValueError
        If ``base_name`` (or the ``test_``-prefixed composed name) fails
        the MySQL identifier allowlist.
    """
    # Validate the base BEFORE composition — a malicious base combined
    # with the ``test_`` prefix would still contain the injection payload
    # (``test_balance_sheet; DROP TABLE users; --``).
    safe_identifier(base_name)
    is_test_mode = os.getenv("FMP_CACHE_TEST_MODE", "false").lower() == "true"
    if is_test_mode:
        # Compose and re-validate — the ``test_`` prefix can only produce
        # a valid identifier if the base was already valid (which we just
        # checked), but the re-validation is defense-in-depth against a
        # future refactor that swaps in a different prefix source.
        composed = f"test_{base_name}"
        return safe_identifier(composed)
    return base_name


def should_auto_create() -> bool:
    """Check if automatic database/table creation is enabled.

    Same decision as ``init_database()``: see ``database.auto_create_enabled``.
    """
    return auto_create_enabled()


def create_analyst_estimates_table():
    """Create analyst_estimates table with common financial data columns."""
    table_name = get_table_name("analyst_estimates")
    query = f"""
    CREATE TABLE IF NOT EXISTS {table_name} (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_available_indices_table():
    """Create available_indices table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS available_indices (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_balance_sheet_table():
    """Create balance_sheet table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS balance_sheet (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        -- #1303: the statement history key (rows upsert on it).
        UNIQUE KEY uk_symbol_period_date (symbol, period, date)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_balance_sheet_growth_table():
    """Create balance_sheet_growth table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS balance_sheet_growth (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_calendar_dividend_table():
    """Create calendar_dividend table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS calendar_dividend (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_calendar_earnings_table():
    """Create calendar_earnings table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS calendar_earnings (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_calendar_events_table():
    """Create calendar_events table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS calendar_events (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_calendar_ipo_table():
    """Create calendar_ipo table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS calendar_ipo (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_calendar_splits_table():
    """Create calendar_splits table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS calendar_splits (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_cash_flow_table():
    """Create cash_flow table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS cash_flow (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        -- #1303: the statement history key (rows upsert on it).
        UNIQUE KEY uk_symbol_period_date (symbol, period, date)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_cash_flow_growth_table():
    """Create cash_flow_growth table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS cash_flow_growth (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_company_filings_table():
    """Create company_filings table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS company_filings (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period),
        -- Held-symbol + time-window scans (#189): symbol = ? AND is_valid
        -- AND date >= ? ORDER BY date DESC (utils/cache_manager.py).
        INDEX idx_company_filings_symbol_valid_date (symbol, is_valid, date)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_company_news_table():
    """Create company_news table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS company_news (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period),
        -- Held-symbol + time-window scans (#189): symbol = ? AND is_valid
        -- AND date >= ? ORDER BY date DESC (utils/cache_manager.py).
        INDEX idx_company_news_symbol_valid_date (symbol, is_valid, date)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_crypto_historical_table():
    """Create crypto_historical table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS crypto_historical (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        UNIQUE KEY unique_symbol_date_period (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_crypto_search_table():
    """Create crypto_search table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS crypto_search (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_currency_historical_table():
    """Create currency_historical table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS currency_historical (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        UNIQUE KEY unique_symbol_date_period (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_currency_pairs_table():
    """Create currency_pairs table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS currency_pairs (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_currency_snapshots_table():
    """Create currency_snapshots table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS currency_snapshots (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_discovery_filings_table():
    """Create discovery_filings table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS discovery_filings (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_earnings_call_transcript_table():
    """Create earnings_call_transcript table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS earnings_call_transcript (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_economic_calendar_table():
    """Create economic_calendar table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS economic_calendar (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_equity_gainers_table():
    """Create equity_gainers table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS equity_gainers (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_equity_historical_table():
    """Create equity_historical table optimized for FMP equity historical data."""
    query = """
    CREATE TABLE IF NOT EXISTS equity_historical (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        -- Core identifier fields (REQUIRED)
        symbol VARCHAR(50) NOT NULL,
        date DATE NOT NULL,

        -- Standard OHLCV data (from EquityHistoricalData base model)
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,

        -- Dividend data (from FMP /dividends endpoint)
        dividend DECIMAL(15,6) DEFAULT NULL,

        -- FMP-specific additional fields (from FMPEquityHistoricalData)
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(12,6) DEFAULT NULL,

        -- Query context fields (for multi-interval and adjustment support)
        interval_type VARCHAR(10) DEFAULT '1d',
        adjustment_type VARCHAR(20) DEFAULT 'splits_only',

        -- Gap filling metadata (for holiday/weekend fills)
        is_filled BOOLEAN DEFAULT FALSE,
        fill_source_date DATE DEFAULT NULL,
        fill_type ENUM('previous_close', 'next_open') DEFAULT NULL,

        -- Caching metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_symbol_date_interval (symbol, date, interval_type),
        INDEX idx_interval_adjustment (interval_type, adjustment_type),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),

        -- Unique constraint to prevent duplicates
        UNIQUE KEY unique_symbol_date_interval_adjustment (symbol, date, interval_type, adjustment_type)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_equity_losers_table():
    """Create equity_losers table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS equity_losers (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_equity_most_active_table():
    """Create equity_most_active table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS equity_most_active (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_equity_ownership_table():
    """Create equity_ownership table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS equity_ownership (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_equity_peers_table():
    """Create equity_peers table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS equity_peers (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_equity_profile_table():
    """Create equity_profile table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS equity_profile (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        UNIQUE KEY unique_symbol (symbol)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_equity_quote_table():
    """Create equity_quote table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS equity_quote (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_equity_screener_table():
    """Create equity_screener table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS equity_screener (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_esg_score_table():
    """Create esg_score table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS esg_score (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_etf_countries_table():
    """Create etf_countries table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS etf_countries (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_etf_equity_exposure_table():
    """Create etf_equity_exposure table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS etf_equity_exposure (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_etf_holdings_table():
    """Create etf_holdings table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS etf_holdings (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_etf_info_table():
    """Create etf_info table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS etf_info (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_etf_search_table():
    """Create etf_search table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS etf_search (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_etf_sectors_table():
    """Create etf_sectors table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS etf_sectors (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_executive_compensation_table():
    """Create executive_compensation table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS executive_compensation (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_financial_ratios_table():
    """Create financial_ratios table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS financial_ratios (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        -- bd-hyzu: defense-in-depth UNIQUE against duplicate rows from
        -- concurrent writers (or external tools bypassing
        -- _store_financial_ratios). The DELETE+INSERT race that
        -- motivated this bead was closed by PR #418 (bd-n3sf) via
        -- atomic replace_rows(); this UNIQUE prevents ANY future code
        -- path from silently duplicating a (symbol, date, period, currency)
        -- row.
        --
        -- PR #427 silent-failure-hunter P0: currency IS in the key even
        -- though FMP currently returns one currency per (symbol, date,
        -- period). Widens the key defensively so a dual-listed ADR or
        -- IFRS-vs-USD reporter emitting multi-currency rows doesn't
        -- silently collapse to one row on dedupe.
        UNIQUE KEY uk_symbol_date_period_currency
            (symbol, date, period, currency)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_forward_ebitda_estimates_table():
    """Create forward_ebitda_estimates table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS forward_ebitda_estimates (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_forward_eps_estimates_table():
    """Create forward_eps_estimates table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS forward_eps_estimates (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_government_trades_table():
    """Create government_trades table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS government_trades (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_historical_dividends_table():
    """Create historical_dividends table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS historical_dividends (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_historical_employees_table():
    """Create historical_employees table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS historical_employees (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_historical_eps_table():
    """Create historical_eps table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS historical_eps (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_historical_market_cap_table():
    """Create historical_market_cap table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS historical_market_cap (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_historical_splits_table():
    """Create historical_splits table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS historical_splits (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def ensure_financial_ratios_unique_index():
    """Migrate existing financial_ratios tables to add UNIQUE constraint (bd-hyzu).

    Idempotent migration for existing installs, guarded by a module-level
    ran-once flag (PR #427 code-reviewer P1): the migration fires at most
    ONCE per process. Fresh installs still pay one round-trip on the
    first ``_store_financial_ratios`` call (dedupe is a no-op; ALTER TABLE
    fails with 1061 which is caught) — subsequent stores are zero
    overhead.

    Steps (both wrapped in narrow error handling):
    1. NULL currency becomes '' (MySQL treats NULL as distinct in UNIQUE).
       No row is deleted (#1415).
    2. Dedupe duplicates keeping the newest by cached_at (id tie-break).
    3. ALTER TABLE ADD UNIQUE. Idempotent — MySQL raises 1061 "Duplicate
       key name" on repeat runs / fresh installs (constraint already
       inline in CREATE TABLE). Caught at DEBUG so no log noise.

    Errno taxonomy (PR #427 code-reviewer P2):
    - 1061 "Duplicate key name": expected on fresh installs and repeats.
      Silently caught at DEBUG.
    - 1062 "Duplicate entry for key uk_...": UNEXPECTED — means dedupe
      missed a duplicate (should not happen). Logged at WARNING with the
      original error message so operators can investigate. Migration
      flag remains False so next call retries.
    - Other errors: logged at WARNING, flag stays False so a retry can
      happen.
    """
    global _FR_MIGRATION_RAN  # noqa: PLW0603  # pylint: disable=global-statement
    with _FR_MIGRATION_LOCK:
        if _FR_MIGRATION_RAN:  # pylint: disable=used-before-assignment
            return

        # Step 1 (bd-hyzu / PR #427 P1, #1415): a NULL currency would bypass
        # the UNIQUE constraint (NULL is distinct), so it becomes ''. Rows are
        # never deleted here: the store is persistent. FMP always populates
        # symbol/date/period, so those are not touched.
        null_cleanup_sql = """
        UPDATE financial_ratios SET currency = ''
        WHERE currency IS NULL
        """
        try:
            execute_query(null_cleanup_sql)
        except Exception as exc:
            logger.debug("financial_ratios NULL-cleanup skipped: %s", exc)

        # Step 2: dedupe (symbol, date, period, currency) keeping newest
        # by cached_at. PR #427 silent-failure-hunter P0: including
        # currency prevents collapsing legitimately-distinct multi-
        # currency rows for the same (symbol, date, period).
        dedupe_sql = """
        DELETE fr1 FROM financial_ratios fr1
        INNER JOIN financial_ratios fr2
          ON fr1.symbol = fr2.symbol
         AND fr1.date = fr2.date
         AND fr1.period = fr2.period
         AND fr1.currency = fr2.currency
         AND (fr1.cached_at < fr2.cached_at
              OR (fr1.cached_at = fr2.cached_at AND fr1.id < fr2.id))
        """
        try:
            execute_query(dedupe_sql)
        except Exception as exc:
            # Log but don't fail — dedupe is best-effort. If it fails, the
            # ADD UNIQUE below may also fail (that failure is handled).
            logger.debug("financial_ratios dedupe skipped: %s", exc)

        # Step 3: add UNIQUE constraint. Truly idempotent — pre-check
        # for the index before attempting ALTER, so on repeat runs we
        # never hit the 1061 "Duplicate key name" error path (which
        # execute_query logs at ERROR level *before* our try/except
        # can suppress it, producing noisy log output and tripping
        # caplog assertions in tests). See #776.
        try:
            existing = execute_query(
                "SHOW INDEX FROM financial_ratios WHERE Key_name = %s",
                ("uk_symbol_date_period_currency",),
            )
        except Exception as exc:
            # If we can't even query indexes, skip the ADD attempt and
            # keep the flag False so a subsequent call retries.
            logger.warning("financial_ratios: SHOW INDEX pre-check failed: %s", exc)
            return
        if existing:
            logger.debug(
                "financial_ratios UNIQUE(symbol, date, period, currency) "
                "already present — skipping ALTER"
            )
        else:
            add_unique_sql = """
            ALTER TABLE financial_ratios
            ADD UNIQUE KEY uk_symbol_date_period_currency
                (symbol, date, period, currency)
            """
            try:
                execute_query(add_unique_sql)
                logger.info(
                    "financial_ratios: added UNIQUE(symbol, date, period, "
                    "currency) constraint (bd-hyzu)"
                )
            except Exception as exc:
                msg = str(exc)
                # Errno 1061 = "Duplicate key name" — a race, not a
                # steady-state error. Silent at DEBUG.
                if "1061" in msg or "Duplicate key name" in msg:
                    logger.debug(
                        "financial_ratios UNIQUE already present (race): %s",
                        exc,
                    )
                elif "1062" in msg or "Duplicate entry" in msg:
                    # Errno 1062 = "Duplicate entry for key" — UNEXPECTED.
                    # Dedupe missed something (NULL rows, race, or a corner
                    # case). Log LOUDLY so operators can investigate + flag
                    # stays False for next-call retry.
                    logger.warning(
                        "financial_ratios UNIQUE constraint could not be added — "
                        "duplicates remain after dedupe (bd-hyzu): %s",
                        exc,
                    )
                    return  # keep flag False for retry
                else:
                    # Other errors (permissions, disconnect, etc.) — log +
                    # keep flag False so a retry has a chance.
                    logger.warning("financial_ratios UNIQUE ADD failed: %s", exc)
                return

        # All 3 steps completed (or ADD UNIQUE hit 1061 which is expected).
        # Flag the migration as done so we skip the network round-trips on
        # subsequent calls in this process.
        _FR_MIGRATION_RAN = True


# Module-level guard for ensure_financial_ratios_unique_index. Set True
# after first successful (or expected-fail=1061) run so subsequent
# aextract_data calls skip the migration entirely (PR #427 code-reviewer
# P1: pre-review the migration fired on every fetch — 2 MySQL round-trips
# per call forever). Thread-safe via _FR_MIGRATION_LOCK.
_FR_MIGRATION_RAN = False
_FR_MIGRATION_LOCK = threading.Lock()


def _reset_fr_migration_flag_for_tests():
    """Test-only helper to reset the ran-once flag between tests."""
    global _FR_MIGRATION_RAN  # noqa: PLW0603  # pylint: disable=global-statement
    with _FR_MIGRATION_LOCK:
        _FR_MIGRATION_RAN = False


def create_income_statement_table():
    """Create income_statement table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS income_statement (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        -- #1303: the statement history key (rows upsert on it).
        UNIQUE KEY uk_symbol_period_date (symbol, period, date)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_income_statement_growth_table():
    """Create income_statement_growth table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS income_statement_growth (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_index_constituents_table():
    """Create index_constituents table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS index_constituents (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_index_historical_table():
    """Create index_historical table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS index_historical (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        UNIQUE KEY unique_symbol_date_period (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_insider_trading_table():
    """Create insider_trading table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS insider_trading (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_institutional_ownership_table():
    """Create institutional_ownership table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS institutional_ownership (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_key_executives_table():
    """Create key_executives table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS key_executives (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_key_metrics_table():
    """Create key_metrics table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS key_metrics (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        UNIQUE KEY uk_symbol_period_date (symbol, period, date)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_market_snapshots_table():
    """Create market_snapshots table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS market_snapshots (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_nport_disclosure_table():
    """Create nport_disclosure table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS nport_disclosure (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_price_performance_table():
    """Create price_performance table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS price_performance (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_price_target_table():
    """Create price_target table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS price_target (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_price_target_consensus_table():
    """Create price_target_consensus table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS price_target_consensus (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_revenue_business_line_table():
    """Create revenue_business_line table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS revenue_business_line (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_revenue_geographic_table():
    """Create revenue_geographic table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS revenue_geographic (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_risk_premium_table():
    """Create risk_premium table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS risk_premium (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_share_statistics_table():
    """Create share_statistics table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS share_statistics (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_treasury_rates_table():
    """Create treasury_rates table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS treasury_rates (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_complementary_market_yields_table():
    """Create complementary_market_yields table for TNX and similar series."""
    table_name = get_table_name("complementary_market_yields")
    query = f"""
    CREATE TABLE IF NOT EXISTS {table_name} (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        UNIQUE KEY unique_symbol_date (symbol, date)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_world_news_table():
    """Create world_news table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS world_news (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period),
        -- Time-window scans (#189), no per-symbol filter: is_valid = TRUE
        -- AND date >= ? ORDER BY date DESC (utils/cache_manager.py).
        INDEX idx_world_news_valid_date (is_valid, date)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_yield_curve_table():
    """Create yield_curve table with common financial data columns."""
    query = """
    CREATE TABLE IF NOT EXISTS yield_curve (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) DEFAULT NULL,
        date DATE DEFAULT NULL,
        period VARCHAR(20) DEFAULT NULL,
        currency VARCHAR(10) DEFAULT NULL,
        exchange VARCHAR(50) DEFAULT NULL,
        open DECIMAL(15,6) DEFAULT NULL,
        high DECIMAL(15,6) DEFAULT NULL,
        low DECIMAL(15,6) DEFAULT NULL,
        close DECIMAL(15,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        vwap DECIMAL(15,6) DEFAULT NULL,
        change_amount DECIMAL(15,6) DEFAULT NULL,
        change_percent DECIMAL(8,6) DEFAULT NULL,
        company_name VARCHAR(255) DEFAULT NULL,
        sector VARCHAR(100) DEFAULT NULL,
        industry VARCHAR(100) DEFAULT NULL,
        country VARCHAR(100) DEFAULT NULL,
        market_cap BIGINT DEFAULT NULL,
        price DECIMAL(15,6) DEFAULT NULL,
        beta DECIMAL(8,6) DEFAULT NULL,
        description TEXT DEFAULT NULL,
        ceo VARCHAR(255) DEFAULT NULL,
        employees INT DEFAULT NULL,
        website VARCHAR(255) DEFAULT NULL,
        revenue BIGINT DEFAULT NULL,
        cost_of_revenue BIGINT DEFAULT NULL,
        gross_profit BIGINT DEFAULT NULL,
        operating_expenses BIGINT DEFAULT NULL,
        operating_income BIGINT DEFAULT NULL,
        net_income BIGINT DEFAULT NULL,
        eps DECIMAL(8,6) DEFAULT NULL,
        eps_diluted DECIMAL(8,6) DEFAULT NULL,
        total_assets BIGINT DEFAULT NULL,
        total_liabilities BIGINT DEFAULT NULL,
        total_equity BIGINT DEFAULT NULL,
        cash_and_cash_equivalents BIGINT DEFAULT NULL,
        total_debt BIGINT DEFAULT NULL,
        working_capital BIGINT DEFAULT NULL,
        operating_cash_flow BIGINT DEFAULT NULL,
        investing_cash_flow BIGINT DEFAULT NULL,
        financing_cash_flow BIGINT DEFAULT NULL,
        free_cash_flow BIGINT DEFAULT NULL,
        capital_expenditure BIGINT DEFAULT NULL,
        pe_ratio DECIMAL(15,6) DEFAULT NULL,
        pb_ratio DECIMAL(15,6) DEFAULT NULL,
        debt_to_equity DECIMAL(15,6) DEFAULT NULL,
        current_ratio DECIMAL(15,6) DEFAULT NULL,
        roe DECIMAL(15,6) DEFAULT NULL,
        roa DECIMAL(15,6) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        additional_fields JSON DEFAULT NULL,

        -- Standard metadata
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        -- Performance indexes
        INDEX idx_symbol (symbol),
        INDEX idx_date (date),
        INDEX idx_symbol_date (symbol, date),
        INDEX idx_period (period),
        INDEX idx_currency (currency),
        INDEX idx_exchange (exchange),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),
        INDEX idx_composite (symbol, date, period)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_equity_intraday_historical_table():
    """Create equity_intraday_historical table (fmp-day-trading PRD §5.2)."""
    query = """
    CREATE TABLE IF NOT EXISTS equity_intraday_historical (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,

        symbol VARCHAR(50) NOT NULL,
        interval_type VARCHAR(10) NOT NULL,
        ts DATETIME(0) NOT NULL,
        -- UTC bar start (#1386): tells the two fall-back hours apart.
        ts_utc DATETIME(0) NOT NULL,

        open_price DECIMAL(18,6) DEFAULT NULL,
        high_price DECIMAL(18,6) DEFAULT NULL,
        low_price DECIMAL(18,6) DEFAULT NULL,
        close_price DECIMAL(18,6) DEFAULT NULL,
        volume BIGINT DEFAULT NULL,

        is_extended BOOLEAN DEFAULT FALSE,
        additional_fields JSON DEFAULT NULL,

        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        INDEX idx_symbol (symbol),
        INDEX idx_symbol_interval_ts (symbol, interval_type, ts DESC),
        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid),

        UNIQUE KEY unique_symbol_interval_ts_utc (symbol, interval_type, ts_utc)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_aftermarket_quote_table():
    """Create aftermarket_quote table (fmp-day-trading PRD §5.2 — 60s TTL)."""
    query = """
    CREATE TABLE IF NOT EXISTS aftermarket_quote (
        symbol VARCHAR(50) NOT NULL PRIMARY KEY,

        price DECIMAL(18,6) DEFAULT NULL,
        bid DECIMAL(18,6) DEFAULT NULL,
        ask DECIMAL(18,6) DEFAULT NULL,
        bid_size INTEGER DEFAULT NULL,
        ask_size INTEGER DEFAULT NULL,
        volume BIGINT DEFAULT NULL,
        timestamp DATETIME(0) DEFAULT NULL,

        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        is_valid BOOLEAN DEFAULT TRUE,

        INDEX idx_cached_at (cached_at),
        INDEX idx_is_valid (is_valid)

    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_ttl_cache_table():
    """Create ttl_cache — backing store for create_ttl_wrapper_class (P2.2).

    One row per (cache_name, cache_key). The wrapper writes on MISS (via
    INSERT ... ON DUPLICATE KEY UPDATE) and reads on HIT. Cache eviction
    is TTL-based inside the wrapper's SELECT clause (cached_at > cutoff);
    stale rows are overwritten on the next MISS rather than deleted, which
    keeps the write path a single statement.

    Distinct from the per-fetcher caches (equity_historical, aftermarket_quote,
    etc.) — those own their own tables with domain-specific columns. This
    is the generic JSON-blob store for any fetcher wrapped by
    create_ttl_wrapper_class (currently just ExchangeMarketHours; future
    candidates: holidays, market_status snapshots).
    """
    query = """
    CREATE TABLE IF NOT EXISTS ttl_cache (
        cache_name VARCHAR(80) NOT NULL,
        cache_key  CHAR(64)    NOT NULL,
        payload    JSON        NOT NULL,
        cached_at  TIMESTAMP   NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (cache_name, cache_key),
        INDEX idx_cached_at (cached_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


def create_fmp_trading_state_table():
    """Create fmp_trading_state — backing store for state_store.py (P3.0 / D6).

    Persistent key-value state used by the two agent turns (P3.1 pre-open,
    P3.2 post-close) and their deterministic fallbacks. One row per
    (state_key, scope). Payload is a JSON blob so heterogeneous state
    keys (``list[str]`` for watchlist, full ``DailyPlan`` dict for last
    plan, dict for session summary) share one table without per-key
    migrations.

    Scope column supports multi-profile setups later (paper vs. live)
    without a schema change — Phase 3 hardcodes ``scope='default'``.

    Resilience contract lives in state_store.py itself: DB failure ->
    load returns None, save is best-effort. Serialization bugs
    (TypeError/ValueError/JSONDecodeError) PROPAGATE — a narrow except
    tuple prevents 'we have a bug' from masquerading as 'DB down'
    (design-review A7).

    Distinct from the endpoint-specific caches (equity_historical,
    aftermarket_quote, etc.) and from the generic ``ttl_cache`` (P2.2):
    those are read-through caches for FMP payloads; this is durable
    session-adjacent state that outlives any single fetch.
    """
    query = """
    CREATE TABLE IF NOT EXISTS fmp_trading_state (
        state_key  VARCHAR(80) NOT NULL,
        scope      VARCHAR(80) NOT NULL DEFAULT 'default',
        payload    JSON        NOT NULL,
        updated_at TIMESTAMP   NOT NULL DEFAULT CURRENT_TIMESTAMP
                                 ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (state_key, scope),
        INDEX idx_updated_at (updated_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    return execute_query(query)


# ---------------------------------------------------------------------------
# fmp_cached MCP server store (#1300). Column definitions are shared with
# openbb_fmp_cached_mcp.store (its tests assert they match). All three keep raw
# FMP JSON; only fmp_mcp_ephemeral is prunable (see EXPIRABLE_CACHE_TABLES).
# (Per-date series tables are deferred to #1310, series gap-fill.)
# ---------------------------------------------------------------------------

FMP_MCP_TABLE_COLUMNS: dict[str, str] = {
    "fmp_mcp_document": (
        "cache_key CHAR(64) NOT NULL PRIMARY KEY, tool VARCHAR(64) NOT NULL, "
        "endpoint VARCHAR(96) NOT NULL, path VARCHAR(128) NOT NULL, query_json MEDIUMTEXT NOT NULL, "
        "retention VARCHAR(16) NOT NULL, status SMALLINT NOT NULL, body LONGBLOB NOT NULL, "
        "fetched_at DATETIME NOT NULL, refresh_after DATETIME NULL"
    ),
    "fmp_mcp_ephemeral": (
        "cache_key CHAR(64) NOT NULL PRIMARY KEY, tool VARCHAR(64) NOT NULL, "
        "endpoint VARCHAR(96) NOT NULL, path VARCHAR(128) NOT NULL, query_json MEDIUMTEXT NOT NULL, "
        "retention VARCHAR(16) NOT NULL, status SMALLINT NOT NULL, body LONGBLOB NOT NULL, "
        "fetched_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, "
        "INDEX idx_fmp_mcp_ephemeral_expires_at (expires_at)"
    ),
    "fmp_mcp_feed_item": (
        "family VARCHAR(128) NOT NULL, item_id CHAR(64) NOT NULL, row_json MEDIUMTEXT NOT NULL, "
        "fetched_at DATETIME NOT NULL, PRIMARY KEY (family, item_id)"
    ),
}


def _fmp_mcp_table_creator(base_name: str):
    def create():
        # Unprefixed even in FMP_CACHE_TEST_MODE: the MCP store and the prune
        # rule always use these exact names.
        table = safe_identifier(base_name)
        return execute_query(
            f"CREATE TABLE IF NOT EXISTS {table} ({FMP_MCP_TABLE_COLUMNS[base_name]}) "
            "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
        )

    create.__name__ = f"create_{base_name}_table"
    create.__doc__ = f"Create {base_name} (fmp_cached MCP store, #1300)."
    return create


def create_fmp_mcp_tables(only: list[str] | None = None) -> dict[str, object]:
    """Create the fmp_cached MCP store tables (#1300); idempotent.

    Kept out of :data:`FLATTENED_TABLES`, whose consumers treat every entry as
    an entity data table. The MCP server creates these on startup; operators
    can call this to pre-create them.
    """
    names = only if only is not None else list(FMP_MCP_TABLE_COLUMNS)
    return {name: _fmp_mcp_table_creator(name)() for name in names}


# Complete table configuration for all 67 entities
FLATTENED_TABLES = {
    "aftermarket_quote": {"schema": create_aftermarket_quote_table},
    "analyst_estimates": {"schema": create_analyst_estimates_table},
    "available_indices": {"schema": create_available_indices_table},
    "balance_sheet": {"schema": create_balance_sheet_table},
    "balance_sheet_growth": {"schema": create_balance_sheet_growth_table},
    "calendar_dividend": {"schema": create_calendar_dividend_table},
    "calendar_earnings": {"schema": create_calendar_earnings_table},
    "calendar_events": {"schema": create_calendar_events_table},
    "calendar_ipo": {"schema": create_calendar_ipo_table},
    "calendar_splits": {"schema": create_calendar_splits_table},
    "cash_flow": {"schema": create_cash_flow_table},
    "cash_flow_growth": {"schema": create_cash_flow_growth_table},
    "company_filings": {"schema": create_company_filings_table},
    "company_news": {"schema": create_company_news_table},
    "crypto_historical": {"schema": create_crypto_historical_table},
    "crypto_search": {"schema": create_crypto_search_table},
    "currency_historical": {"schema": create_currency_historical_table},
    "currency_pairs": {"schema": create_currency_pairs_table},
    "currency_snapshots": {"schema": create_currency_snapshots_table},
    "discovery_filings": {"schema": create_discovery_filings_table},
    "earnings_call_transcript": {"schema": create_earnings_call_transcript_table},
    "economic_calendar": {"schema": create_economic_calendar_table},
    "equity_gainers": {"schema": create_equity_gainers_table},
    "equity_historical": {"schema": create_equity_historical_table},
    "equity_intraday_historical": {"schema": create_equity_intraday_historical_table},
    "equity_losers": {"schema": create_equity_losers_table},
    "equity_most_active": {"schema": create_equity_most_active_table},
    "equity_ownership": {"schema": create_equity_ownership_table},
    "equity_peers": {"schema": create_equity_peers_table},
    "equity_profile": {"schema": create_equity_profile_table},
    "equity_quote": {"schema": create_equity_quote_table},
    "equity_screener": {"schema": create_equity_screener_table},
    "esg_score": {"schema": create_esg_score_table},
    "etf_countries": {"schema": create_etf_countries_table},
    "etf_equity_exposure": {"schema": create_etf_equity_exposure_table},
    "etf_holdings": {"schema": create_etf_holdings_table},
    "etf_info": {"schema": create_etf_info_table},
    "etf_search": {"schema": create_etf_search_table},
    "etf_sectors": {"schema": create_etf_sectors_table},
    "executive_compensation": {"schema": create_executive_compensation_table},
    "financial_ratios": {"schema": create_financial_ratios_table},
    # fmp_trading_state — Phase 3 P3.0 (D6): persistent state for the two
    # agent turns and their deterministic fallbacks. See
    # openbb_fmp_trading.core.state_store.
    "fmp_trading_state": {"schema": create_fmp_trading_state_table},
    "forward_ebitda_estimates": {"schema": create_forward_ebitda_estimates_table},
    "forward_eps_estimates": {"schema": create_forward_eps_estimates_table},
    "government_trades": {"schema": create_government_trades_table},
    "historical_dividends": {"schema": create_historical_dividends_table},
    "historical_employees": {"schema": create_historical_employees_table},
    "historical_eps": {"schema": create_historical_eps_table},
    "historical_market_cap": {"schema": create_historical_market_cap_table},
    "historical_splits": {"schema": create_historical_splits_table},
    "income_statement": {"schema": create_income_statement_table},
    "income_statement_growth": {"schema": create_income_statement_growth_table},
    "index_constituents": {"schema": create_index_constituents_table},
    "index_historical": {"schema": create_index_historical_table},
    "insider_trading": {"schema": create_insider_trading_table},
    "institutional_ownership": {"schema": create_institutional_ownership_table},
    "key_executives": {"schema": create_key_executives_table},
    "key_metrics": {"schema": create_key_metrics_table},
    "market_snapshots": {"schema": create_market_snapshots_table},
    "nport_disclosure": {"schema": create_nport_disclosure_table},
    "price_performance": {"schema": create_price_performance_table},
    "price_target": {"schema": create_price_target_table},
    "price_target_consensus": {"schema": create_price_target_consensus_table},
    "revenue_business_line": {"schema": create_revenue_business_line_table},
    "revenue_geographic": {"schema": create_revenue_geographic_table},
    "risk_premium": {"schema": create_risk_premium_table},
    "share_statistics": {"schema": create_share_statistics_table},
    "treasury_rates": {"schema": create_treasury_rates_table},
    # ttl_cache — Phase 2 P2.2: generic JSON-blob TTL cache backing
    # create_ttl_wrapper_class (ExchangeMarketHours + future 24h-TTL fetchers).
    "ttl_cache": {"schema": create_ttl_cache_table},
    "complementary_market_yields": {"schema": create_complementary_market_yields_table},
    "world_news": {"schema": create_world_news_table},
    "yield_curve": {"schema": create_yield_curve_table},
}


def create_analyst_grades_table():
    """Create analyst_grades table (#997 / #1022).

    Stores the raw per-firm grade timeline returned by FMP's
    ``/stable/grades`` endpoint. Aggregated into rating counts by
    ``FMPCachedAnalystRecommendationsFetcher.transform_data``.

    Primary key: ``(symbol, date, grading_company)`` — ON DUPLICATE KEY
    UPDATE on insert so re-fetch is idempotent (upserts the current row
    if the firm re-issued a grade on the same date; otherwise adds a new
    row).
    """
    query = """
    CREATE TABLE IF NOT EXISTS analyst_grades (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        symbol VARCHAR(50) NOT NULL,
        date DATE NOT NULL,
        grading_company VARCHAR(255) NOT NULL,
        previous_grade VARCHAR(100) DEFAULT NULL,
        new_grade VARCHAR(100) DEFAULT NULL,
        action VARCHAR(50) DEFAULT NULL,
        data_json JSON DEFAULT NULL,
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY uq_analyst_grades_symbol_date_firm (symbol, date, grading_company),
        INDEX idx_analyst_grades_symbol (symbol),
        INDEX idx_analyst_grades_date (date)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """
    # pylint: disable=import-outside-toplevel,redefined-outer-name
    from openbb_fmp_cached.utils.database import execute_query

    execute_query(query)
    return True


def create_analyst_estimates_history_table():
    """Create analyst_estimates_history companion table (#998 / #1025).

    Snapshots the CURRENT analyst_estimates row every time we refetch
    from FMP, keyed by ``(symbol, date, period, snapshot_date)``.
    Enables surprise% math: ``(actual - estimate_as_of_release_date) /
    estimate_as_of_release_date`` for the Equity Profile widget.

    Design doc: docs/design/998-analyst-estimates-history.md

    Same-day re-fetches overwrite (ON DUPLICATE KEY UPDATE). Across-day
    fetches append a new snapshot row.
    """
    query = """
    CREATE TABLE IF NOT EXISTS analyst_estimates_history (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        symbol VARCHAR(50) NOT NULL,
        date DATE NOT NULL,
        period VARCHAR(20) NOT NULL,
        snapshot_date DATE NOT NULL,
        estimated_revenue_low DECIMAL(20,2) DEFAULT NULL,
        estimated_revenue_high DECIMAL(20,2) DEFAULT NULL,
        estimated_revenue_avg DECIMAL(20,2) DEFAULT NULL,
        estimated_eps_low DECIMAL(10,4) DEFAULT NULL,
        estimated_eps_high DECIMAL(10,4) DEFAULT NULL,
        estimated_eps_avg DECIMAL(10,4) DEFAULT NULL,
        number_analysts_estimated_revenue INT DEFAULT NULL,
        number_analysts_estimated_eps INT DEFAULT NULL,
        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY uq_history_symbol_period_snapshot (symbol, date, period, snapshot_date),
        INDEX idx_history_symbol_period (symbol, period),
        INDEX idx_history_snapshot (snapshot_date)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """
    # pylint: disable=import-outside-toplevel,redefined-outer-name
    from openbb_fmp_cached.utils.database import execute_query

    execute_query(query)
    return True


def create_available_directory_tables():
    """Create the 4 FMP available-* directory tables (W4 / #1052-#1055).

    Each holds a small (<200 row) directory that FMP publishes without
    parameters: exchanges, sectors, industries, countries. Storage
    strategy is TRUNCATE + INSERT on every refresh (idempotent, cheap
    on small tables).
    """
    # pylint: disable=import-outside-toplevel,redefined-outer-name
    from openbb_fmp_cached.utils.database import execute_query

    for table in (
        "available_exchanges",
        "available_sectors",
        "available_industries",
        "available_countries",
    ):
        execute_query(f"""
        CREATE TABLE IF NOT EXISTS {table} (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            data_json JSON NOT NULL,
            cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
    return True


def create_symbol_list_tables():
    """Create the 5 FMP symbol-list tables (W4 / #1045-#1050).

    Each holds a bounded but larger directory (10k-50k rows) that FMP
    publishes without parameters:

    - ``stock_list`` (#1045)
    - ``etf_list`` (#1049)
    - ``actively_trading_list`` (#1050)
    - ``financial_statement_symbol_list`` (#1046)
    - ``cik_list`` (#1047)

    Same JSON-blob shape as the available-* tables; TRUNCATE + INSERT
    refresh strategy. Larger row counts are still trivially cheap
    because they're read-once, keyed by table identity not row PK.
    """
    # pylint: disable=import-outside-toplevel,redefined-outer-name
    from openbb_fmp_cached.utils.database import execute_query

    for table in (
        "stock_list",
        "etf_list",
        "actively_trading_list",
        "financial_statement_symbol_list",
        "cik_list",
    ):
        execute_query(f"""
        CREATE TABLE IF NOT EXISTS {table} (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            data_json JSON NOT NULL,
            cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
    return True


def create_market_directory_tables():
    """Create the 4 FMP market-directory tables (W4 batch 3 / #1158 #1173 #1182 #1197).

    Companion of :func:`create_symbol_list_tables` for the 4 no-param
    market-reference endpoints (commodities/crypto/forex/indexes lists).
    Same schema — small JSON blobs, TRUNCATE + INSERT refresh.
    """
    # pylint: disable=import-outside-toplevel,redefined-outer-name
    from openbb_fmp_cached.utils.database import execute_query

    for table in (
        "commodities_list",
        "cryptocurrency_list",
        "forex_list",
        "index_list",
    ):
        execute_query(f"""
        CREATE TABLE IF NOT EXISTS {table} (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            data_json JSON NOT NULL,
            cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
    return True


def create_reference_directory_tables():
    """Create the 5 FMP reference-directory tables (W4 batch 4).

    #1102 #1110 #1167 #1168 #1169 — index constituents (S&P/NASDAQ/DJIA),
    CFTC COT list, market-risk-premium. Same JSON-blob schema.
    """
    # pylint: disable=import-outside-toplevel,redefined-outer-name
    from openbb_fmp_cached.utils.database import execute_query

    for table in (
        "sp500_constituent",
        "nasdaq_constituent",
        "dowjones_constituent",
        "commitment_of_traders_list",
        "market_risk_premium",
    ):
        execute_query(f"""
        CREATE TABLE IF NOT EXISTS {table} (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            data_json JSON NOT NULL,
            cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
    return True


def create_historical_directory_tables():
    """Create the 5 FMP historical-directory tables (W4 batch 5).

    #1048 #1094 #1170 #1171 #1172 — historical index constituents,
    symbol-change, shares-float-all. Same JSON-blob schema.
    """
    # pylint: disable=import-outside-toplevel,redefined-outer-name
    from openbb_fmp_cached.utils.database import execute_query

    for table in (
        "historical_sp500_constituent",
        "historical_nasdaq_constituent",
        "historical_dowjones_constituent",
        "symbol_change",
        "shares_float_all",
    ):
        execute_query(f"""
        CREATE TABLE IF NOT EXISTS {table} (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            data_json JSON NOT NULL,
            cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
    return True


def create_all_flattened_tables():
    """Create all flattened database tables.

    Iterates the :data:`FLATTENED_TABLES` registry and invokes each
    schema-creator in turn. Returns a mapping of ``{table_name:
    schema_result}`` for successfully-created tables.

    Failure semantics (bd-jt4r)
    ---------------------------
    On the FIRST DDL failure the loop aborts and re-raises the
    underlying exception so the operator sees the failure at init time
    rather than at first cache read. Pre-fix this function swallowed
    every ``Exception`` and stashed a stringified error under the
    table name in the results dict — leaving the DB half-provisioned
    with no alarm and no downstream check for the sentinel string.

    Status is emitted via the module's :data:`logger` at ``INFO`` level
    (successes) and ``ERROR`` level with traceback (failures). The
    caller controls stdout/stderr routing via the standard logging
    handler chain; ASCII-only messages so the log line encodes cleanly
    under Windows ``cp1252`` consoles (the fork runs on Windows via
    ``.venv_win`` per CLAUDE.md).

    Returns
    -------
    dict[str, Any]
        Mapping of table name to whatever ``config['schema']()`` returns
        for that table (typically a truthy sentinel or None).

    Raises
    ------
    Exception
        Whatever the first failing ``config['schema']()`` call raises,
        propagated verbatim (callers expect the underlying DDL exception
        type, so ``raise ... from exc`` chaining is deliberately not
        used).
    """
    results = {}
    logger.info("Creating %d flattened database tables...", len(FLATTENED_TABLES))

    for table_name, config in FLATTENED_TABLES.items():
        try:
            result = config["schema"]()
        except Exception:
            # bd-jt4r: raise on first failure. Pre-fix a bare
            # ``except Exception`` swallowed every DDL error and left
            # the DB half-provisioned. logger.exception records the
            # full traceback for the operator; the raise then aborts
            # the loop so downstream tables are NOT half-created.
            logger.exception(
                "DDL failed while creating flattened table %r; aborting "
                "further table creation (bd-jt4r).",
                table_name,
            )
            raise
        results[table_name] = result
        logger.info("Created flattened table: %s", table_name)

    return results


# Public alias — shares the full docstring (including the bd-jt4r failure
# semantics + logging contract) with the underlying function. Rebound as
# a name rather than wrapped in a function so callers get the identical
# behavior + docstring without a stale duplicate.
#
# Production callers of this alias (verified via grep across the repo):
#   - openbb_fmp_cached/utils/database.py::init_database (auto-create path)
#   - openbb_fmp_cached/utils/__init__.py (re-exported public symbol)
#   - openbb_platform/providers/fmp_cached/setup_database.py
# All three previously received the pre-fix return-dict-with-stringified-
# errors and did not check for the ``"Error: "`` sentinel; the switch to
# raise-on-first-failure is a strict improvement for each — schema-init
# failure now surfaces immediately instead of degrading downstream cache
# reads.
create_all_tables = create_all_flattened_tables


# ---------------------------------------------------------------------------
# Phase 2 P2.1 — intraday tier-1 tables
# ---------------------------------------------------------------------------
# These two tables back the tier-1 gap-detection / TTL caches promoted from
# tier-2 passthrough per fmp-day-trading PRD §5.2. See
# openbb_fmp_cached/models/equity_intraday_historical.py and
# openbb_fmp_cached/models/aftermarket_quote.py for the fetchers that read
# and write them.
#
# equity_intraday_historical: one row per (symbol, interval_type, ts_utc).
#   ``ts`` stays the naive New York bar start the API returns; ``ts_utc``
#   keeps the DST fall-back hours apart (#1386). Tables created before that
#   are migrated by scripts/fmp_cached_migrate_intraday_utc.py, never here.
#   Same-session tail bars are marked is_valid=FALSE so the next call
#   refetches them (critical correctness rule: a 5-min bar opened at 10:00
#   doesn't finalize until 10:05, so a mid-session read at 10:03 has an
#   incomplete last bar).
#
# aftermarket_quote: one row per symbol with a 60s TTL. HIT if
#   cached_at > now - 60s; MISS otherwise. No gap detection.


# ---------------------------------------------------------------------------
# Cache expiry and pruning (#1292)
# ---------------------------------------------------------------------------
# Only tables whose reader applies a freshness predicate on ``cached_at`` have
# expiry semantics. A row older than that reader's TTL is never served again;
# the reader refetches and rewrites it. Pruning such rows is therefore safe and
# only reclaims space. Every other table in this database is non-expiring:
# historical caches (for example ``equity_historical``), reference lists,
# ``sp500_constituents`` (it serves stale rows as a fallback), and the operator
# tables that share the database (EOD snapshots, paper ledger, trading state,
# audit and schema metadata). Those are never touched here.
#
# Expiry is measured on the database clock (``SELECT CURRENT_TIMESTAMP``),
# the same clock that stamps ``cached_at`` on write.

_PRUNE_MAX_BATCH_SIZE = 10_000
_DAY_SECONDS = 86_400


@dataclass(frozen=True)
class CacheExpiryRule:
    """Expiry rule for one cache table (or one partition of ``ttl_cache``).

    ``ttl_seconds`` must equal the TTL the table's reader applies, so a row the
    rule treats as expired is a row no reader would serve.
    """

    table: str
    ttl_seconds: int
    key_columns: tuple[str, ...] = ("id",)
    partition_column: str | None = None
    partition_value: str | None = None
    test_prefixed: bool = False
    timestamp_column: str = "cached_at"
    #: The table's timestamps are written in UTC by the application (not by the
    #: database clock), so the cutoff is taken from UTC_TIMESTAMP() (#1309).
    utc_clock: bool = False
    #: The table may not exist yet (created by an optional component, e.g. the
    #: MCP server); a missing table counts as nothing to prune, not an error.
    optional: bool = False

    @property
    def label(self) -> str:
        """Report key: the table, plus the partition value when there is one."""
        if self.partition_value is None:
            return self.table
        return f"{self.table}[{self.partition_value}]"


# Explicit allowlist. A table must be named here, independently of the rules
# below, before ``prune_expired_cache`` will issue any SQL against it. Only
# truly ephemeral tables belong here. The durable tables (balance_sheet,
# cash_flow, income_statement, key_metrics, financial_ratios, etf_holdings,
# equity_profile, equity_peers, institutional_ownership) are never pruned:
# their readers refetch after the refresh interval and keep the last good copy
# when FMP fails (#1302).
EXPIRABLE_CACHE_TABLES: frozenset[str] = frozenset(
    {
        "aftermarket_quote",
        "ttl_cache",
        "complementary_market_yields",
        "equity_quote",
        # fmp_cached MCP server (#1300): the only prunable MCP table. Its
        # persistent tables (fmp_mcp_document, fmp_mcp_feed_item) are never
        # listed here.
        "fmp_mcp_ephemeral",
    }
)

# Defence in depth: operator tables that share the database. Refused even if
# a future edit adds them to the allowlist.
_PROTECTED_TABLES: frozenset[str] = frozenset(
    {"fmp_trading_state", "schema_version", "snapshot_job", "snapshot_job_error"}
)
_PROTECTED_PREFIXES: tuple[str, ...] = ("pi_", "_pi_", "paper_", "snapshot")

# TTLs mirror the readers (contract-tested in tests/test_cache_expiry.py):
# models/<name>.py *_TTL_* constants, models/exchange_market_hours.py and
# complementary/free_yield_service.py DEFAULT_TTL_HOURS.
CACHE_EXPIRY_RULES: tuple[CacheExpiryRule, ...] = (
    CacheExpiryRule("aftermarket_quote", 60, key_columns=("symbol",)),
    CacheExpiryRule(
        "ttl_cache",
        _DAY_SECONDS,
        key_columns=("cache_name", "cache_key"),
        partition_column="cache_name",
        partition_value="ExchangeMarketHours",
    ),
    CacheExpiryRule("complementary_market_yields", _DAY_SECONDS, test_prefixed=True),
    CacheExpiryRule("equity_quote", 300),
    # Each fmp_mcp_ephemeral row carries its own expiry; its reader serves a
    # row only while now < expires_at, so the rule's TTL is 0 on that column.
    CacheExpiryRule(
        "fmp_mcp_ephemeral",
        0,
        key_columns=("cache_key",),
        timestamp_column="expires_at",
        utc_clock=True,
        optional=True,
    ),
)


def _is_protected_table(name: str) -> bool:
    base = name[len("test_") :] if name.startswith("test_") else name
    return (
        base in _PROTECTED_TABLES
        or base.startswith(_PROTECTED_PREFIXES)
        or "audit" in base
    )


def _require_expirable(table: str) -> None:
    """Raise unless ``table`` is on the allowlist and is not an operator table."""
    if table not in EXPIRABLE_CACHE_TABLES or _is_protected_table(table):
        raise ValueError(
            f"{table!r} is not an expiring cache table; prune refuses it. "
            f"Allowed: {sorted(EXPIRABLE_CACHE_TABLES)}"
        )


def _resolve_rule_table(rule: CacheExpiryRule) -> str:
    """Return the physical table name for ``rule`` after allowlist checks."""
    _require_expirable(rule.table)
    name = get_table_name(rule.table) if rule.test_prefixed else rule.table
    for column in (*rule.key_columns, rule.timestamp_column):
        safe_identifier(column)
    if rule.partition_column is not None:
        safe_identifier(rule.partition_column)
    return safe_identifier(name)


def describe_db_error(exc: BaseException) -> str:
    """Return ``"<ExceptionType> <code>"`` without the driver's message text."""
    from openbb_fmp_cached.utils.database import (  # pylint: disable=import-outside-toplevel
        describe_db_error as _describe,
    )

    return _describe(exc)


def _is_missing_table(exc: BaseException) -> bool:
    """Return True for "table does not exist" (MySQL 1146, SQLite "no such table")."""
    code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
    return code == 1146 or "no such table" in str(exc).lower()


def _optional_table_absent(table: str) -> bool:
    """Return True when ``information_schema`` says ``table`` does not exist.

    Asking first keeps the driver from logging a connection ERROR for the
    optional table on hosts that never ran the MCP server (#1313). Any failure
    of the probe itself (no ``information_schema``, e.g. SQLite) falls through
    to the per-table handling in :func:`prune_expired_cache`.
    """
    try:
        rows = execute_query(
            "SELECT 1 AS present FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name = %s",
            (table,),
        )
    except Exception:  # noqa: BLE001 - the probe is best effort
        return False
    return not rows


def _database_now(utc: bool = False) -> datetime:
    """Read the database clock, the clock that stamps ``cached_at``.

    ``utc=True`` reads ``UTC_TIMESTAMP()`` for tables whose timestamps the
    application writes in UTC (``fmp_mcp_ephemeral``, #1309).
    """
    clock = "UTC_TIMESTAMP()" if utc else "CURRENT_TIMESTAMP"
    rows = execute_query(f"SELECT {clock} AS db_now")  # noqa: S608 (constant)
    value = rows[0]["db_now"]
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def _expired_predicate(
    rule: CacheExpiryRule, cutoff: datetime
) -> tuple[str, tuple[Any, ...]]:
    clause = f"{rule.timestamp_column} < %s"
    params: tuple[Any, ...] = (cutoff,)
    if rule.partition_column is not None:
        clause += f" AND {rule.partition_column} = %s"
        params += (rule.partition_value,)
    return clause, params


def _prune_rule(
    rule: CacheExpiryRule,
    table: str,
    cutoff: datetime,
    dry_run: bool,
    batch_size: int,
) -> dict[str, int]:
    where, where_params = _expired_predicate(rule, cutoff)
    if dry_run:
        rows = execute_query(
            f"SELECT COUNT(*) AS expired FROM {table} WHERE {where}",  # noqa: S608
            where_params,
        )
        return {"ttl_seconds": rule.ttl_seconds, "rows": int(rows[0]["expired"])}

    keys = ", ".join(rule.key_columns)
    select_sql = (
        f"SELECT {keys} FROM {table} WHERE {where} "  # noqa: S608
        f"ORDER BY {rule.timestamp_column} LIMIT %s"
    )
    match = " AND ".join(f"{column} = %s" for column in rule.key_columns)
    deleted = batches = 0
    while True:
        batch = execute_query(select_sql, (*where_params, batch_size))
        if not batch:
            break
        key_params = tuple(row[c] for row in batch for c in rule.key_columns)
        key_clause = " OR ".join(f"({match})" for _ in batch)
        # The expiry predicate is repeated so a row refreshed between the
        # SELECT and the DELETE survives.
        count = execute_query(
            f"DELETE FROM {table} WHERE ({key_clause}) AND {where}",  # noqa: S608
            (*key_params, *where_params),
        )
        batches += 1
        deleted += int(count or 0)
        if not count:
            logger.warning(
                "fmp_cached prune: %s selected %d expired rows but deleted 0; "
                "stopping this table",
                rule.label,
                len(batch),
            )
            break
        if len(batch) < batch_size:
            break
    return {"ttl_seconds": rule.ttl_seconds, "rows": deleted, "batches": batches}


def prune_expired_cache(
    *,
    dry_run: bool = False,
    batch_size: int = 1000,
    tables: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Delete (or with ``dry_run`` count) expired rows in the expiring caches.

    Only tables in :data:`EXPIRABLE_CACHE_TABLES` with a rule in
    :data:`CACHE_EXPIRY_RULES` are touched, in batches of at most
    ``batch_size`` rows, with every value passed as a query parameter.

    Parameters
    ----------
    dry_run : bool
        Count expired rows without deleting anything.
    batch_size : int
        Rows per DELETE, 1 to 10000.
    tables : Iterable[str] | None
        Restrict to these base table names. Any name outside the allowlist
        raises ``ValueError`` before any SQL runs.

    Returns
    -------
    dict
        ``{"dry_run", "batch_size", "tables": {label: {"ttl_seconds", "rows",
        ["batches"]}}, "errors": {label: message}, "total"}``. ``rows`` is the
        number deleted, or the number that would be deleted on a dry run.
    """
    if not 1 <= batch_size <= _PRUNE_MAX_BATCH_SIZE:
        raise ValueError(
            f"batch_size must be between 1 and {_PRUNE_MAX_BATCH_SIZE}; "
            f"got {batch_size}"
        )
    rules = CACHE_EXPIRY_RULES
    if tables is not None:
        wanted = list(tables)
        for name in wanted:
            _require_expirable(name)
        rules = tuple(rule for rule in rules if rule.table in wanted)
    resolved = [(rule, _resolve_rule_table(rule)) for rule in rules]

    report: dict[str, Any] = {
        "dry_run": dry_run,
        "batch_size": batch_size,
        "tables": {},
        "errors": {},
        "total": 0,
    }
    if not resolved:
        return report
    # Every clock the selected rules need (session and UTC, #1309) is read up
    # front: if one cannot be read, nothing can be pruned and the caller sees
    # the connection error (CLI exit 2) rather than a per-table error (#1313).
    clocks: dict[bool, datetime] = {}
    for utc in sorted({rule.utc_clock for rule, _ in resolved}):
        clocks[utc] = _database_now(utc=utc)
    for rule, table in resolved:
        if rule.optional and _optional_table_absent(table):
            report["tables"][rule.label] = {
                "ttl_seconds": rule.ttl_seconds,
                "rows": 0,
                "missing": True,
            }
            continue
        try:
            cutoff = clocks[rule.utc_clock] - timedelta(seconds=rule.ttl_seconds)
            entry = _prune_rule(rule, table, cutoff, dry_run, batch_size)
        except Exception as exc:  # noqa: BLE001 - one table must not stop the rest
            if rule.optional and _is_missing_table(exc):
                entry = {"ttl_seconds": rule.ttl_seconds, "rows": 0, "missing": True}
                report["tables"][rule.label] = entry
                continue
            # Type and driver error code only: driver messages can carry the
            # host or user name, which must not reach logs or reports.
            report["errors"][rule.label] = describe_db_error(exc)
            logger.warning(
                "fmp_cached prune: %s failed: %s", rule.label, describe_db_error(exc)
            )
            continue
        report["tables"][rule.label] = entry
        report["total"] += entry["rows"]
        logger.info(
            "fmp_cached prune: %s %s rows=%d ttl=%ds",
            rule.label,
            "expired" if dry_run else "deleted",
            entry["rows"],
            rule.ttl_seconds,
        )
    logger.info(
        "fmp_cached prune complete: dry_run=%s total=%d errors=%d",
        dry_run,
        report["total"],
        len(report["errors"]),
    )
    return report


def cleanup_expired_cache(
    *,
    dry_run: bool = False,
    batch_size: int = 1000,
    tables: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Prune expired cache rows; alias of :func:`prune_expired_cache`.

    Behaviour change (#1292): before this release the function was a no-op
    that returned a message. It now DELETES expired rows by default. Pass
    ``dry_run=True`` to only count them.
    """
    return prune_expired_cache(dry_run=dry_run, batch_size=batch_size, tables=tables)


def get_table_names():
    """Get all table names for the cached provider."""
    return list(FLATTENED_TABLES.keys())


def table_exists(table_name: str) -> bool:
    """Check if a table exists in the schema."""
    return table_name in FLATTENED_TABLES


def get_common_field_names():
    """Get list of common field names used across entities."""
    return [
        "symbol",
        "date",
        "period",
        "currency",
        "exchange",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "vwap",
        "change_amount",
        "change_percent",
        "company_name",
        "sector",
        "industry",
        "country",
        "market_cap",
        "price",
        "beta",
        "revenue",
        "cost_of_revenue",
        "gross_profit",
        "operating_income",
        "net_income",
        "total_assets",
        "total_liabilities",
        "total_equity",
        "cash_and_cash_equivalents",
        "operating_cash_flow",
        "free_cash_flow",
        "pe_ratio",
        "pb_ratio",
        "debt_to_equity",
    ]
