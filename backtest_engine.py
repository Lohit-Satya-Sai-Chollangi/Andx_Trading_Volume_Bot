"""Walk-forward backtest engine for the Sample-6 strategy.

Design principle: this imports and calls the REAL strategy.decide() and
portfolio.py functions your live bot uses -- it does not reimplement the
logic separately. That guarantees the backtest and live bot can never
silently drift apart (a very common, very costly class of backtesting bug).

What this tests: given real historical Coinbase candles, would the
strategy's entry/exit logic have produced a profitable sequence of trades?
Run once with PARAMS["use_adx_filter"]=False (baseline) and once with it
=True, to see whether the regime filter actually improves results across
a real, multi-week sample -- not just one day's 15 trades.

LIMITATIONS (read before trusting the output):
1. No live ANDX price data exists historically, so this uses each hourly
   candle's own close as a stand-in for "live_price" at that point in
   time. Live trading checks exits every 5 minutes against a real ANDX
   tick; this backtest only checks once per hour. That means this
   OVERSTATES how long a real stop-loss/take-profit might take to
   trigger, and likely UNDERSTATES whipsaw-driven stop-outs that a real
   5-minute check would catch. Results here are directional evidence,
   not a precise prediction of live P&L.
2. No fees or slippage are modeled. Real trading will do somewhat worse
   than this shows, especially at reasonable trade frequency.
3. This tests STRATEGY SIGNAL QUALITY only -- it does not simulate
   position sizing, capital limits, MAX_CONCURRENT_POSITIONS, or the
   account-level risk brakes. Treat this as "is the underlying signal
   good," not "what would my exact account balance have done."

Usage:
    python backtest_engine.py --days 60 --symbols BTC ETH SOL LINK AVAX DOGE XRP
"""

import argparse
import copy
from datetime import datetime, timezone

import feed
import portfolio
import strategy


def run_backtest_for_symbol(symbol, df, use_adx_filter):
    """Walk forward through df (a full historical OHLCV frame for one
    symbol) one candle at a time, calling the real strategy.decide() at
    each step with only the data available up to that point (no lookahead).
    Returns a list of completed trades.
    """
    original_setting = strategy.PARAMS["use_adx_filter"]
    strategy.PARAMS["use_adx_filter"] = use_adx_filter

    state = portfolio.flat_position()
    strategy_state = portfolio.default_symbol_strategy_state()

    trades = []
    open_trade = None

    try:
        for i in range(strategy.WARMUP, len(df)):
            window = df.iloc[: i + 1]
            candle_time = datetime.fromtimestamp(
                int(window["timestamp"].iloc[-1]), tz=timezone.utc
            )
            candle_close = float(window["close"].iloc[-1])

            decision = strategy.decide(
                window,
                state,
                live_price=candle_close,
                strategy_state=strategy_state,
            )

            if state.get("position") == "LONG" and decision.state_updates:
                state.update(decision.state_updates)

            if decision.action == "BUY" and state.get("position") != "LONG":
                state = {
                    "position": "LONG",
                    "entry_price": candle_close,
                    "tp_price": decision.tp_price,
                    "sl_price": decision.sl_price,
                    "highest_price": candle_close,
                    "entry_time": candle_time.isoformat(),
                    "unknown_position": False,
                }
                open_trade = {
                    "entry_time": candle_time,
                    "entry_price": candle_close,
                    "entry_note": decision.note,
                }

            elif decision.action == "SELL" and state.get("position") == "LONG":
                entry_price = open_trade["entry_price"] if open_trade else candle_close

                if "stop-loss" in decision.note or (
                    "trailing" in decision.note and candle_close < entry_price
                ):
                    cooldown_until = candle_time.timestamp() + strategy.PARAMS["stop_loss_cooldown_minutes"] * 60
                    strategy_state["cooldown_until"] = datetime.fromtimestamp(
                        cooldown_until, tz=timezone.utc
                    ).isoformat()
                strategy_state["last_exit_reason"] = decision.note
                strategy_state["last_exit_time"] = candle_time.isoformat()

                if open_trade:
                    pnl_pct = (candle_close - open_trade["entry_price"]) / open_trade["entry_price"] * 100
                    held_hours = (candle_time - open_trade["entry_time"]).total_seconds() / 3600
                    trades.append({
                        "symbol": symbol,
                        "entry_time": open_trade["entry_time"],
                        "entry_price": open_trade["entry_price"],
                        "exit_time": candle_time,
                        "exit_price": candle_close,
                        "exit_reason": decision.note,
                        "pnl_pct": pnl_pct,
                        "held_hours": held_hours,
                    })
                    open_trade = None

                state = portfolio.flat_position()

    finally:
        strategy.PARAMS["use_adx_filter"] = original_setting

    return trades


