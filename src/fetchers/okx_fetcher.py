"""
okx_fetcher.py — Récupération OHLCV au comptant via OKX et ccxt.

Les symboles restent au format compact utilisé dans settings.json
(BTCUSDC, ETHUSDC…).

Principe S : cette classe ne fait QUE fetcher, elle ne calcule rien.
Principe O : pour ajouter une autre source, créer un nouveau fetcher sans
             modifier celui-ci.
"""

import logging
import time
from datetime import datetime, timezone
from typing import Optional

import ccxt
import polars as pl

from src.interfaces import IDataFetcher, OHLCVData, Symbol, Timeframe

logger = logging.getLogger(__name__)

_INTERVAL_MAP: dict[str, str] = {
    "1h": "1h",
    "1d": "1d",
    "1w": "1w",
}

# OKX accepte au plus 300 bougies par appel candles.
_MAX_LIMIT = 300

_CANDLE_DURATION_MS: dict[str, int] = {
    "1h": 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
    "1w": 7 * 24 * 60 * 60 * 1000,
}

_QUOTE_CURRENCIES = ("USDC", "USDT", "USD", "BTC", "ETH", "EUR")


def _to_ccxt_symbol(symbol: str) -> str:
    if "/" in symbol:
        return symbol
    if "-" in symbol:
        base, quote = symbol.split("-", 1)
        if base and quote:
            return f"{base}/{quote}"
    for quote in _QUOTE_CURRENCIES:
        if symbol.endswith(quote) and len(symbol) > len(quote):
            return f"{symbol[:-len(quote)]}/{quote}"
    raise ValueError(f"Symbole '{symbol}' non reconnu au format base/quote")


class OKXFetcher(IDataFetcher):
    """
    Fetcher OHLCV utilisant le marché spot OKX via l'API ccxt.

    Les signatures des méthodes restent compatibles avec l'ancienne
    implémentation du fetcher.
    """

    def __init__(self, timeout: int = 15, retry: int = 3) -> None:
        self._timeout = timeout
        self._retry = retry
        self._exchange = ccxt.okx({
            "enableRateLimit": True,
            "timeout": timeout * 1000,
            "options": {"defaultType": "spot"},
        })

    # ------------------------------------------------------------------
    # Interface publique
    # ------------------------------------------------------------------

    def fetch(self, symbol: Symbol, timeframe: Timeframe, limit: int) -> OHLCVData:
        interval = self._resolve_interval(timeframe)
        logger.info("Fetch OKX %s [%s] limit=%d", symbol, interval, limit)

        df = self._fetch_paginated(symbol.value.upper(), interval, limit)

        # Exclure la bougie en cours (non clôturée)
        now_ms = int(time.time() * 1000)
        df = df.filter(pl.col("close_time") < now_ms).tail(limit).drop("close_time")

        return OHLCVData(symbol=symbol, timeframe=timeframe, df=df)

    # ------------------------------------------------------------------
    # Résolution de l'intervalle
    # ------------------------------------------------------------------

    def _resolve_interval(self, timeframe: Timeframe) -> str:
        interval = _INTERVAL_MAP.get(timeframe.value)
        if interval is None:
            raise ValueError(
                f"Timeframe '{timeframe.value}' non supportée. "
                f"Valeurs acceptées : {list(_INTERVAL_MAP.keys())}"
            )
        return interval

    # ------------------------------------------------------------------
    # Pagination (> 300 bougies)
    # ------------------------------------------------------------------

    def _fetch_paginated(self, symbol: str, interval: str, limit: int) -> pl.DataFrame:
        if limit <= _MAX_LIMIT:
            return self._fetch_single(symbol, interval, limit)

        frames: list[pl.DataFrame] = []
        remaining = limit
        end_time_ms: Optional[int] = None

        while remaining > 0:
            batch = min(remaining, _MAX_LIMIT)
            df_batch = self._fetch_single(symbol, interval, batch, end_time_ms)
            if df_batch.is_empty():
                break

            frames.append(df_batch)
            remaining -= len(df_batch)
            end_time_ms = int(df_batch["timestamp"][0].timestamp() * 1000) - 1

            if len(df_batch) < batch:
                break

        if not frames:
            raise RuntimeError(f"Aucune donnée reçue d'OKX pour {symbol} [{interval}]")

        return (
            pl.concat(list(reversed(frames)))
            .unique(subset=["timestamp"])
            .sort("timestamp")
        )

    # ------------------------------------------------------------------
    # Appel ccxt unique
    # ------------------------------------------------------------------

    def _fetch_single(
        self,
        symbol: str,
        interval: str,
        limit: int,
        end_time_ms: Optional[int] = None,
    ) -> pl.DataFrame:
        duration_ms = _CANDLE_DURATION_MS[interval]
        now_ms = int(time.time() * 1000)
        since = max(0, (end_time_ms if end_time_ms is not None else now_ms) - limit * duration_ms)
        raw = self._get_with_retry({
            "symbol": _to_ccxt_symbol(symbol),
            "timeframe": interval,
            "since": since,
            "limit": limit,
        })

        if end_time_ms is not None:
            raw = [candle for candle in raw if candle[0] <= end_time_ms]

        if not raw:
            return pl.DataFrame(schema={
                "timestamp": pl.Datetime("us", "UTC"),
                "open": pl.Float64,
                "high": pl.Float64,
                "low": pl.Float64,
                "close": pl.Float64,
                "volume": pl.Float64,
                "close_time": pl.Int64,
            })

        return pl.DataFrame({
            "timestamp": [
                datetime.fromtimestamp(candle[0] / 1000, tz=timezone.utc)
                for candle in raw
            ],
            "open": [float(candle[1]) for candle in raw],
            "high": [float(candle[2]) for candle in raw],
            "low": [float(candle[3]) for candle in raw],
            "close": [float(candle[4]) for candle in raw],
            "volume": [float(candle[5]) for candle in raw],
            "close_time": [int(candle[0] + duration_ms - 1) for candle in raw],
        })

    # ------------------------------------------------------------------
    # Appel ccxt avec retry + backoff exponentiel
    # ------------------------------------------------------------------

    def _get_with_retry(self, params: dict) -> list:
        last_exc: Optional[ccxt.NetworkError] = None

        for attempt in range(1, self._retry + 1):
            try:
                return self._exchange.fetch_ohlcv(
                    params["symbol"],
                    timeframe=params["timeframe"],
                    since=params["since"],
                    limit=params["limit"],
                )
            except ccxt.NetworkError as exc:
                last_exc = exc
                wait = 2 ** attempt
                logger.warning(
                    "[%s] Tentative %d/%d échouée (%s) — attente %ds",
                    params.get("symbol", "?"), attempt, self._retry, exc, wait,
                )
                time.sleep(wait)

        raise RuntimeError(
            f"Impossible de fetcher {params.get('symbol')} sur OKX "
            f"après {self._retry} tentatives"
        ) from last_exc
