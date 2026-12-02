"""EOD ``light`` variant for the crypto, currency and index historical routes (#1305).

The upstream FMP fetchers for these routes are wrapped unchanged for every
non-light request. When ``adjustment="light"`` is requested the call is
delegated to the equity fetcher's light path
(``/stable/historical-price-eod/light``, ``price`` -> ``close``, persisted in
``equity_historical`` under ``adjustment_type='light'``), so there is a
single implementation. The endpoint serves crypto, forex and index symbols
alike; commodity symbols (e.g. ``GCUSD``) have no dedicated route in
fmp_cached and go through the equity route with ``adjustment="light"``.
"""

# pylint: disable=import-outside-toplevel,cyclic-import

import logging
from typing import Any, Literal

from openbb_core.provider.abstract.fetcher import Fetcher
from pydantic import Field, model_validator

logger = logging.getLogger(__name__)

LIGHT_CONTEXT_KEY = "eod_light"
_OHLC = ("open", "high", "low")


def require_ohlc_unless_light(model: Any, info: Any) -> Any:
    """Raise when open/high/low are missing and the row is not from a light request."""
    context = getattr(info, "context", None) or {}
    if context.get(LIGHT_CONTEXT_KEY):
        return model
    missing = [f for f in _OHLC if getattr(model, f, None) is None]
    if missing:
        raise ValueError(
            f"{', '.join(missing)} required unless adjustment='light' was requested."
        )
    return model


def _field_dump(query: Any, exclude: tuple[str, ...] = ()) -> dict[str, Any]:
    """Dump a query by field name.

    ``QueryParams.model_dump`` renames fields through ``__alias_dict__``
    (``start_date`` -> ``from``); feeding that back into a query class leaves
    the dates unset (#1461), so rebuild the dict from the field names.
    """
    return {
        name: getattr(query, name)
        for name in type(query).model_fields
        if name not in exclude
    }


def create_light_capable_fetcher(  # noqa: C901
    upstream_fetcher: type[Fetcher],
    upstream_query: type,
    upstream_data: type,
    name: str,
) -> type[Fetcher]:
    """Wrap an upstream FMP historical fetcher, adding ``adjustment="light"``."""

    class LightQueryParams(upstream_query):  # type: ignore[valid-type,misc]
        """Upstream query plus the ``adjustment`` option."""

        adjustment: Literal["none", "light"] = Field(
            default="none",
            description="'none' returns the standard OHLC data. 'light' returns the "
            "daily-only EOD light variant (close and volume only; "
            "open/high/low are null).",
        )

        @model_validator(mode="before")
        @classmethod
        def _light_is_daily(cls, values):
            if (
                isinstance(values, dict)
                and values.get("adjustment") == "light"
                and values.get("interval", "1d") != "1d"
            ):
                raise ValueError(
                    "adjustment='light' is only available for the daily ('1d') interval."
                )
            return values

    class LightData(upstream_data):  # type: ignore[valid-type,misc]
        """Upstream data with open/high/low optional only for light requests."""

        open: float | None = Field(default=None, description="The open price.")
        high: float | None = Field(default=None, description="The high price.")
        low: float | None = Field(default=None, description="The low price.")

        @model_validator(mode="after")
        def _ohlc_unless_light(self, info):
            return require_ohlc_unless_light(self, info)

    LightQueryParams.__name__ = LightQueryParams.__qualname__ = (
        f"FMPCached{name}QueryParams"
    )
    LightData.__name__ = LightData.__qualname__ = f"FMPCached{name}Data"

    class LightFetcher(Fetcher[LightQueryParams, list[LightData]]):  # type: ignore[valid-type]
        """Upstream behaviour, plus the equity light path for ``adjustment='light'``."""

        require_credentials = getattr(upstream_fetcher, "require_credentials", True)

        @staticmethod
        def transform_query(params: dict[str, Any]) -> LightQueryParams:
            """Upstream defaults for dates, then build the light-capable query."""
            upstream = upstream_fetcher.transform_query(
                {k: v for k, v in params.items() if k != "adjustment"}
            )
            return LightQueryParams(
                **_field_dump(upstream),
                **(
                    {"adjustment": params["adjustment"]}
                    if "adjustment" in params
                    else {}
                ),
            )

        @staticmethod
        async def aextract_data(
            query: LightQueryParams, credentials: dict[str, str] | None, **kwargs: Any
        ) -> list[dict]:
            """Delegate to the equity light path, or to the unchanged upstream fetcher."""
            if credentials and "fmp_cached_api_key" in credentials:
                credentials = {"fmp_api_key": credentials["fmp_cached_api_key"]}
            if query.adjustment == "light":
                from openbb_fmp_cached.models.equity_historical import (
                    FMPCachedEquityHistoricalFetcher as Equity,
                )

                equity_query = Equity.transform_query(
                    {
                        "symbol": query.symbol,
                        "start_date": query.start_date,
                        "end_date": query.end_date,
                        "interval": "1d",
                        "adjustment": "light",
                        "include_dividends": False,
                    }
                )
                return await Equity.aextract_data(equity_query, credentials, **kwargs)
            plain = upstream_query(**_field_dump(query, ("adjustment",)))
            return await upstream_fetcher.aextract_data(plain, credentials, **kwargs)

        @staticmethod
        def transform_data(
            query: LightQueryParams, data: list[dict], **kwargs: Any
        ) -> list[LightData]:
            """Validate rows; light rows may omit open/high/low."""
            if query.adjustment == "light":
                from openbb_core.provider.utils.errors import EmptyDataError

                if not data:
                    raise EmptyDataError(
                        "No data returned from FMP for the given query."
                    )
                ctx = {LIGHT_CONTEXT_KEY: True}
                rows = sorted(
                    data,
                    key=lambda x: (
                        (x["date"], x["symbol"])
                        if len(query.symbol.split(",")) > 1
                        else x["date"]
                    ),
                )
                return [LightData.model_validate(d, context=ctx) for d in rows]
            plain = upstream_query(**_field_dump(query, ("adjustment",)))
            result = upstream_fetcher.transform_data(plain, data, **kwargs)
            return [LightData.model_validate(r.model_dump()) for r in result]  # type: ignore[union-attr]

    LightFetcher.__name__ = LightFetcher.__qualname__ = f"FMPCached{name}Fetcher"
    return LightFetcher
