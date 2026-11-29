"""stock-app's cache-aside behaviour: what reaches the provider, what is cached, and the metrics.

They hold for any provider: Yahoo Finance by default, generated prices in CI (STOCK_PROVIDER=synthetic).
"""

from dataclasses import dataclass
from datetime import date, timedelta

import pytest
import requests

from cluster import REQUEST_TIMEOUT_SECONDS, STOCK_APP_URL, JsonObject, read_counter, utc_today

SYMBOL = "AAPL"
PERIOD_DAYS = 30
PROVIDER_TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class Period:
    """An inclusive session-date window."""

    start: date
    end: date

    @property
    def params(self) -> dict[str, str]:
        """Return the window as start/end query parameters."""
        return {"start": self.start.isoformat(), "end": self.end.isoformat()}


def bars_url(symbol: str) -> str:
    """Return the bars URL for symbol."""
    return f"{STOCK_APP_URL}/api/v1/instruments/{symbol}/bars"


def summary_url(symbol: str) -> str:
    """Return the summary URL for symbol."""
    return f"{STOCK_APP_URL}/api/v1/instruments/{symbol}/summary"


def fetch_metrics() -> str:
    """Return stock-app's /metrics text."""
    response = requests.get(f"{STOCK_APP_URL}/metrics", timeout=REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.text


def fetch_ledger(symbol: str) -> JsonObject | None:
    """Return the /api/v1/instruments entry for symbol, or None."""
    response = requests.get(f"{STOCK_APP_URL}/api/v1/instruments", timeout=REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()
    return next((instrument for instrument in response.json() if instrument["symbol"] == symbol), None)


@pytest.fixture(scope="module")
def unsynced_period() -> Period:
    """Return a window starting before anything synced, so the provider must be called even on a warm cluster."""
    ledger = fetch_ledger(SYMBOL)
    end = utc_today() - timedelta(days=7)
    if ledger and ledger["firstSyncedDate"]:
        end = date.fromisoformat(ledger["firstSyncedDate"]) - timedelta(days=1)
    return Period(start=end - timedelta(days=PERIOD_DAYS), end=end)


@pytest.fixture(scope="module")
def cold_then_cached(unsynced_period: Period) -> tuple[JsonObject, JsonObject]:
    """Request an unsynced window twice (once per module); return both response bodies."""
    first = requests.get(bars_url(SYMBOL), params=unsynced_period.params, timeout=PROVIDER_TIMEOUT_SECONDS)
    first.raise_for_status()
    second = requests.get(bars_url(SYMBOL), params=unsynced_period.params, timeout=PROVIDER_TIMEOUT_SECONDS)
    second.raise_for_status()
    return first.json(), second.json()


def test_metrics_expose_the_cache_aside_pipeline() -> None:
    """GET /metrics serves every stock-specific metric, even before any traffic."""
    metrics = fetch_metrics()
    for metric in (
        "stock_provider_requests_total",
        "stock_provider_request_duration_seconds",
        "stock_cache_lookups_total",
        "stock_bars_upserted_total",
        "stock_provider_rows_rejected_total",
    ):
        assert metric in metrics


def test_no_metric_is_labeled_by_symbol() -> None:
    """Symbols come from request paths, so they must never become label values."""
    assert "symbol=" not in fetch_metrics()


def test_cold_request_comes_from_the_provider(cold_then_cached: tuple[JsonObject, JsonObject]) -> None:
    """The first request for a symbol fills the store from the provider."""
    cold, _ = cold_then_cached
    assert cold["source"] == "provider"
    assert cold["symbol"] == SYMBOL
    assert cold["interval"] == "1d"
    assert cold["count"] > 0


def test_repeat_request_is_served_from_cache(cold_then_cached: tuple[JsonObject, JsonObject]) -> None:
    """An immediate repeat is served from the store with identical bars."""
    cold, cached = cold_then_cached
    assert cached["source"] == "cache"
    assert cached["bars"] == cold["bars"]


@pytest.mark.usefixtures("cold_then_cached")
def test_cached_request_makes_no_provider_call(unsynced_period: Period) -> None:
    """The cached path must not increment the provider call counter."""
    labels = {"outcome": "success"}
    before = read_counter(fetch_metrics(), "stock_provider_requests_total", labels)

    response = requests.get(bars_url(SYMBOL), params=unsynced_period.params, timeout=PROVIDER_TIMEOUT_SECONDS)

    assert response.json()["source"] == "cache"
    assert read_counter(fetch_metrics(), "stock_provider_requests_total", labels) == before


@pytest.mark.usefixtures("cold_then_cached")
def test_cache_hits_are_counted(unsynced_period: Period) -> None:
    """A cached request increments the cache hit counter."""
    labels = {"outcome": "hit"}
    before = read_counter(fetch_metrics(), "stock_cache_lookups_total", labels)

    requests.get(bars_url(SYMBOL), params=unsynced_period.params, timeout=PROVIDER_TIMEOUT_SECONDS)

    assert read_counter(fetch_metrics(), "stock_cache_lookups_total", labels) > before


def test_bars_are_ordered_and_internally_consistent(cold_then_cached: tuple[JsonObject, JsonObject]) -> None:
    """Every returned bar satisfies the OHLC invariants and dates ascend."""
    cold, _ = cold_then_cached
    bars = cold["bars"]

    assert [bar["date"] for bar in bars] == sorted(bar["date"] for bar in bars)
    for bar in bars:
        assert bar["low"] <= bar["open"] <= bar["high"]
        assert bar["low"] <= bar["close"] <= bar["high"]
        assert bar["volume"] >= 0
        assert bar["adjClose"] is not None


def test_calendar_window_holds_fewer_bars_than_days(cold_then_cached: tuple[JsonObject, JsonObject]) -> None:
    """Markets close on weekends, so a 30 day window cannot hold 30 sessions."""
    cold, _ = cold_then_cached
    assert cold["count"] < PERIOD_DAYS


def test_summary_agrees_with_the_bars_it_summarizes(
    cold_then_cached: tuple[JsonObject, JsonObject], unsynced_period: Period
) -> None:
    """The Timescale aggregates match the bars returned for the same period."""
    cold, _ = cold_then_cached
    bars = cold["bars"]

    response = requests.get(summary_url(SYMBOL), params=unsynced_period.params, timeout=PROVIDER_TIMEOUT_SECONDS)

    assert response.status_code == 200
    summary = response.json()
    assert summary["barCount"] == len(bars)
    assert summary["firstClose"] == pytest.approx(bars[0]["close"])
    assert summary["lastClose"] == pytest.approx(bars[-1]["close"])
    assert summary["periodHigh"] == pytest.approx(max(bar["high"] for bar in bars))
    assert summary["periodLow"] == pytest.approx(min(bar["low"] for bar in bars))


@pytest.mark.usefixtures("cold_then_cached")
def test_fetched_symbol_appears_in_the_instrument_list(unsynced_period: Period) -> None:
    """The fetched symbol is listed with a synced window covering at least the request."""
    ledger = fetch_ledger(SYMBOL)

    assert ledger is not None
    assert date.fromisoformat(ledger["firstSyncedDate"]) <= unsynced_period.start
    assert date.fromisoformat(ledger["lastSyncedDate"]) >= unsynced_period.end
