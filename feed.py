"""Fetch hourly OHLCV candles from Coinbase for strategy signals.

Used purely for entry/exit SIGNAL calculation (EMA, RSI, trend health).
Actual trading happens on ANDX -- Coinbase is just a free, reliable source
of historical price data since ANDX's own historical candles aren't used
here.
"""

import time
from datetime import datetime, timezone

import pandas as pd
import requests

CANDLES_URL = "https://api.exchange.coinbase.com/products/{product}/candles"
GRANULARITY = 3600  # 1-hour candles
MAX_CANDLES = 300   # Coinbase's per-request limit for this endpoint


def _iso(unix_seconds):
    """Convert a Unix timestamp to the ISO-8601 UTC string Coinbase expects."""
    return datetime.fromtimestamp(
        unix_seconds,
        tz=timezone.utc,
    ).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fetch_page(product, start, end, retries=3):
    """Fetch one page (up to MAX_CANDLES) of Coinbase candles, with retry.

    Returns [] (not an exception) if all retries fail -- callers treat an
    empty page as "no data this window," which recent_bars() below handles
    gracefully rather than crashing.
    """
    params = {
        "granularity": GRANULARITY,
        "start": _iso(start),
        "end": _iso(end),
    }

    for attempt in range(1, retries + 1):
        try:
            response = requests.get(
                CANDLES_URL.format(product=product),
                params=params,
                timeout=20,
            )

            response.raise_for_status()
            return response.json()

        except requests.RequestException as error:
            print(f"Coinbase fetch error ({product}) attempt {attempt}/{retries}: {error}")
            time.sleep(1.5 * attempt)

    return []


def recent_bars(coin="BTC", days=10):
    """Return recent hourly OHLCV candles as a DataFrame.

    Returns an empty typed DataFrame (not an error) if the product
    doesn't exist on Coinbase (e.g. an unsupported symbol) or all fetch
    attempts fail. Callers should check len(df) against the strategy's
    warmup requirement rather than assuming a nonzero result -- this is
    what lets main.py skip a bad/delisted symbol for a cycle instead of
    crashing the whole bot.
    """
    product = f"{coin}-USD"

    now = int(time.time())
    oldest = now - days * 86400
    span = MAX_CANDLES * GRANULARITY  # how much time one page of candles covers

    end = now
    collected = {}  # keyed by timestamp to naturally de-duplicate overlapping pages

    while end > oldest:
        payload = _fetch_page(product, end - span, end)

        if not payload:
            # No data for this window (or the symbol doesn't exist) --
            # move the window back and keep trying earlier history rather
            # than giving up on the whole request.
            end -= span
            continue

        for candle in payload:
            # Coinbase candle format: [time, low, high, open, close, volume]
            row = {
                "timestamp": candle[0],
                "open": candle[3],
                "high": candle[2],
                "low": candle[1],
                "close": candle[4],
                "volume": candle[5],
            }

            collected[row["timestamp"]] = row

        end -= span
        time.sleep(0.4)  # stay comfortably under Coinbase's public rate limit

    ordered = sorted(collected.values(), key=lambda row: row["timestamp"])

    rows = [
        row for row in ordered
        if row["timestamp"] >= oldest  # trim any extra history from page overlap
    ]

    if not rows:
        # Return a properly-shaped empty DataFrame rather than None, so
        # downstream code (len(df), df["close"], etc.) doesn't need a
        # separate null-check path.
        return pd.DataFrame(
            columns=["timestamp", "open", "high", "low", "close", "volume"]
        )

    frame = pd.DataFrame(rows)

    frame[["open", "high", "low", "close", "volume"]] = frame[
        ["open", "high", "low", "close", "volume"]
    ].astype(float)

    return frame