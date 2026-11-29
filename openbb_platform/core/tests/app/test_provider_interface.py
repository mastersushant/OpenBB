"""Test provider interface."""

# pylint: disable=redefined-outer-name

import importlib
from typing import Literal, Optional

import pytest
from openbb_core.app.provider_interface import (
    ProviderChoices,
    ProviderInterface,
)
from pydantic.fields import FieldInfo


@pytest.fixture(scope="module")
def provider_interface():
    """Set up provider_interface."""
    return ProviderInterface()


def test_init(provider_interface):
    """Test init."""
    assert provider_interface


def test_map(provider_interface):
    """Test map."""
    provider_interface_map = provider_interface.map
    assert isinstance(provider_interface_map, dict)
    assert len(provider_interface_map) > 0
    assert "EquityHistorical" in provider_interface_map


def test_credentials(provider_interface):
    """Test required credentials."""
    credentials = provider_interface.credentials
    assert isinstance(credentials, dict)
    assert len(credentials) > 0


def test_model_providers(provider_interface):
    """Test model providers."""
    model_providers = provider_interface.model_providers
    assert isinstance(model_providers, dict)
    assert len(model_providers) > 0


def test_params(provider_interface):
    """Test params."""
    params = provider_interface.params
    assert isinstance(params, dict)
    assert len(params) > 0
    assert "EquityHistorical" in params


def test_data(provider_interface):
    """Test data."""
    data = provider_interface.data
    assert isinstance(data, dict)
    assert len(data) > 0
    assert "EquityHistorical" in data


def test_available_providers(provider_interface):
    """Test providers literal."""
    available_providers = provider_interface.available_providers
    assert isinstance(available_providers, list)
    assert len(available_providers) > 0
    assert "openbb" not in available_providers


def test_provider_choices(provider_interface):
    """Test provider choices."""
    provider_choices = provider_interface.provider_choices
    assert isinstance(provider_choices, type(ProviderChoices))


def test_models(provider_interface):
    """Test models."""
    models = provider_interface.models
    assert isinstance(models, list)
    assert len(models) > 0
    assert "EquityHistorical" in models


def test_return_annotations_are_importable_from_their_declared_module(
    provider_interface,
):
    """Generated response models must honor their module/name import contract."""
    for model_name, annotation in provider_interface.return_annotations.items():
        module = importlib.import_module(annotation.__module__)
        assert getattr(module, annotation.__name__, None) is annotation, model_name

    etf_countries = provider_interface.return_annotations.get("EtfCountries")
    if etf_countries is not None:
        module = importlib.import_module("openbb_core.app.provider_interface")
        assert module.OBBject_EtfCountries is etf_countries


# --- _create_field: Literal → choices auto-derivation ---


def test_create_field_literal_annotation_produces_choices():
    """
    _create_field must auto-derive choices from a Literal annotation.

    This is the core of the fix: a provider field declared as
    `frequency: Literal["annual", "quarterly"]` must cause _create_field to emit
    {"multiple_items_allowed": False, "choices": ["annual", "quarterly"]} into the
    json_schema_extra under the provider's key, so that filter_inputs can validate
    user values before the merged ExtraParams dataclass is built.
    """
    field = FieldInfo(annotation=Literal["annual", "quarterly"], default="quarterly")
    result = ProviderInterface._create_field("frequency", field, provider_name="oecd")
    extra = result.default.json_schema_extra
    assert extra is not None
    assert "oecd" in extra
    assert extra["oecd"]["choices"] == ["annual", "quarterly"]


def test_create_field_optional_literal_annotation_produces_choices():
    """
    _create_field must unwrap Optional[Literal[...]] and still derive choices.
    force_optional=True wraps Literal annotations in Optional — choices must survive.
    """
    field = FieldInfo(annotation=Optional[Literal["annual", "quarterly"]], default=None)
    result = ProviderInterface._create_field(
        "frequency", field, provider_name="oecd", force_optional=True
    )
    extra = result.default.json_schema_extra
    assert extra is not None
    assert "oecd" in extra
    assert extra["oecd"]["choices"] == ["annual", "quarterly"]


def test_create_field_str_annotation_produces_no_choices():
    """
    _create_field must NOT produce choices for a plain str annotation.
    Only Literal annotations trigger auto-derivation.
    """
    field = FieldInfo(annotation=str, default="quarterly")
    result = ProviderInterface._create_field("frequency", field, provider_name="oecd")
    extra = result.default.json_schema_extra if result.default else None
    # Either no extra at all, or extra does not contain choices for this provider
    if extra and "oecd" in extra:
        assert "choices" not in extra["oecd"]


