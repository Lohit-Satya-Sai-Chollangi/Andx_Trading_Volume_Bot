"""Maker-fill backtest -- does the strategy's edge survive LIMIT (post_only) orders?

WHY THIS EXISTS
---------------
The live bot uses ANDX *instant* (taker) orders, which cross the spread and
cost ~0.7-1% per round trip. Four taker backtests showed that spread eats the
strategy's entire edge: even on the best symbols (LINK/SOL/ETH) the average
WIN is ~+0.4% while the round-trip cost is ~0.9%, so live P&L bleeds down.

ANDX also exposes a real LIMIT order (POST /api/v1/orders/, order_type="limit",
post_only=true) whose maker fee is ~0. If the strategy still makes money when
it only gets *maker* fills, then rebuilding the bot around limit orders is the
profit path. If the strategy needs to chase breakouts (and therefore rarely
fills as a resting maker), the edge collapses and the rebuild isn't worth it.

THE HONEST APPROXIMATION (read before trusting the number)
----------------------------------------------------------
We only have HOURLY candles, but maker-fill is a WITHIN-the-hour question
(did price dip to my resting limit before running away?). With only OHLC per
bar we cannot see the path inside a bar. So this models maker fills as:

  * When the strategy signals BUY at bar i's close, we do NOT fill instantly.
    Instead we rest a post_only limit BUY at:  close * (1 - LIMIT_OFFSET_PCT).
    (A maker buy must sit at/below market or it would cross and be taker.)
  * The order fills if, within FILL_TIMEOUT_BARS subsequent bars, some bar's
    LOW touches the limit price. Fill price = the limit price. Fee = 0.
  * If price never comes back down within the timeout, the signal is MISSED
    (this is the breakout-ran-away case -- the cost of being a maker).

  Exits are left as taker/instant at the bar close with fee=0 for a clean
  "does the ENTRY edge survive" read. (Real exits could also be maker; this
  is deliberately optimistic on exits so a FAIL here is a hard fail.)

Because of the hourly-bar limitation this OVERSTATES fills a little (a bar low
that only kissed the price for one tick is counted as a fill). So treat a PASS
as "worth investigating with finer data," not "guaranteed profit," and a FAIL
as fairly decisive.

Tunables below let you see how sensitive the result is to how patient/greedy
the limit placement is.

USAGE
-----
    python backtest_maker_fills.py --days 60 --symbols LINK ETH SOL
    python backtest_maker_fills.py --days 60 --symbols LINK ETH SOL --offset 0.001 --timeout 6
"""

import argparse
from datetime import datetime, timezone

import feed
import portfolio
import strategy


# ---- Maker-fill model tunables (overridable via CLI) --------------------
# How far BELOW the signal close we rest the limit buy. 0.0 = at the close
# (fills easily, but a true post_only at the close may still cross); a small
# positive offset like 0.001-0.003 is more realistic for a resting maker.
DEFAULT_LIMIT_OFFSET_PCT = 0.002
# How many bars we leave the limit resting before giving up (missed signal).
DEFAULT_FILL_TIMEOUT_BARS = 4


def run_maker_backtest_for_symbol(symbol, df, use_adx_filter, offset_pct, timeout_bars):
    """Walk forward, but fill BUY signals as resting post_only limit orders."""
    original_setting = strategy.PARAMS["use_adx_filter"]
    strategy.PARAMS["use_adx_filter"] = use_adx_filter

    state = portfolio.flat_position()
    strategy_state = portfolio.default_symbol_strategy_state()

    trades = []
    open_trade = None

    signals = 0        # how many BUY signals the strategy produced
    filled = 0         # how many actually filled as a resting maker
    missed = 0         # signals whose limit never got hit (breakout ran away)

    # A pending resting limit order: dict(price, place_index, deadline_index)
    pending = None

    try:
        highs = df["high"].astype(float).values
        lows = df["low"].astype(float).values

        for i in range(strategy.WARMUP, len(df)):
            window = df.iloc[: i + 1]
            candle_time = datetime.fromtimestamp(
                int(window["timestamp"].iloc[-1]), tz=timezone.utc
            )
            candle_close = float(window["close"].iloc[-1])

            # --- 1. Try to fill any resting limit order against THIS bar ---
            if pending is not None and state.get("position") != "LONG":
                if lows[i] <= pending["price"]:
                    # Filled as maker at the limit price, fee = 0.
                    fill_price = pending["price"]
                    filled += 1

                    # Recompute TP/SL off the actual fill price (as the live
                    # bot would, using entry_reference = fill price).
                    tp_price = fill_price * (1 + strategy.PARAMS["take_profit_pct"])
                    sl_price = fill_price * (1 - strategy.PARAMS["initial_stop_loss_pct"])

                    state = {
                        "position": "LONG",
                        "entry_price": fill_price,
                        "tp_price": tp_price,
                        "sl_price": sl_price,
                        "highest_price": fill_price,
                        "entry_time": candle_time.isoformat(),
                        "unknown_position": False,
                    }
                    open_trade = {
                        "entry_time": candle_time,
                        "entry_price": fill_price,
                    }
                    pending = None
                elif i >= pending["deadline_index"]:
                    # Never came back down in time -> missed signal.
                    missed += 1
                    pending = None

            # --- 2. Ask the real strategy what it wants to do this bar ------
            decision = strategy.decide(
                window,
                state,
                live_price=candle_close,
                strategy_state=strategy_state,
            )

            if state.get("position") == "LONG" and decision.state_updates:
                state.update(decision.state_updates)

            # --- 3. BUY signal -> place a resting limit (don't fill now) ----
            if (
                decision.action == "BUY"
                and state.get("position") != "LONG"
                and pending is None
            ):
                signals += 1
                limit_price = candle_close * (1 - offset_pct)
                pending = {
                    "price": limit_price,
                    "place_index": i,
                    "deadline_index": i + timeout_bars,
                }

            # --- 4. SELL -> exit at close (modeled taker exit, fee 0) -------
            elif decision.action == "SELL" and state.get("position") == "LONG":
                if "stop-loss" in decision.note or (
                    "trailing" in decision.note and candle_close < open_trade["entry_price"]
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
                        "pnl_pct": pnl_pct,
                        "held_hours": held_hours,
                    })
                    open_trade = None

                state = portfolio.flat_position()

    finally:
        strategy.PARAMS["use_adx_filter"] = original_setting

    return trades, signals, filled, missed


