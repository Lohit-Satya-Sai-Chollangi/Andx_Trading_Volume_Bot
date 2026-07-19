"""Offline dry-run for the ANDX dynamic swing bot.

This test:

1. Tests cost-ranked symbol discovery.
2. Runs a complete scanner/trading cycle.
3. Confirms MAX_CONCURRENT_POSITIONS is respected.
4. Confirms stop-loss exit and cooldown behavior.
5. Confirms BTC weakness blocks all new entries.

No network calls are made.
No real ANDX orders are placed.
Live state files are never modified.
"""

import json
import os
import tempfile
import zlib
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd


# ============================================================
# SANDBOX
# ============================================================

_tmp = Path(tempfile.mkdtemp(prefix="andx_test_"))
os.chdir(_tmp)

import feed
import main
import market_scanner
import portfolio
import risk_manager
import strategy


# Redirect every state file to the temporary sandbox.
for module, file_names in [
    (
        portfolio,
        [
            "POSITIONS_FILE",
            "STRATEGY_STATE_FILE",
        ],
    ),
    (
        risk_manager,
        [
            "RISK_FILE",
        ],
    ),
    (
        main,
        [
            "SYMBOLS_FILE",
            "SCAN_CACHE_FILE",
            "SCAN_CURSOR_FILE",
            "JOURNAL_FILE",
        ],
    ),
]:
    for file_name in file_names:
        original_path = getattr(module, file_name)
        setattr(module, file_name, _tmp / original_path.name)


print(f"[test] sandboxed state files in {_tmp}")


# ============================================================
# SYNTHETIC COINBASE CANDLES
# ============================================================

def fake_recent_bars(coin="BTC", days=10):
    """Return deterministic hourly OHLCV candles for testing."""

    number_of_bars = days * 24

    seed = zlib.crc32(coin.encode())
    random_generator = np.random.default_rng(seed)

    # BTC and SOL receive a slightly stronger artificial trend.
    drift = 0.0012 if coin in ("BTC", "SOL") else 0.0004

    returns = (
        drift
        + random_generator.standard_normal(number_of_bars) * 0.004
    )

    close = 100 * np.exp(np.cumsum(returns))

    open_prices = np.roll(close, 1)
    open_prices[0] = close[0]

    high = np.maximum(open_prices, close) * 1.002
    low = np.minimum(open_prices, close) * 0.998

    timestamps = (
        np.arange(number_of_bars) * 3600
        + 1_750_000_000
    )

    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": open_prices,
            "high": high,
            "low": low,
            "close": close,
            "volume": random_generator.uniform(
                100,
                1000,
                number_of_bars,
            ),
        }
    )


# Patch both references because market_scanner imports feed.
feed.recent_bars = fake_recent_bars
market_scanner.feed.recent_bars = fake_recent_bars


# ============================================================
# FAKE COINBASE DISCOVERY
# ============================================================

FAKE_COINBASE_SYMBOLS = [
    "APE",
    "AVAX",
    "BTC",
    "DOGE",
    "ETH",
    "LINK",
    "SOL",
    "XRP",
]

main.get_coinbase_online_usd_symbols = (
    lambda: list(FAKE_COINBASE_SYMBOLS)
)


# ============================================================
# FAKE ANDX EXCHANGE
# ============================================================

class FakeANDX:
    """Small in-memory fake of the ANDX exchange."""

    # APE is intentionally made too expensive for discovery.
    SPREADS = {
        "APE": 0.025,
    }

    DEFAULT_SPREAD = 0.003

    def __init__(self):
        self.balances = {
            "USDT": 86.0,
        }

        self.prices = {}
        self.orders = 0
        self.calls = []

    def _price(self, symbol):
        return self.prices.setdefault(symbol, 100.0)

    def get_balances(self, account="Main"):
        self.calls.append("balances")
        return dict(self.balances)

    def get_available(self, currency, account="Main"):
        return float(self.balances.get(currency, 0.0))

    def get_quote(self, buy_currency, sell_currency, amount):
        self.calls.append(
            f"quote:{buy_currency}/{sell_currency}"
        )

        amount = float(amount)

        # Buying a cryptocurrency using USDT.
        if sell_currency == "USDT":
            price = self._price(buy_currency)
            coin_amount = amount / price

            return {
                "sell_currency_amount": f"{amount:.8f}",
                "buy_currency_amount": f"{coin_amount:.8f}",
                "visible_price": f"{price}",
            }

        # Selling a cryptocurrency back to USDT.
        price = self._price(sell_currency)

        spread = self.SPREADS.get(
            sell_currency,
            self.DEFAULT_SPREAD,
        )

        usdt_received = amount * price * (1 - spread)

        return {
            "sell_currency_amount": f"{amount:.8f}",
            "buy_currency_amount": f"{usdt_received:.8f}",
            "visible_price": f"{price}",
        }

    def place_instant_order(
        self,
        buy_currency,
        sell_currency,
        sell_amount,
        buy_amount,
        visible_price,
    ):
        self.orders += 1

        sell_amount = float(sell_amount)
        buy_amount = float(buy_amount)

        if sell_currency == "USDT":
            # BUY cryptocurrency.
            self.balances["USDT"] = (
                self.balances.get("USDT", 0.0)
                - sell_amount
            )

            self.balances[buy_currency] = (
                self.balances.get(buy_currency, 0.0)
                + buy_amount
            )

        else:
            # SELL cryptocurrency.
            self.balances[sell_currency] = max(
                0.0,
                self.balances.get(sell_currency, 0.0)
                - sell_amount,
            )

            self.balances["USDT"] = (
                self.balances.get("USDT", 0.0)
                + buy_amount
            )

        return {
            "order_number": f"T{self.orders}",
        }

    def get_order_status(self, order_number):
        return "F"

    def get_trade_history(
        self,
        date_range="DAY",
        page_number=1,
        account_name="Main",
    ):
        return {
            "trades": [],
            "has_next": False,
        }