def summarize(trades, label):
    print(f"\n{'=' * 90}")
    print(f"{label}")
    print("=" * 90)

    if not trades:
        print("No trades generated.")
        return

    wins = [t for t in trades if t["pnl_pct"] > 0]
    losses = [t for t in trades if t["pnl_pct"] <= 0]
    total_pnl = sum(t["pnl_pct"] for t in trades)
    avg_win = sum(t["pnl_pct"] for t in wins) / len(wins) if wins else 0
    avg_loss = sum(t["pnl_pct"] for t in losses) / len(losses) if losses else 0
    avg_hold = sum(t["held_hours"] for t in trades) / len(trades)

    print(f"Total trades:        {len(trades)}")
    print(f"Win rate:            {len(wins)}/{len(trades)} ({len(wins)/len(trades)*100:.1f}%)")
    print(f"Average win:         {avg_win:+.3f}%")
    print(f"Average loss:        {avg_loss:+.3f}%")
    print(f"Average hold time:   {avg_hold:.1f} hours")
    print(f"Total P&L (summed):  {total_pnl:+.3f}%  (not compounded -- directional only)")

    if avg_loss != 0:
        rr_ratio = abs(avg_win / avg_loss)
        breakeven_wr = 1 / (1 + rr_ratio) * 100
        print(f"Realized R:R ratio:  {rr_ratio:.2f}:1 (needs >{breakeven_wr:.1f}% win rate to break even)")

    by_symbol = {}
    for t in trades:
        by_symbol.setdefault(t["symbol"], []).append(t["pnl_pct"])

    print("\nPer-symbol breakdown:")
    for symbol, pnls in sorted(by_symbol.items()):
        wins_s = sum(1 for p in pnls if p > 0)
        print(f"  {symbol:6s}: {len(pnls):3d} trades | {sum(pnls):+7.2f}% total | {wins_s}/{len(pnls)} wins")


def main():
    parser = argparse.ArgumentParser(description="Backtest Sample-6 strategy against real Coinbase history.")
    parser.add_argument("--days", type=int, default=60, help="How many days of history to pull per symbol.")
    parser.add_argument(
        "--symbols", nargs="+",
        default=["BTC", "ETH", "SOL", "LINK", "AVAX", "DOGE", "XRP"],
        help="Symbols to backtest.",
    )
    args = parser.parse_args()

    print(f"Fetching {args.days} days of hourly Coinbase history for {args.symbols}...")
    print("(this can take a few minutes -- Coinbase's public API is rate-limited)")

    data = {}
    for symbol in args.symbols:
        print(f"  Fetching {symbol}...")
        df = feed.recent_bars(symbol, days=args.days)
        if len(df) < strategy.WARMUP:
            print(f"  [{symbol}] Only {len(df)} candles available, need {strategy.WARMUP}+ -- skipping.")
            continue
        data[symbol] = df
        print(f"  [{symbol}] {len(df)} candles loaded.")

    print(f"\nRunning baseline (no ADX filter) across {len(data)} symbols...")
    baseline_trades = []
    for symbol, df in data.items():
        baseline_trades.extend(run_backtest_for_symbol(symbol, df, use_adx_filter=False))

    print(f"Running ADX-gated variant across {len(data)} symbols...")
    adx_trades = []
    for symbol, df in data.items():
        adx_trades.extend(run_backtest_for_symbol(symbol, df, use_adx_filter=True))

    summarize(baseline_trades, f"BASELINE (no regime filter) -- {args.days} days, {len(data)} symbols")
    summarize(adx_trades, f"ADX-GATED (adx_min={strategy.PARAMS['adx_min']}) -- {args.days} days, {len(data)} symbols")

    print(f"\n{'=' * 90}")
    print("HEAD-TO-HEAD")
    print("=" * 90)
    base_total = sum(t["pnl_pct"] for t in baseline_trades) if baseline_trades else 0
    adx_total = sum(t["pnl_pct"] for t in adx_trades) if adx_trades else 0
    print(f"Baseline total P&L:   {base_total:+.3f}%  across {len(baseline_trades)} trades")
    print(f"ADX-gated total P&L:  {adx_total:+.3f}%  across {len(adx_trades)} trades")
    print(f"\nFewer trades with ADX filter is EXPECTED (it's designed to trade less, "
          f"more selectively) -- the real question is whether the P&L per trade and "
          f"total improved enough to be worth the reduced volume.")


if __name__ == "__main__":
    main()