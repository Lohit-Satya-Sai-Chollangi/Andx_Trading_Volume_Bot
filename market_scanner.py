"""Dynamic market scanner for ANDX bot.

This file decides WHICH symbols are worth trading.

main.py handles execution.
strategy.py handles exact buy/sell timing.
risk_manager.py handles account protection.

This scanner:
1. Reads recent Coinbase candles for every discovered ANDX symbol.
2. Scores each symbol using trend, momentum, volume, relative strength, volatility, ADX, and RSI.
3. Marks weak symbols as tradable=False.
4. Explains exactly why a symbol was rejected.
5. Tells main.py if an already-held symbol has become weak enough to exit.
"""

from dataclasses import dataclass

import ta

import feed


MIN_BUY_SCORE = 58.0
MAX_HOLD_WEAK_SCORE = 42.0
SCAN_DAYS = 7
MIN_BARS = 80


@dataclass
class MarketScanResult:
    symbol: str
    score: float
    tradable: bool
    exit_now: bool
    reason: str

    trend_score: float = 0.0
    momentum_score: float = 0.0
    volume_score: float = 0.0
    relative_strength_score: float = 0.0
    volatility_score: float = 0.0

    adx: float = 0.0
    rsi: float = 0.0
    ret_24h: float = 0.0
    ret_72h: float = 0.0


def clamp(value, low=0.0, high=100.0):
    """Keep a score between 0 and 100."""
    return max(low, min(high, float(value)))


def pct_change(current, previous):
    """Return percentage change safely."""
    if previous == 0:
        return 0.0

    return ((current - previous) / previous) * 100


def score_symbol(symbol, btc_ret_24h=0.0):
    """Score one symbol and return a MarketScanResult."""

    try:
        df = feed.recent_bars(symbol, days=SCAN_DAYS)
    except Exception as error:
        return MarketScanResult(
            symbol=symbol,
            score=0.0,
            tradable=False,
            exit_now=False,
            reason=f"scanner failed: could not fetch candles: {error}",
        )

    if len(df) < MIN_BARS:
        return MarketScanResult(
            symbol=symbol,
            score=0.0,
            tradable=False,
            exit_now=False,
            reason=f"not enough candle history ({len(df)} < {MIN_BARS})",
        )

    close = df["close"]
    high = df["high"]
    low = df["low"]
    volume = df["volume"]

    last_close = float(close.iloc[-1])

    ema_fast = ta.trend.ema_indicator(close, window=12)
    ema_slow = ta.trend.ema_indicator(close, window=26)
    rsi_series = ta.momentum.rsi(close, window=14)

    adx_series = ta.trend.ADXIndicator(
        high=high,
        low=low,
        close=close,
        window=14,
    ).adx()

    atr_series = ta.volatility.average_true_range(
        high=high,
        low=low,
        close=close,
        window=14,
    )

    ema_fast_last = float(ema_fast.iloc[-1])
    ema_slow_last = float(ema_slow.iloc[-1])
    rsi = float(rsi_series.iloc[-1])
    adx = float(adx_series.iloc[-1])
    atr = float(atr_series.iloc[-1])

    ret_24h = pct_change(float(close.iloc[-1]), float(close.iloc[-24]))
    ret_72h = pct_change(float(close.iloc[-1]), float(close.iloc[-72]))

    uptrend = ema_fast_last > ema_slow_last and last_close >= ema_slow_last

    ema_gap_pct = ((ema_fast_last - ema_slow_last) / ema_slow_last) * 100

    trend_score = clamp(
        50
        + ema_gap_pct * 8
        + (10 if uptrend else -15)
        + (adx - 18) * 1.5
    )

    momentum_score = clamp(
        50
        + (rsi - 50) * 2
        + ret_24h * 4
        + ret_72h * 1.5
    )

    recent_volume = float(volume.tail(12).mean())
    baseline_volume = float(volume.tail(72).mean())

    if baseline_volume > 0:
        volume_ratio = recent_volume / baseline_volume
    else:
        volume_ratio = 1.0

    volume_score = clamp(50 + (volume_ratio - 1.0) * 60)

    relative_strength_score = clamp(
        50 + (ret_24h - btc_ret_24h) * 8
    )

    atr_pct = (atr / last_close) * 100 if last_close > 0 else 0

    # We want enough volatility to make money, but not wild chaos.
    if atr_pct < 0.4:
        volatility_score = 40
    elif atr_pct <= 2.5:
        volatility_score = 80
    elif atr_pct <= 5:
        volatility_score = 60
    else:
        volatility_score = 35

    score = (
        trend_score * 0.30
        + momentum_score * 0.25
        + volume_score * 0.15
        + relative_strength_score * 0.15
        + volatility_score * 0.15
    )

    rejection_reasons = []

    if score < MIN_BUY_SCORE:
        rejection_reasons.append(f"score too low ({score:.1f} < {MIN_BUY_SCORE})")

    if not uptrend:
        rejection_reasons.append("not in uptrend")

    if adx < 18:
        rejection_reasons.append(f"ADX weak ({adx:.1f} < 18)")

    if rsi < 48:
        rejection_reasons.append(f"RSI too weak ({rsi:.1f} < 48)")

    if rsi > 76:
        rejection_reasons.append(f"RSI too high ({rsi:.1f} > 76)")

    if volume_score < 25:
        rejection_reasons.append(f"volume weak ({volume_score:.1f} < 35)")

    tradable = len(rejection_reasons) == 0

    exit_now = bool(
        score <= MAX_HOLD_WEAK_SCORE
        or (last_close < ema_slow_last and rsi < 48)
        or (adx < 14 and rsi < 50)
    )

    reason = (
        f"scanner score={score:.1f} | "
        f"trend={trend_score:.1f} | "
        f"momentum={momentum_score:.1f} | "
        f"volume={volume_score:.1f} | "
        f"rel_strength={relative_strength_score:.1f} | "
        f"volatility={volatility_score:.1f} | "
        f"ADX={adx:.1f} | "
        f"RSI={rsi:.1f} | "
        f"24h={ret_24h:+.2f}% | "
        f"72h={ret_72h:+.2f}% | "
        f"tradable={tradable} | "
        f"rejected_by={', '.join(rejection_reasons) if rejection_reasons else 'PASSED'}"
    )

    return MarketScanResult(
        symbol=symbol,
        score=score,
        tradable=tradable,
        exit_now=exit_now,
        reason=reason,
        trend_score=trend_score,
        momentum_score=momentum_score,
        volume_score=volume_score,
        relative_strength_score=relative_strength_score,
        volatility_score=volatility_score,
        adx=adx,
        rsi=rsi,
        ret_24h=ret_24h,
        ret_72h=ret_72h,
    )


def scan_market(symbols):
    """Scan and rank all symbols."""

    btc_ret_24h = 0.0

    if "BTC" in symbols:
        btc_result = score_symbol("BTC", btc_ret_24h=0.0)
        btc_ret_24h = btc_result.ret_24h

    results = []

    for symbol in symbols:
        result = score_symbol(symbol, btc_ret_24h=btc_ret_24h)
        results.append(result)

    results.sort(key=lambda item: item.score, reverse=True)

    return results


def tradable_symbols(results):
    """Return only scanner-approved symbols."""
    return [item.symbol for item in results if item.tradable]


def result_by_symbol(results):
    """Return scan results as a dictionary keyed by symbol."""
    return {item.symbol: item for item in results}