api = FakeANDX()


# ============================================================
# HELPERS
# ============================================================

def read_positions():
    if not portfolio.POSITIONS_FILE.exists():
        return {}

    return json.loads(
        portfolio.POSITIONS_FILE.read_text()
    )


def read_strategy_states():
    if not portfolio.STRATEGY_STATE_FILE.exists():
        return {}

    return json.loads(
        portfolio.STRATEGY_STATE_FILE.read_text()
    )


def get_long_symbols():
    positions = read_positions()

    return [
        symbol
        for symbol, position in positions.items()
        if position.get("position") == "LONG"
    ]


def clear_account_cooldown(account_value=86.0):
    state = risk_manager.load_state(account_value)

    state["last_trade_time"] = 0

    # Keep the test baseline aligned with the fake account.
    state["daily_start_value"] = account_value
    state["weekly_start_value"] = account_value

    risk_manager.save_state(state)


def clear_symbol_cooldowns(symbols):
    states = portfolio.load_strategy_states(symbols)

    for symbol in states:
        states[symbol]["cooldown_until"] = ""

    portfolio.save_strategy_states(states)


def refresh_cache_timestamps(cache):
    now_iso = datetime.now(timezone.utc).isoformat()

    for symbol in cache:
        cache[symbol]["timestamp"] = now_iso


# ============================================================
# TEST 1: COST-RANKED DISCOVERY
# ============================================================

symbols = main.discover_symbols(api)

assert "BTC" in symbols, symbols
assert "ETH" in symbols, symbols

assert "APE" not in symbols, (
    f"APE should be excluded because its round-trip cost "
    f"is greater than {main.DISCOVERY_MAX_RT_COST_PCT}%: "
    f"{symbols}"
)

saved_discovery = json.loads(
    main.SYMBOLS_FILE.read_text()
)

assert "APE" in saved_discovery["rejected_too_expensive"], (
    saved_discovery
)

assert all(
    cost <= main.DISCOVERY_MAX_RT_COST_PCT
    for cost in saved_discovery["costs"].values()
), saved_discovery["costs"]

print(
    "TEST 1 PASS: cost-ranked discovery kept "
    f"{symbols}, excluded APE "
    f"(toll "
    f"{saved_discovery['rejected_too_expensive']['APE']:.2f}%)"
)


# ============================================================
# TEST 2: COMPLETE CYCLE AND SCANNER CACHE
# ============================================================

cache = {}

main.run_once(api, symbols, cache)

assert len(cache) > 0, (
    "Scanner cache is empty."
)

assert all(
    "score" in cache[symbol]
    and "tradable" in cache[symbol]
    and "exit_now" in cache[symbol]
    and "timestamp" in cache[symbol]
    for symbol in cache
), cache

first_cycle_longs = get_long_symbols()

assert len(first_cycle_longs) <= main.MAX_NEW_ENTRIES_PER_CYCLE, (
    f"First cycle opened too many positions: "
    f"{first_cycle_longs}"
)

print(
    "TEST 2 PASS: full cycle ran; "
    f"scanner cached {len(cache)} symbols"
)


# ============================================================
# TEST 3: POSITION LIMIT WITH FORCED BUY SIGNALS
# ============================================================

# Freeze the scanner so this test controls the cache.
original_scan_next_batch = main.scan_next_batch
main.scan_next_batch = lambda symbols_to_scan, cache_to_update: None

refresh_cache_timestamps(cache)

for symbol in cache:
    cache[symbol]["tradable"] = True
    cache[symbol]["exit_now"] = False

clear_symbol_cooldowns(symbols)
clear_account_cooldown(86.0)