def summarize(trades, signals, filled, missed, label):
    print(f"\n{'=' * 90}")
    print(label)
    print("=" * 90)

    fill_rate = (filled / signals * 100) if signals else 0
    print(f"BUY signals:         {signals}")
    print(f"Filled as maker:     {filled} ({fill_rate:.1f}% of signals)")
    print(f"Missed (ran away):   {missed}")

    if not trades:
        print("No completed trades.")
        return

    wins = [t for t in trades if t["pnl_pct"] > 0]
    total_pnl = sum(t["pnl_pct"] for t in trades)
    avg_win = sum(t["pnl_pct"] for t in wins) / len(wins) if wins else 0
    losses = [t for t in trades if t["pnl_pct"] <= 0]
    avg_loss = sum(t["pnl_pct"] for t in losses) / len(losses) if losses else 0
    avg_hold = sum(t["held_hours"] for t in trades) / len(trades)

    print(f"Completed trades:    {len(trades)}")
    print(f"Win rate:            {len(wins)}/{len(trades)} ({len(wins)/len(trades)*100:.1f}%)")
    print(f"Average win:         {avg_win:+.3f}%")
    print(f"Average loss:        {avg_loss:+.3f}%")
    print(f"Average hold time:   {avg_hold:.1f} hours")
    print(f"Total P&L (summed):  {total_pnl:+.3f}%  (maker fee=0, not compounded)")
    print(f"                     ^ compare to the TAKER run: this should be")
    print(f"                       much higher if avoiding the spread helps.")

    by_symbol = {}
    for t in trades:
        by_symbol.setdefault(t["symbol"], []).append(t["pnl_pct"])
    print("\nPer-symbol P&L (maker fills):")
    for sym, pnls in sorted(by_symbol.items()):
        w = sum(1 for p in pnls if p > 0)
        print(f"  {sym:6s}: {len(pnls):3d} trades | {sum(pnls):+7.2f}% total | {w}/{len(pnls)} wins")


def main():
    parser = argparse.ArgumentParser(description="Maker-fill backtest for the ANDX strategy.")
    parser.add_argument("--days", type=int, default=60)
    parser.add_argument("--symbols", nargs="+", default=["LINK", "ETH", "SOL"])
    parser.add_argument("--offset", type=float, default=DEFAULT_LIMIT_OFFSET_PCT,
                        help="Limit placed this fraction BELOW signal close (default 0.002 = 0.2%%).")
    parser.add_argument("--timeout", type=int, default=DEFAULT_FILL_TIMEOUT_BARS,
                        help="Bars to leave the limit resting before treating the signal as missed.")
    args = parser.parse_args()

    print(f"Maker-fill test | offset={args.offset*100:.2f}% below close | "
          f"timeout={args.timeout} bars | fee=0")
    print(f"Fetching {args.days}d hourly history for {args.symbols}...")

    data = {}
    for symbol in args.symbols:
        df = feed.recent_bars(symbol, days=args.days)
        if len(df) < strategy.WARMUP:
            print(f"  [{symbol}] only {len(df)} candles, need {strategy.WARMUP}+ -- skipping.")
            continue
        data[symbol] = df.reset_index(drop=True)
        print(f"  [{symbol}] {len(df)} candles.")

    for adx in (False, True):
        all_trades, tot_sig, tot_fill, tot_miss = [], 0, 0, 0
        for symbol, df in data.items():
            trades, sig, fil, mis = run_maker_backtest_for_symbol(
                symbol, df, adx, args.offset, args.timeout
            )
            all_trades.extend(trades)
            tot_sig += sig
            tot_fill += fil
            tot_miss += mis
        label = f"MAKER FILLS -- ADX filter {'ON' if adx else 'OFF'} -- {args.days}d, {len(data)} symbols"
        summarize(all_trades, tot_sig, tot_fill, tot_miss, label)

    print(f"\n{'=' * 90}")
    print("HOW TO READ THIS")
    print("=" * 90)
    print("Fill rate is the crux: if only a small % of BUY signals fill as a")
    print("maker, the strategy is a breakout-chaser that can't rest patiently,")
    print("and limit orders won't work for it -- even at fee=0.")
    print("If fill rate is decent AND total P&L is solidly positive, the limit-")
    print("order rebuild is worth doing. Try --offset 0.0 (fill at close, most")
    print("optimistic) and --offset 0.003 (more realistic resting) to see the")
    print("range. A result that only works at offset 0.0 is fragile.")


if __name__ == "__main__":
    main()