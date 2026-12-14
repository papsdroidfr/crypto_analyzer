import inspect
import time
from datetime import datetime, timezone

import ccxt
import pytest

from src.fetchers.okx_fetcher import OKXFetcher, _to_ccxt_symbol
from src.interfaces import Symbol, Timeframe


def _make_fetcher(monkeypatch, response):
    class FakeExchange:
        def __init__(self):
            self.responses = iter(response) if isinstance(response, tuple) else None
            self.response = response
            self.calls = []
            self.config = {}

        def fetch_ohlcv(self, symbol, *, timeframe, since, limit):
            self.calls.append((symbol, timeframe, since, limit))
            if self.responses is not None:
                return next(self.responses)
            return self.response

    exchange = FakeExchange()

    def create_exchange(config):
        exchange.config = config
        return exchange

    monkeypatch.setattr(
        "src.fetchers.okx_fetcher.ccxt.okx",
        create_exchange,
    )
    return OKXFetcher(), exchange


def test_method_signatures_are_unchanged():
    expected = {
        "__init__": "(self, timeout: int = 15, retry: int = 3) -> None",
        "fetch": (
            "(self, symbol: src.interfaces.Symbol, "
            "timeframe: src.interfaces.Timeframe, limit: int) "
            "-> src.interfaces.OHLCVData"
        ),
        "_resolve_interval": (
            "(self, timeframe: src.interfaces.Timeframe) -> str"
        ),
        "_fetch_paginated": (
            "(self, symbol: str, interval: str, limit: int) "
            "-> polars.dataframe.frame.DataFrame"
        ),
        "_fetch_single": (
            "(self, symbol: str, interval: str, limit: int, "
            "end_time_ms: Optional[int] = None) "
            "-> polars.dataframe.frame.DataFrame"
        ),
        "_get_with_retry": "(self, params: dict) -> list",
    }

    assert {
        name: str(inspect.signature(getattr(OKXFetcher, name)))
        for name in expected
    } == expected


@pytest.mark.parametrize(
    ("symbol", "expected"),
    [
        ("BTCUSDC", "BTC/USDC"),
        ("ETH-USDT", "ETH/USDT"),
        ("BTC/USDC", "BTC/USDC"),
    ],
)
def test_to_ccxt_symbol(symbol, expected):
    assert _to_ccxt_symbol(symbol) == expected


def test_to_ccxt_symbol_rejects_unrecognized_compact_pair():
    with pytest.raises(ValueError, match="non reconnu"):
        _to_ccxt_symbol("BTCXYZ")


def test_fetch_maps_okx_ohlcv_and_excludes_unclosed_candle(monkeypatch):
    hour_ms = 60 * 60 * 1000
    current_open_ms = int(time.time() * 1000) // hour_ms * hour_ms
    fetcher, exchange = _make_fetcher(monkeypatch, [
        [current_open_ms - hour_ms, 10, 12, 9, 11, 100],
        [current_open_ms, 11, 13, 10, 12, 120],
    ])

    result = fetcher.fetch(
        Symbol("BTCUSDC"),
        Timeframe("1h", "1 heure", 24),
        limit=2,
    )

    assert exchange.config == {
        "enableRateLimit": True,
        "timeout": 15_000,
        "options": {"defaultType": "spot"},
    }
    assert exchange.calls[0][0] == "BTC/USDC"
    assert exchange.calls[0][1] == "1h"
    assert exchange.calls[0][3] == 2
    assert result.df.columns == ["timestamp", "open", "high", "low", "close", "volume"]
    assert result.df.height == 1
    assert result.df["open"].to_list() == [10.0]
    assert result.df["timestamp"][0] == datetime.fromtimestamp(
        (current_open_ms - hour_ms) / 1000, tz=timezone.utc
    )


def test_fetch_paginated_retrieves_more_than_okx_page_limit(monkeypatch):
    hour_ms = 60 * 60 * 1000
    oldest_ms = int(time.time() * 1000) // hour_ms * hour_ms - 301 * hour_ms
    first_page = [
        [oldest_ms + index * hour_ms, 1, 2, 0, 1, 10]
        for index in range(300)
    ]
    second_page = [[oldest_ms - hour_ms, 1, 2, 0, 1, 10]]
    fetcher, exchange = _make_fetcher(monkeypatch, (first_page, second_page))

    result = fetcher._fetch_paginated("BTCUSDC", "1h", 301)

    assert result.height == 301
    assert len(exchange.calls) == 2
    assert all(call[0] == "BTC/USDC" for call in exchange.calls)
    assert exchange.calls[0][3] == 300
    assert exchange.calls[1][3] == 1


def test_get_with_retry_retries_network_error(monkeypatch):
    fetcher, exchange = _make_fetcher(monkeypatch, [])
    attempts = 0

    def fetch_ohlcv(symbol, *, timeframe, since, limit):
        nonlocal attempts
        attempts += 1
        exchange.calls.append((symbol, timeframe, since, limit))
        if attempts == 1:
            raise ccxt.NetworkError("temporary network error")
        return []

    exchange.fetch_ohlcv = fetch_ohlcv
    monkeypatch.setattr("src.fetchers.okx_fetcher.time.sleep", lambda _: None)

    result = fetcher._get_with_retry({
        "symbol": "BTC/USDC",
        "timeframe": "1h",
        "since": 0,
        "limit": 1,
    })

    assert result == []
    assert attempts == 2
    assert len(exchange.calls) == 2
