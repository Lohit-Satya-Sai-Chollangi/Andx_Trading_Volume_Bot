"""Sample-6 strategy.

Same entry/exit logic as Sample-5 (pullback entry, breakout entry, live-price
exits, breakeven + trailing stop, soft/hard max hold, cooldown after losses).

What's new for Sample-6:
- decide() is called once per symbol per cycle, so it's already
  symbol-agnostic (nothing here references "BTC" directly).
- BUY decisions now include a `score` so main.py can rank multiple
  simultaneous entry signals across different symbols and pick the best
  ones when there are more candidates than open position slots.

VOLUME MODE (added for the ANDX volume competition):
- A third entry path, `trend_entry`, fires on scanner-approved trend
  participation alone -- no pullback or breakout geometry required. This
  exists because a steadily-grinding uptrend satisfies NEITHER classic
  path (price sits above its EMA so there's no pullback, and it doesn't
  print fresh 12-bar highs so there's no breakout), leaving the bot idle
  for hours in exactly the markets it most wants to trade.
- This deliberately trades QUALITY for COUNT. Set PARAMS["use_trend_entry"]
  to False to restore normal selective behavior in one line.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone

import ta

WARMUP = 150

PARAMS = {
    # -----------------------------
    # Indicators
    # -----------------------------
    "ema_fast": 12,
    "ema_slow": 26,
    "rsi_period": 14,

    # Scanner already filters market quality.
    # Keep this on too for double protection against weak/choppy markets.
    "use_adx_filter": True,
    "adx_period": 14,
    "adx_min": 15,

    # -----------------------------
    # Pullback entry
    # -----------------------------
    "pullback_rsi_min": 45,
    "pullback_rsi_max": 72,
    "max_distance_from_ema_pct": 0.02,

    # -----------------------------
    # Breakout entry
    # -----------------------------
    "breakout_rsi_min": 58,
    "breakout_rsi_max": 76,
    "breakout_lookback": 12,
    "breakout_buffer_pct": 0.0,

    # -----------------------------
    # Trend-participation entry (VOLUME MODE)
    # -----------------------------
    # Buys scanner-approved uptrends without requiring pullback/breakout
    # geometry. Trades far more often; trade quality is intentionally lower.
    # Set use_trend_entry to False to restore normal selective behavior.
    "use_trend_entry": True,
    "trend_entry_rsi_min": 50,
    "trend_entry_rsi_max": 76,

    # -----------------------------
    # Risk / exits -- SWING SCALE
    # -----------------------------
    # Measured ANDX instant-order cost is a near-fixed ~$0.55-0.60 per
    # round trip (~0.7% at $80). Scalp-sized targets hand most of the
    # edge to that toll; these targets make it ~16% of a win instead
    # of ~75%.
    "initial_stop_loss_pct": 0.02,      # was 0.008
    "take_profit_pct": 0.035,           # was 0.015
    "breakeven_trigger_pct": 0.015,     # was 0.006
    "trail_start_pct": 0.02,            # was 0.008
    "trail_distance_pct": 0.012,        # was 0.005

    # -----------------------------
    # Time management
    # -----------------------------
    "soft_max_hold_minutes": 60,        # 1h: exit if position has stalled/weakened
    "hard_max_hold_minutes": 120,       # 2h: hard ceiling -- nothing held longer

    # -----------------------------
    # Cooldown
    # -----------------------------
    "stop_loss_cooldown_minutes": 15,
}


@dataclass
class Decision:
    """Decision returned to main.py for a single symbol."""

    action: str
    price: float
    tp_price: float = 0.0
    sl_price: float = 0.0
    note: str = ""
    state_updates: dict = field(default_factory=dict)
    score: float = 0.0


def now_utc():
    """Return current UTC time."""
    return datetime.now(timezone.utc)


def format_price(price):
    """Format a price with precision that scales to its magnitude.

    A fixed .2f works fine for BTC (~$63,000) but is useless for DOGE
    (~$0.08) or even XRP (~$1.15) -- at 2 decimals, small but real moves
    (the ones this strategy's 0.3-1.2% thresholds actually care about)
    round away to nothing in the logs, making it look like nothing is
    happening when it is. This scales decimal places to the asset's price
    so the journal stays informative across very different unit prices.
    """
    price = float(price)

    if price >= 100:
        return f"{price:.2f}"
    if price >= 1:
        return f"{price:.4f}"
    return f"{price:.6f}"


def minutes_since(entry_time):
    """Return minutes since entry."""
    if not entry_time:
        return 0.0

    entry = datetime.fromisoformat(entry_time)
    return (now_utc() - entry).total_seconds() / 60


def in_cooldown(strategy_state):
    """Check stop-loss cooldown."""
    cooldown_until = strategy_state.get("cooldown_until", "")

    if not cooldown_until:
        return False

    return now_utc() < datetime.fromisoformat(cooldown_until)


def last_n_green(df, n):
    """Return True if the last n candles are green."""
    if len(df) < n:
        return False

    recent = df.tail(n)
    return all(recent["close"] > recent["open"])


def decide(df, state, live_price=None, strategy_state=None):
    """Return a Decision (BUY, SELL, or HOLD) for one symbol.

    Entry signals use Coinbase hourly candles (df).
    Exit signals use live ANDX price (live_price).
    """

    if strategy_state is None:
        strategy_state = {}

    close = df["close"]
    high = df["high"]
    low = df["low"]

    signal_price = float(close.iloc[-1])

    ema_fast_series = ta.trend.ema_indicator(close, window=PARAMS["ema_fast"])
    ema_slow_series = ta.trend.ema_indicator(close, window=PARAMS["ema_slow"])
    rsi_series = ta.momentum.rsi(close, window=PARAMS["rsi_period"])

    ema_fast = float(ema_fast_series.iloc[-1])
    ema_slow = float(ema_slow_series.iloc[-1])
    rsi = float(rsi_series.iloc[-1])

    uptrend = ema_fast > ema_slow
    trend_healthy = uptrend and rsi > 50 and signal_price >= ema_fast

    # ADX measures trend STRENGTH, independent of direction -- a market
    # can technically satisfy "uptrend" (fast EMA > slow EMA) while still
    # being weak, choppy chop that just happens to drift slightly upward.
    # Only computed/used when use_adx_filter is on, so it costs nothing
    # when disabled and doesn't change behavior unless explicitly enabled.
    adx_value = None
    regime_ok = True

    if PARAMS["use_adx_filter"]:
        adx_series = ta.trend.ADXIndicator(
            high=high, low=low, close=close, window=PARAMS["adx_period"]
        ).adx()
        adx_value = float(adx_series.iloc[-1])
        regime_ok = adx_value >= PARAMS["adx_min"]

    # ---------------------------------------------------------
    # EXIT LOGIC
    # ---------------------------------------------------------
    if state.get("position") == "LONG":
        if live_price is None:
            return Decision(
                "HOLD",
                signal_price,
                note="missing live_price for exit check",
            )

        exit_price = float(live_price)

        entry_price = float(state.get("entry_price") or 0)
        old_sl_price = float(state.get("sl_price") or 0)
        tp_price = float(state.get("tp_price") or 0)
        old_highest_price = float(state.get("highest_price") or entry_price)
        entry_time = state.get("entry_time")

        held_minutes = minutes_since(entry_time)

        highest_price = max(old_highest_price, exit_price)
        updated_sl_price = old_sl_price

        gain_pct = (exit_price - entry_price) / entry_price if entry_price > 0 else 0

        # Move stop to breakeven after small profit.
        if gain_pct >= PARAMS["breakeven_trigger_pct"]:
            updated_sl_price = max(updated_sl_price, entry_price)

        # Start trailing after stronger profit.
        if gain_pct >= PARAMS["trail_start_pct"]:
            trailing_stop = highest_price * (1 - PARAMS["trail_distance_pct"])
            updated_sl_price = max(updated_sl_price, trailing_stop)

        state_updates = {
            "highest_price": highest_price,
            "sl_price": updated_sl_price,
        }

        # Stop-loss or trailing stop.
        if exit_price <= updated_sl_price:
            if updated_sl_price >= entry_price:
                reason = "trailing/breakeven stop hit using live ANDX price"
            else:
                reason = "stop-loss hit using live ANDX price"

            return Decision(
                "SELL",
                exit_price,
                note=reason,
                state_updates=state_updates,
            )

        # Take profit if reached.
        if exit_price >= tp_price:
            return Decision(
                "SELL",
                exit_price,
                note="take-profit hit using live ANDX price",
                state_updates=state_updates,
            )

        # Soft max hold: only sell if trend is no longer healthy.
        if held_minutes >= PARAMS["soft_max_hold_minutes"] and not trend_healthy:
            return Decision(
                "SELL",
                exit_price,
                note="soft max hold reached and trend weakened",
                state_updates=state_updates,
            )

        # Hard max hold: sell no matter what.
        if held_minutes >= PARAMS["hard_max_hold_minutes"]:
            return Decision(
                "SELL",
                exit_price,
                note="hard max hold reached",
                state_updates=state_updates,
            )

        return Decision(
            "HOLD",
            exit_price,
            note=(
                f"holding | held={held_minutes:.1f} min | "
                f"live_exit_price={format_price(exit_price)} | "
                f"highest={format_price(highest_price)} | "
                f"active_sl={format_price(updated_sl_price)} | "
                f"trend_healthy={trend_healthy}"
            ),
            state_updates=state_updates,
        )

    # ---------------------------------------------------------
    # ENTRY LOGIC
    # ---------------------------------------------------------
    if in_cooldown(strategy_state):
        return Decision(
            "HOLD",
            signal_price,
            note=f"waiting | cooldown active until {strategy_state.get('cooldown_until')}",
        )

    distance_from_ema_pct = abs(signal_price - ema_fast) / ema_fast
    near_ema = distance_from_ema_pct <= PARAMS["max_distance_from_ema_pct"]

    recent_low = float(low.tail(3).min())
    pullback_to_ema = recent_low <= ema_fast * 1.002

    rebound = close.iloc[-1] > close.iloc[-2]

    pullback_rsi_ok = PARAMS["pullback_rsi_min"] <= rsi <= PARAMS["pullback_rsi_max"]

    pullback_entry = (
        uptrend
        and near_ema
        and pullback_to_ema
        and rebound
        and pullback_rsi_ok
        and regime_ok
    )

    # Breakout entry: allows participation when a market trends strongly
    # without ever offering a clean pullback.
    lookback_high = float(high.tail(PARAMS["breakout_lookback"]).iloc[:-1].max())
    breakout_level = lookback_high * (1 + PARAMS["breakout_buffer_pct"])

    breakout_rsi_ok = PARAMS["breakout_rsi_min"] <= rsi <= PARAMS["breakout_rsi_max"]

    breakout_entry = (
        uptrend
        and breakout_rsi_ok
        and signal_price > breakout_level
        and not last_n_green(df, 8)
        and regime_ok
    )

    # VOLUME-MODE entry: fire on trend participation alone.
    # main.py only calls decide() for symbols the SCANNER has already vetted
    # (score, ADX, RSI, volume, uptrend), so by the time we get here the
    # market quality check has effectively already happened. Pullback and
    # breakout each demand a specific geometry that a steadily-grinding
    # uptrend never offers -- which is why the bot can sit idle through an
    # entire green session. This path buys that approved strength directly.
    #
    # Trade quality is intentionally sacrificed for trade count.
    trend_entry = (
        PARAMS.get("use_trend_entry", False)
        and uptrend
        and PARAMS.get("trend_entry_rsi_min", 50) <= rsi <= PARAMS.get("trend_entry_rsi_max", 76)
        and regime_ok
    )

    adx_note = f" | ADX={adx_value:.1f}" if adx_value is not None else ""

    if pullback_entry or breakout_entry or trend_entry:
        entry_reference = float(live_price) if live_price is not None else signal_price

        tp_price = entry_reference * (1 + PARAMS["take_profit_pct"])
        sl_price = entry_reference * (1 - PARAMS["initial_stop_loss_pct"])

        if pullback_entry:
            # Reward RSI close to the middle of the pullback band and a
            # tight distance from EMA (a cleaner, more confident pullback).
            rsi_mid = (PARAMS["pullback_rsi_min"] + PARAMS["pullback_rsi_max"]) / 2
            score = 100 - abs(rsi - rsi_mid) * 2 - distance_from_ema_pct * 10000

            reason = (
                f"pullback entry | RSI={rsi:.2f} | "
                f"near_ema={near_ema} | distance_ema={distance_from_ema_pct:.4f} | "
                f"pullback={pullback_to_ema} | rebound={rebound}{adx_note}"
            )
        elif breakout_entry:
            # Reward how far price has broken above the recent range.
            breakout_strength_pct = (signal_price - breakout_level) / breakout_level
            score = 50 + breakout_strength_pct * 10000

            reason = (
                f"breakout entry | RSI={rsi:.2f} | "
                f"signal_price={format_price(signal_price)} | breakout_level={format_price(breakout_level)}{adx_note}"
            )
        else:
            # Trend-participation entry. Scored BELOW pullback (100-ish) and
            # breakout (50+) on purpose, so that when a real setup exists on
            # another symbol, main.py's score ranking still prefers it.
            score = 40 + (rsi - 50)

            reason = (
                f"trend entry (volume mode) | RSI={rsi:.2f} | "
                f"uptrend={uptrend} | scanner-approved{adx_note}"
            )

        return Decision(
            "BUY",
            signal_price,
            tp_price=tp_price,
            sl_price=sl_price,
            note=reason,
            score=score,
        )

    return Decision(
        "HOLD",
        signal_price,
        note=(
            f"waiting | RSI={rsi:.2f} | uptrend={uptrend} | "
            f"near_ema={near_ema} | distance_ema={distance_from_ema_pct:.4f} | "
            f"pullback={pullback_to_ema} | rebound={rebound} | "
            f"breakout_level={format_price(breakout_level)}{adx_note}"
            + (f" | regime_ok={regime_ok}" if PARAMS["use_adx_filter"] else "")
        ),
    )