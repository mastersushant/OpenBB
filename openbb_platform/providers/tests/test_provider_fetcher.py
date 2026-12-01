"""Test if providers and fetchers are covered by tests."""

import os
import unittest
from importlib import import_module

from openbb_core.provider.abstract.provider import Provider
from openbb_core.provider.registry import RegistryLoader

from providers.tests.utils.unit_tests_generator import (
    check_pattern_in_file,
    get_provider_fetchers,
)


def get_provider_test_files(provider: Provider):
    """Given a provider, return the path to the test file."""
    fetchers_dict = provider.fetcher_dict
    fetcher_module_name = fetchers_dict[list(fetchers_dict.keys())[0]].__module__
    parent_module = import_module(fetcher_module_name.split(".")[0])
    parent_module_path = os.path.dirname(parent_module.__file__)  # type: ignore
    root_provider_path = os.path.dirname(parent_module_path)
    provider_name = provider.name.lower()

    return os.path.join(
        root_provider_path, "tests", f"test_{provider_name}_fetchers.py"
    )


class ProviderFetcherTest(unittest.TestCase):
    """Tests for providers and fetchers."""

    providers: dict[str, Provider] = RegistryLoader.from_extensions().providers

    def test_provider_w_tests(self):
        """Test the provider fetchers and ensure all providers have tests."""

        for provider_name, provider_cls in self.providers.items():
            with self.subTest(i=provider_name):
                path = get_provider_test_files(provider_cls)

                self.assertTrue(os.path.exists(path))

    # Coverage gap: fetchers registered but not yet exercised in their
    # provider's test file. Each entry here is technical debt tracked as
    # a follow-up to #754. When a fetcher is added with matching VCR
    # cassette + assertion in test_<provider>_fetchers.py, remove it
    # from this set.
    #
    # Anti-growth guard: `test_coverage_gap_size_matches_baseline` fails
    # if this set grows without a matching baseline bump. Adding a new
    # exempt fetcher must be an explicit, reviewer-visible decision.
    _COVERAGE_GAP_FETCHERS: set[str] = {
        # Dynamic TTL wrapper built by base_cached; the class name never
        # appears literally. Exercised via fetcher_dict["ExchangeMarketHours"]
        # in test_fmp_cached_exchange_market_hours_fetcher.
        "ExchangeMarketHoursTTLCached",
        # needs recorded cassette; live FMP call required
        "FMPCachedIndexConstituentsFetcher",
        # needs recorded cassette; live FMP call required
        "FMPCachedInstitutionalOwnershipFetcher",
    }

    #: Baseline size for `_COVERAGE_GAP_FETCHERS`. If this set grows, the
    #: baseline must be bumped in the same PR — forces reviewer to see and
    #: sign off on the new exemption instead of silently hiding it.
    _COVERAGE_GAP_BASELINE: int = 3

    def test_coverage_gap_size_matches_baseline(self):
        """Prevent silent growth of the fetcher-coverage skiplist.

        The `_COVERAGE_GAP_FETCHERS` set is technical debt (see #756).
        Adding a new entry must be an explicit act: bump
        `_COVERAGE_GAP_BASELINE` in the same PR and justify in the commit
        message. Removing entries (as coverage is added) is fine —
        `assertLessEqual` catches only growth beyond baseline.
        """
        actual = len(self._COVERAGE_GAP_FETCHERS)
        self.assertLessEqual(
            actual,
            self._COVERAGE_GAP_BASELINE,
            msg=(
                f"_COVERAGE_GAP_FETCHERS has grown to {actual} entries "
                f"(baseline: {self._COVERAGE_GAP_BASELINE}). Do not silently "
                f"add fetchers here. Either write test coverage for the new "
                f"fetcher (preferred) OR explicitly bump _COVERAGE_GAP_BASELINE "
                f"in this file with a justification in the commit message."
            ),
        )
        # Also emit the size to test output so it's visible in CI even
        # when green — makes technical-debt trend legible run-over-run.
        print(f"\n[coverage-gap] {actual}/{self._COVERAGE_GAP_BASELINE} fetchers exempted (see #756)")

    def test_provider_fetchers_w_tests(self):
        """Ensure all the fetchers in each provider have tests.

        Exemptions:
        - Fetcher classes whose name starts with `Fallback`: dynamically
          generated cache-wrapper classes created at runtime by
          `openbb_fmp_cached`. Will never appear literally in test files
          by design.
        - Classes in `_COVERAGE_GAP_FETCHERS`: known technical debt from
          fetchers added on develop without corresponding test coverage.
          Tracked as follow-ups to #754. Remove from the set when the
          fetcher's `test_<provider>_fetchers.py` gets a matching
          `FetcherClass()` instantiation.
        """

        provider_fetchers = get_provider_fetchers()

        for provider_name, fetcher_dict in provider_fetchers.items():
            for _, fetcher_cls in fetcher_dict.items():
                name = fetcher_cls.__name__

                # Skip dynamically-generated fallback wrapper classes
                if name.startswith("Fallback"):
                    continue

                # Skip known coverage-gap fetchers (see #754)
                if name in self._COVERAGE_GAP_FETCHERS:
                    continue

                path = get_provider_test_files(self.providers[provider_name])

                # check that fetcher_cls is being instantiated in path
                with self.subTest(i=fetcher_cls):
                    self.assertTrue(check_pattern_in_file(path, f"{name}()"))  # type: ignore