def test_create_field_explicit_choices_not_overwritten():
    """
    When json_schema_extra already declares explicit choices for a provider,
    _create_field must not overwrite them with auto-derived Literal choices.
    Explicit choices take precedence.
    """
    field = FieldInfo(
        annotation=Literal["annual", "quarterly"],
        default="quarterly",
        json_schema_extra={"oecd": {"choices": ["annual"]}},
    )
    result = ProviderInterface._create_field("frequency", field, provider_name="oecd")
    extra = result.default.json_schema_extra
    # The explicit single-item choices list must be preserved, not expanded to both values
    assert extra["oecd"]["choices"] == ["annual"]


def _window_field(provider: str, alias: str | None):
    from fastapi import Query
    from openbb_core.app.provider_interface import DataclassField

    return DataclassField(
        "from_date",
        Optional[str],
        Query(default=None, title=provider, description="Range start.", alias=alias),
    )


@pytest.mark.parametrize("alias", ["from", "to"])
def test_merge_fields_keeps_the_from_to_window_alias(alias):
    """A window declared by two providers keeps its wire name (#1306)."""
    from openbb_core.app.provider_interface import ProviderInterface

    merged = ProviderInterface._merge_fields(
        _window_field("fmp", alias), _window_field("fmp_cached", alias), query=True
    )
    assert merged.default.alias == alias
    assert merged.default.title == "fmp,fmp_cached"


def test_merge_fields_still_drops_other_aliases():
    """Other aliases keep the long-standing Python-name behaviour."""
    from openbb_core.app.provider_interface import ProviderInterface

    merged = ProviderInterface._merge_fields(
        _window_field("fmp", "senateID"),
        _window_field("fmp_cached", "senateID"),
        query=True,
    )
    assert merged.default.alias is None


def _limit_field(provider: str, default):
    from fastapi import Query
    from openbb_core.app.provider_interface import DataclassField

    return DataclassField(
        "limit",
        Optional[int],
        Query(default=default, title=provider, description="Rows."),
    )


def test_merge_fields_extra_params_with_different_defaults_merge_to_none():
    """An explicit value equal to one provider's default must not be swallowed."""
    from openbb_core.app.provider_interface import ProviderInterface

    merged = ProviderInterface._merge_fields(
        _limit_field("fmp", 10),
        _limit_field("fmp_cached", None),
        query=True,
        provider_defaults=True,
    )
    assert merged.default.default is None


def test_merge_fields_keeps_a_shared_default_and_the_standard_behaviour():
    from openbb_core.app.provider_interface import ProviderInterface

    same = ProviderInterface._merge_fields(
        _limit_field("a", 10), _limit_field("b", 10), query=True, provider_defaults=True
    )
    assert same.default.default == 10
    # standard parameters (no provider_defaults) keep the first provider's default
    standard = ProviderInterface._merge_fields(
        _limit_field("a", 10), _limit_field("b", None), query=True
    )
    assert standard.default.default == 10


def test_merge_fields_keeps_the_window_alias_only_when_both_declare_it():
    """One aliased, one not: the old behaviour (no alias) stays."""
    from openbb_core.app.provider_interface import ProviderInterface

    for first, second in (("from", None), (None, "from"), ("from", "to")):
        merged = ProviderInterface._merge_fields(
            _window_field("fmp", first), _window_field("fmp_cached", second), query=True
        )
        assert merged.default.alias is None, (first, second)


@pytest.mark.parametrize(
    "annotation",
    [Literal["a", "b"], Optional[Literal["a", "b"]], Literal["a", "b"] | None],
)
def test_create_field_unwraps_optional_literal_choices(annotation):
    """``Optional[Literal[...]]`` still yields the provider's choices."""
    from openbb_core.app.provider_interface import ProviderInterface

    field = FieldInfo(annotation=annotation, default=None, description="x")
    created = ProviderInterface._create_field("x", field, "prov", query=True)
    assert created.default.json_schema_extra == {"prov": {"choices": ["a", "b"]}}


def test_create_field_ignores_optional_non_literals():
    from openbb_core.app.provider_interface import ProviderInterface

    field = FieldInfo(annotation=Optional[int], default=None, description="x")
    created = ProviderInterface._create_field("x", field, "prov", query=True)
    assert not created.default.json_schema_extra


def test_merge_fields_differing_defaults_reset_only_for_the_fmp_pair():
    """Every other provider combination keeps the first provider's default."""
    from openbb_core.app.provider_interface import ProviderInterface

    reversed_pair = ProviderInterface._merge_fields(
        _limit_field("fmp_cached", None),
        _limit_field("fmp", 10),
        query=True,
        provider_defaults=True,
    )
    assert reversed_pair.default.default is None
    for first, second in (
        ("fmp", "yfinance"),
        ("alpha_vantage", "fmp"),
        ("fmp,sec", "fmp_cached"),
    ):
        merged = ProviderInterface._merge_fields(
            _limit_field(first, 10),
            _limit_field(second, None),
            query=True,
            provider_defaults=True,
        )
        assert merged.default.default == 10, (first, second)