original_decide = strategy.decide


def forced_decide(
    df,
    state,
    live_price=None,
    strategy_state=None,
):
    """Force BUY for every flat eligible symbol."""

    if state.get("position") != "LONG":
        price = float(live_price or 100.0)

        return strategy.Decision(
            action="BUY",
            price=price,
            tp_price=price * 1.035,
            sl_price=price * 0.98,
            note="forced test entry",
            score=90.0,
        )

    return original_decide(
        df,
        state,
        live_price=live_price,
        strategy_state=strategy_state,
    )


strategy.decide = forced_decide
main.strategy.decide = forced_decide

# With MAX_NEW_ENTRIES_PER_CYCLE=1, this second cycle should
# add one more position and reach the two-position maximum.
main.run_once(api, symbols, cache)

longs = get_long_symbols()

assert len(longs) == main.MAX_CONCURRENT_POSITIONS, (
    f"Position-limit test failed: expected "
    f"{main.MAX_CONCURRENT_POSITIONS} open positions, "
    f"got {longs}"
)

assert len(longs) <= main.MAX_CONCURRENT_POSITIONS, (
    f"Bot exceeded MAX_CONCURRENT_POSITIONS: {longs}"
)

print(
    f"TEST 3 PASS: {len(longs)} positions are open "
    f"{longs}, respecting MAX_CONCURRENT_POSITIONS="
    f"{main.MAX_CONCURRENT_POSITIONS}"
)


# ============================================================
# TEST 4: STOP-LOSS EXIT AND COOLDOWN
# ============================================================

strategy.decide = original_decide
main.strategy.decide = original_decide

# Select one of the two positions for the stop-loss test.
stop_symbol = longs[0]

positions_before_stop = read_positions()
entry_price = float(
    positions_before_stop[stop_symbol]["entry_price"]
)

# Crash the fake ANDX live price well below the 2% stop.
api.prices[stop_symbol] = entry_price * 0.96

clear_account_cooldown(86.0)

main.run_once(api, symbols, cache)

positions_after_stop = read_positions()

assert (
    positions_after_stop[stop_symbol]["position"]
    == "FLAT"
), positions_after_stop[stop_symbol]

strategy_states = read_strategy_states()

assert (
    strategy_states[stop_symbol]["cooldown_until"]
    != ""
), (
    f"Cooldown was not applied after the "
    f"{stop_symbol} losing exit."
)

remaining_longs = get_long_symbols()

# The stopped-out symbol must no longer be held. (Checking the stopped
# symbol specifically is correct regardless of MAX_CONCURRENT_POSITIONS;
# an earlier version assumed a 2-position cap and broke at 1 position.)
assert stop_symbol not in remaining_longs, (
    f"{stop_symbol} still open after its stop-loss exit: "
    f"{remaining_longs}"
)

print(
    f"TEST 4 PASS: {stop_symbol} stop-loss exit executed, "
    "position became FLAT, and cooldown was applied"
)


# ============================================================
# TEST 5: BTC-WEAK GUARD BLOCKS ALL NEW ENTRIES
# ============================================================

# Start Test 5 from a completely clean portfolio.
clean_positions = {
    symbol: portfolio.flat_position()
    for symbol in symbols
}

portfolio.save_positions(clean_positions)

clean_strategy_states = {
    symbol: portfolio.default_symbol_strategy_state()
    for symbol in symbols
}

portfolio.save_strategy_states(
    clean_strategy_states
)

# Remove all cryptocurrency holdings from the fake exchange.
api.balances = {
    "USDT": 86.0,
}

refresh_cache_timestamps(cache)

for symbol in cache:
    cache[symbol]["tradable"] = True
    cache[symbol]["exit_now"] = False

# BTC weakness must block every otherwise valid BUY.
assert "BTC" in cache, (
    "BTC is missing from scanner cache."
)

cache["BTC"]["exit_now"] = True

strategy.decide = forced_decide
main.strategy.decide = forced_decide

clear_account_cooldown(86.0)

orders_before = api.orders

main.run_once(api, symbols, cache)

orders_after = api.orders
longs = get_long_symbols()

assert longs == [], (
    f"BTC-weak guard failed: positions opened {longs}"
)

assert orders_after == orders_before, (
    "BTC-weak guard placed an unexpected order: "
    f"{orders_before} -> {orders_after}"
)

print(
    "TEST 5 PASS: BTC scan-weak blocked all new entries"
)


# ============================================================
# RESTORE PATCHED FUNCTIONS
# ============================================================

strategy.decide = original_decide
main.strategy.decide = original_decide
main.scan_next_batch = original_scan_next_batch


print("\nALL 5 TESTS PASSED")
print("ANDX API calls made:", len(api.calls))
print("Fake orders placed:", api.orders)
print("Sandbox directory:", _tmp)
