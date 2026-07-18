"""ANDX dynamic multi-asset swing bot."""

import csv
import json
import os
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv

import feed
import market_scanner
import portfolio
import risk_manager
import strategy
from andx_api import ANDX, APIError

HERE = Path(__file__).parent
load_dotenv(HERE / ".env")

QUOTE = "USDT"
# Sized for LOW cost per trade: the ANDX round-trip toll is near-fixed in
# dollars (~$0.55-0.60), so $80 trades pay ~0.7% while $40 trades pay ~1.4%.
# Bigger size = cheaper per trade. Volume comes from RUN_EVERY_SECONDS
# (frequency), not from shrinking size or stacking positions.
TRADE_USD = 80.00
MIN_ORDER_USD = 5.00
MAX_CONCURRENT_POSITIONS = 1
MAX_NEW_ENTRIES_PER_CYCLE = 1
TOP_TRADABLE_SYMBOLS = 15  # hardcoded; .env was overriding the intended value

# Faster cycle = more exit/entry checks = more fills = more volume, at the
# SAME per-trade economics. This is the safe volume lever. If you see
# repeated "ANDX request retry" lines, raise this back toward 240.
RUN_EVERY_SECONDS = 120
MAX_ORDER_ATTEMPTS = 2
DUST_VALUE_USD = 6.00

DISCOVERY_QUOTE_USD = TRADE_USD  # probe at the size we TRADE: $20 quotes
# live in a different rounding regime (BTC at $20 = 0.00031 BTC, quantized
# to ~5 decimals -> several %% of phantom "cost"). Measured July 8: at $80
# ETH costs 0.68-0.74%%, at $20 it "costs" 2.9%%. Measure where you trade.
MAX_DISCOVERED_SYMBOLS = int(os.environ.get("MAX_DISCOVERED_SYMBOLS", "40"))
DISCOVERY_MAX_AGE_HOURS = 24.0
DISCOVERY_MAX_RT_COST_PCT = 1.5
SCAN_BATCH_SIZE = int(os.environ.get("SCAN_BATCH_SIZE", "20"))
MAX_ENTRY_ROUND_TRIP_COST_PCT = 1.5

# Symbols we hold but CANNOT sell on ANDX (e.g. a 0.007 ETH remnant that
# ANDX's instant book rejects with "cannot process your transaction").
# Treated as inert dust: never reconciled into a position, never occupy an
# entry slot, never flattened. Add a symbol here to stop it blocking entries.
IGNORE_HELD_SYMBOLS = {"ETH"}

STABLE_OR_CASH = {"USDT", "USDC", "USD", "DAI", "PYUSD", "USDS", "USD1", "EURC", "GUSD"}
COINBASE_PRODUCTS_URL = "https://api.exchange.coinbase.com/products"

JOURNAL_FILE = HERE / "trade_journal.csv"
SYMBOLS_FILE = HERE / "active_symbols.json"
SCAN_CACHE_FILE = HERE / "scan_cache.json"
SCAN_CURSOR_FILE = HERE / "scan_cursor.json"


def build_client():
    return ANDX(
        os.environ.get("ANDX_USER_NAME", ""),
        os.environ.get("ANDX_TOKEN", ""),
        os.environ.get("ANDX_API_KEY", ""),
        os.environ.get("ANDX_API_SECRET", ""),
        os.environ.get("ANDX_PASSPHRASE", ""),
    )


def _extract_symbol_from_market(item):
    if not isinstance(item, dict):
        return None

    for key in ("base_currency", "base_currency_code", "base", "baseCurrency"):
        value = item.get(key)
        if value:
            base = str(value).upper().strip()
            quote = str(
                item.get("counter_currency")
                or item.get("counter_currency_code")
                or item.get("quote")
                or ""
            ).upper()
            if not quote or quote == QUOTE:
                return base

    for key in ("ticker_id", "symbol", "pair", "market", "market_code", "id"):
        value = item.get(key)
        if not value:
            continue

        text = str(value).upper().strip()
        text = text.replace("_", "-").replace("/", "-")

        if text.endswith(f"-{QUOTE}"):
            return text[: -(len(QUOTE) + 1)]

        if text.endswith(QUOTE) and len(text) > len(QUOTE):
            return text[: -len(QUOTE)]

    return None


def _valid_symbol(symbol):
    if not symbol:
        return False

    if symbol in STABLE_OR_CASH:
        return False

    return bool(re.fullmatch(r"[A-Z0-9]{1,12}", symbol))


def get_coinbase_online_usd_symbols():
    response = requests.get(COINBASE_PRODUCTS_URL, timeout=20)
    response.raise_for_status()

    products = response.json()

    return sorted({
        str(p.get("base_currency", "")).upper()
        for p in products
        if p.get("quote_currency") == "USD"
        and p.get("status") == "online"
        and p.get("base_currency")
        and _valid_symbol(str(p.get("base_currency", "")).upper())
    })


def _probe_round_trip_cost(api, symbol):
    try:
        q1 = api.get_quote(symbol, QUOTE, f"{DISCOVERY_QUOTE_USD:.2f}")
        q2 = api.get_quote(QUOTE, symbol, str(q1["buy_currency_amount"]))
        return (1.0 - float(q2["buy_currency_amount"]) / DISCOVERY_QUOTE_USD) * 100.0
    except Exception:
        return None


def discover_symbols(api):
    force_refresh = os.environ.get("REFRESH_SYMBOLS", "0") == "1"

    if SYMBOLS_FILE.exists() and not force_refresh:
        try:
            cached = json.loads(SYMBOLS_FILE.read_text())
        except Exception:
            cached = None

        if isinstance(cached, dict) and cached.get("symbols"):
            age_h = (time.time() - float(cached.get("updated_ts", 0))) / 3600
            if age_h < DISCOVERY_MAX_AGE_HOURS:
                print(f"Using cached universe ({age_h:.1f}h old, {len(cached['symbols'])} symbols).")
                return cached["symbols"]

            print(f"Symbol cache is {age_h:.1f}h old -- refreshing.")

        elif isinstance(cached, list) and cached:
            print("Old-format symbol cache -- refreshing with cost probe.")

    print("Discovery: Coinbase universe -> ANDX paired-quote cost probe...")

    coinbase_symbols = get_coinbase_online_usd_symbols()

    print(
        f"Coinbase online USD symbols: {len(coinbase_symbols)} "
        f"(throttled probe, several minutes; runs once per {DISCOVERY_MAX_AGE_HOURS:.0f}h)"
    )

    costs = {}

    for i, symbol in enumerate(coinbase_symbols, 1):
        cost = _probe_round_trip_cost(api, symbol)

        if cost is not None:
            costs[symbol] = round(cost, 4)

        if i % 25 == 0:
            print(f"  ...{i}/{len(coinbase_symbols)} probed, {len(costs)} quotable so far")

    affordable = {
        symbol: cost
        for symbol, cost in costs.items()
        if cost <= DISCOVERY_MAX_RT_COST_PCT
    }

    ranked = sorted(affordable, key=affordable.get)
    final = sorted(ranked[:MAX_DISCOVERED_SYMBOLS])

    if not final:
        raise RuntimeError(
            "No affordable symbols discovered. Check ANDX credentials, or raise DISCOVERY_MAX_RT_COST_PCT."
        )

    too_expensive = {
        symbol: cost
        for symbol, cost in sorted(costs.items(), key=lambda kv: kv[1])
        if cost > DISCOVERY_MAX_RT_COST_PCT
    }

    SYMBOLS_FILE.write_text(json.dumps({
        "updated_ts": time.time(),
        "symbols": final,
        "costs": {s: costs[s] for s in final},
        "rejected_too_expensive": too_expensive,
    }, indent=2))

    print(f"Universe ({len(final)}, cost-ranked): {final}")

    if too_expensive:
        cheapest_reject = next(iter(too_expensive.items()))
        print(
            f"Excluded as too expensive: {len(too_expensive)} "
            f"(cheapest reject: {cheapest_reject[0]} at {cheapest_reject[1]:.2f}%)"
        )

    return final


def load_scan_cache():
    if not SCAN_CACHE_FILE.exists():
        return {}

    try:
        return json.loads(SCAN_CACHE_FILE.read_text())
    except Exception:
        return {}


def save_scan_cache(cache):
    SCAN_CACHE_FILE.write_text(json.dumps(cache, indent=2, default=str))


def load_scan_cursor():
    if not SCAN_CURSOR_FILE.exists():
        return 0

    try:
        return int(json.loads(SCAN_CURSOR_FILE.read_text()).get("cursor", 0))
    except Exception:
        return 0


def save_scan_cursor(cursor):
    SCAN_CURSOR_FILE.write_text(json.dumps({"cursor": int(cursor)}, indent=2))


def scan_next_batch(symbols, scan_cache):
    if not symbols:
        return

    cursor = load_scan_cursor() % len(symbols)

    batch_size = min(SCAN_BATCH_SIZE, len(symbols))

    batch = symbols[cursor: cursor + batch_size]

    if len(batch) < batch_size:
        batch += symbols[: batch_size - len(batch)]

    if "BTC" in symbols and "BTC" not in batch:
        batch = ["BTC"] + batch[:-1]

    print(f"Scanning market batch ({len(batch)}): {batch}")

    results = market_scanner.scan_market(batch)
    now = datetime.now(timezone.utc).isoformat()

    for result in results:
        scan_cache[result.symbol] = {
            "timestamp": now,
            "score": result.score,
            "tradable": result.tradable,
            "exit_now": result.exit_now,
            "reason": result.reason,
            "adx": result.adx,
            "rsi": result.rsi,
            "ret_24h": result.ret_24h,
            "ret_72h": result.ret_72h,
        }

        print(f"[{result.symbol}] {result.reason}")

    save_scan_cache(scan_cache)
    save_scan_cursor((cursor + SCAN_BATCH_SIZE) % len(symbols))


def select_top_symbols(scan_cache, limit=TOP_TRADABLE_SYMBOLS):
    """Return the top scanner-approved symbols only."""
    ranked = []

    for symbol, data in scan_cache.items():
        if not data.get("tradable", False):
            continue

        if data.get("exit_now", False):
            continue

        score = float(data.get("score", 0))
        ranked.append((symbol, score))

    ranked.sort(key=lambda item: item[1], reverse=True)

    return [symbol for symbol, score in ranked[:limit]]


def get_trade_amount(usdt_available, risk):
    multiplier = float(risk.get("trade_size_multiplier", 1.0))
    spend_amount = min(TRADE_USD * multiplier, usdt_available * 0.95)
    return spend_amount if spend_amount >= MIN_ORDER_USD else 0.0


def get_official_volume(api, date_range="DAY", max_pages=10):
    total_volume = 0.0

    for page_number in range(1, max_pages + 1):
        data = api.get_trade_history(
            date_range=date_range,
            page_number=page_number,
            account_name="Main",
        )

        trades = data.get("trades", [])

        for trade in trades:
            total_volume += float(trade.get("total_price") or 0)

        if not data.get("has_next"):
            break

    return total_volume


def confirm_status(api, order_number, tries=15):
    status = "?"

    for _ in range(tries):
        try:
            status = api.get_order_status(order_number)
        except APIError:
            status = "?"

        if status in ("F", "C", "R"):
            break

        time.sleep(1)

    return status


def estimate_round_trip_cost_pct(api, symbol, spend_amount):
    buy_quote = api.get_quote(symbol, QUOTE, f"{spend_amount:.2f}")

    buy_amount = float(buy_quote.get("buy_currency_amount") or 0)

    if buy_amount <= 0:
        return 999.0, buy_quote

    sell_quote = api.get_quote(QUOTE, symbol, f"{buy_amount:.8f}")

    back_usdt = float(sell_quote.get("buy_currency_amount") or 0)

    if back_usdt <= 0:
        return 999.0, buy_quote

    cost_pct = ((float(spend_amount) - back_usdt) / float(spend_amount)) * 100

    return cost_pct, buy_quote


def execute_buy(api, symbol, usdt_available, risk):
    spend_amount = get_trade_amount(usdt_available, risk)

    if spend_amount < MIN_ORDER_USD:
        print(f"[{symbol}] Not enough free USDT to place minimum order.")
        return "?", 0

    try:
        cost_pct, cached_quote = estimate_round_trip_cost_pct(api, symbol, spend_amount)

        print(f"[{symbol}] Estimated round-trip cost: {cost_pct:.2f}%")

        if cost_pct > MAX_ENTRY_ROUND_TRIP_COST_PCT:
            print(
                f"[{symbol}] Entry blocked: round-trip cost {cost_pct:.2f}% "
                f"> {MAX_ENTRY_ROUND_TRIP_COST_PCT:.2f}%"
            )
            return "BLOCKED_COST", 0

    except APIError as error:
        print(f"[{symbol}] Entry cost check failed: {error}")
        return "?", 0

    status = "?"

    for attempt in range(1, MAX_ORDER_ATTEMPTS + 1):
        print(f"[{symbol}] BUY attempt {attempt}/{MAX_ORDER_ATTEMPTS}")

        quote = cached_quote if attempt == 1 else api.get_quote(symbol, QUOTE, f"{spend_amount:.2f}")

        order = api.place_instant_order(
            symbol,
            QUOTE,
            quote["sell_currency_amount"],
            quote["buy_currency_amount"],
            quote["visible_price"],
        )

        order_number = order["order_number"]

        print(f"[{symbol}] Placed BUY order {order_number}")

        status = confirm_status(api, order_number)

        print(f"[{symbol}] BUY order {order_number} status: {status}")

        if status == "F":
            return status, float(quote["sell_currency_amount"])

        if status == "R":
            break

    return status, 0


def execute_sell(api, symbol, balance):
    amount_to_sell = max(0, balance - balance * 0.00001)

    if amount_to_sell <= 0:
        return "?", 0

    status = "?"

    for attempt in range(1, MAX_ORDER_ATTEMPTS + 1):
        print(f"[{symbol}] SELL attempt {attempt}/{MAX_ORDER_ATTEMPTS}")

        quote = api.get_quote(QUOTE, symbol, f"{amount_to_sell:.8f}")

        order = api.place_instant_order(
            QUOTE,
            symbol,
            quote["sell_currency_amount"],
            quote["buy_currency_amount"],
            quote["visible_price"],
        )

        order_number = order["order_number"]

        print(f"[{symbol}] Placed SELL order {order_number}")

        status = confirm_status(api, order_number)

        print(f"[{symbol}] SELL order {order_number} status: {status}")

        if status == "F":
            return status, float(quote["buy_currency_amount"])

        if status == "R":
            break

    return status, 0


def update_cooldown_after_exit(symbol_strategy_state, exit_note, entry_price, exit_price):
    losing_exit = exit_price < entry_price

    if losing_exit or "stop-loss" in exit_note:
        cooldown_until = datetime.now(timezone.utc) + timedelta(
            minutes=strategy.PARAMS["stop_loss_cooldown_minutes"]
        )
        symbol_strategy_state["cooldown_until"] = cooldown_until.isoformat()

    symbol_strategy_state["last_exit_reason"] = exit_note
    symbol_strategy_state["last_exit_time"] = datetime.now(timezone.utc).isoformat()


def log_cycle_row(
    symbol,
    price,
    balance,
    account_value,
    daily_loss_pct,
    weekly_loss_pct,
    official_rolling_volume,
    official_weekly_volume,
    action,
    status,
    note,
):
    file_exists = JOURNAL_FILE.exists()

    with open(JOURNAL_FILE, "a", newline="") as file:
        writer = csv.writer(file)

        if not file_exists:
            writer.writerow([
                "timestamp",
                "symbol",
                "price",
                "balance",
                "account_value",
                "daily_loss_pct",
                "weekly_loss_pct",
                "official_rolling_24h_volume",
                "official_weekly_volume",
                "action",
                "status",
                "note",
            ])

        writer.writerow([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            symbol,
            price,
            balance,
            account_value,
            daily_loss_pct,
            weekly_loss_pct,
            official_rolling_volume,
            official_weekly_volume,
            action,
            status,
            note,
        ])


def run_once(api, active_symbols, scan_cache=None):
    if scan_cache is None:
        scan_cache = load_scan_cache()

    positions = portfolio.load_positions(active_symbols)
    strategy_states = portfolio.load_strategy_states(active_symbols)

    scan_next_batch(active_symbols, scan_cache)

    top_symbols = select_top_symbols(scan_cache)

    print(f"Top {TOP_TRADABLE_SYMBOLS} scanner-approved symbols for entries: {top_symbols}")

    btc_weak = bool(scan_cache.get("BTC", {}).get("exit_now", False))

    if btc_weak:
        print("BTC scan is weak: blocking new entries this cycle.")

    balances_all = (
        api.get_balances()
        if hasattr(api, "get_balances")
        else {s: api.get_available(s) for s in [QUOTE] + active_symbols}
    )

    usdt_available = float(balances_all.get(QUOTE, 0.0))

    live_prices = {}
    balances = {}
    account_value_prices = {}
    executable_values = {}

    for symbol in active_symbols:
        balance = float(balances_all.get(symbol, 0.0) or 0.0)
        balances[symbol] = balance

        try:
            # Get an ordinary market quote for strategy/live-price usage.
            price_quote = api.get_quote(
                symbol,
                QUOTE,
                f"{DISCOVERY_QUOTE_USD:.2f}",
            )

            live_price = float(price_quote["visible_price"])

            live_prices[symbol] = live_price
            account_value_prices[symbol] = live_price
            positions[symbol]["last_known_price"] = live_price

            # For an asset actually held, value it using an executable
            # SELL quote rather than balance × visible_price.
            if balance > 0:
                market_value = balance * live_price

                sell_quote = api.get_quote(
                    QUOTE,
                    symbol,
                    f"{balance:.12f}",
                )

                executable_usdt = float(
                    sell_quote.get("buy_currency_amount") or 0
                )

                # ANDX won't quote below its ~$5 minimum order, so a genuinely
                # tiny (dust) holding gets a quote floored near that minimum,
                # massively over-valuing it (this is what inflated account
                # value from ~$81 to ~$112). If the executable quote is more
                # than ~2x the real market value, it's the floor on dust ->
                # use market value instead.
                if executable_usdt > 0:
                    if market_value > 0 and executable_usdt > market_value * 2:
                        executable_values[symbol] = market_value
                    else:
                        executable_values[symbol] = executable_usdt

        except APIError as error:
            last_known = float(
                positions[symbol].get("last_known_price", 0) or 0
            )

            if balance > 0:
                print(
                    f"[{symbol}] Held-asset valuation failed: {error}"
                )

            if last_known > 0:
                account_value_prices[symbol] = last_known

                if balance > 0:
                    executable_values[symbol] = balance * last_known

                print(
                    f"[{symbol}] Using last-known price "
                    "for fallback valuation."
                )
            else:
                print(f"[{symbol}] Quote failed; skipping: {error}")

    portfolio.save_positions(positions)

    # Value held assets that are NOT in the tradable universe (e.g. ETH and
    # BTC after they fell out of the cost-ranked universe). The loop above
    # only iterates active_symbols, so a coin you hold but no longer trade
    # would otherwise be dropped from account_value entirely -- which
    # understated the account (~$81 read as ~$68) and tripped a false
    # STOP_DAILY. This pass catches those holdings and values them honestly.
    for code, raw_balance in balances_all.items():
        code = str(code).upper().strip()
        held_balance = float(raw_balance or 0.0)

        if code in STABLE_OR_CASH or held_balance <= 0:
            continue

        if code in executable_values:
            continue  # already valued in the main loop

        try:
            price_quote = api.get_quote(code, QUOTE, f"{DISCOVERY_QUOTE_USD:.2f}")
            market_price = float(price_quote.get("visible_price") or 0)
            market_value = held_balance * market_price

            sell_quote = api.get_quote(QUOTE, code, f"{held_balance:.12f}")
            executable_usdt = float(sell_quote.get("buy_currency_amount") or 0)

            if executable_usdt > 0 and not (
                market_value > 0 and executable_usdt > market_value * 2
            ):
                value = executable_usdt      # real quote, not the dust floor
            else:
                value = market_value         # sub-minimum dust / floored quote

            if market_price > 0:
                account_value_prices[code] = market_price

            if value >= 0.01:                # ignore true sub-cent dust
                executable_values[code] = value

            print(f"[{code}] Off-universe holding valued at {value:.2f} USDT")

        except APIError as error:
            last_known = float(
                positions.get(code, {}).get("last_known_price", 0) or 0
            )
            if last_known > 0:
                executable_values[code] = held_balance * last_known
                account_value_prices[code] = last_known
                print(f"[{code}] Off-universe holding valued at last-known price")
            else:
                print(f"[{code}] Off-universe holding could not be valued: {error}")

    for symbol in active_symbols:
        # Inert, unsellable holdings must never be reconciled into a position,
        # or the "state FLAT but balance exists" check marks them UNKNOWN LONG
        # and jams the entry slot forever.
        if symbol in IGNORE_HELD_SYMBOLS:
            positions[symbol] = portfolio.flat_position()
            continue

        balance_value_usd = float(
            executable_values.get(
                symbol,
                balances.get(symbol, 0.0)
                * account_value_prices.get(symbol, 0.0),
            )
        )

        positions[symbol] = portfolio.reconcile_symbol_position(
            symbol,
            positions[symbol],
            balance_value_usd >= DUST_VALUE_USD,
        )

    portfolio.save_positions(positions)

    # Ensure every meaningful held asset was valued before risk calculations.
    missing_valuations = []

    for symbol, balance in balances_all.items():
        symbol = str(symbol).upper().strip()
        balance = float(balance or 0)

        if symbol in STABLE_OR_CASH or balance <= 0:
            continue

        if symbol not in executable_values:
            fallback_value = (
                balance
                * float(account_value_prices.get(symbol, 0) or 0)
            )

            if fallback_value >= DUST_VALUE_USD:
                missing_valuations.append(symbol)

    if missing_valuations:
        raise RuntimeError(
            "Account valuation incomplete for held assets: "
            + ", ".join(sorted(missing_valuations))
        )

    account_value = usdt_available + sum(
        executable_values.values()
    )

    print("Held-asset executable values:")

    for symbol, value in sorted(executable_values.items()):
        print(
            f"  {symbol}: "
            f"balance={balances.get(symbol, 0):.12f} "
            f"value={value:.2f} USDT"
        )

    risk = risk_manager.check_risk(account_value)

    try:
        official_rolling_volume = get_official_volume(api, "DAY")
        official_weekly_volume = get_official_volume(api, "WEEK")
    except Exception as error:
        print(f"Official volume fetch failed: {error}")
        official_rolling_volume = risk.get("daily_volume", 0)
        official_weekly_volume = risk.get("weekly_volume", 0)

    print(f"USDT available: {usdt_available:.2f}")
    print(f"Account value: {account_value:.2f}")
    print(f"Risk mode: {risk.get('risk_mode')} | size multiplier: {risk.get('trade_size_multiplier')}")
    print(f"Daily loss %: {risk['daily_loss_pct']:.2f}")
    print(f"Weekly loss %: {risk['weekly_loss_pct']:.2f}")
    print(f"Allowed to buy: {risk['allowed_to_buy']} {risk.get('block_reason', '')}")

    any_fill_this_cycle = False
    cycle_rows = []
    flattened_this_cycle = set()

    # Pass 1: flatten unknown positions.
    for symbol in active_symbols:
        if symbol in IGNORE_HELD_SYMBOLS:
            continue

        if symbol not in live_prices:
            continue

        if positions[symbol].get("unknown_position"):
            try:
                status, notional_usd = execute_sell(api, symbol, balances[symbol])
                action, note = "SELL", "reconciliation flatten: unknown balance"
            except APIError as error:
                status, action, note = "?", "SELL", f"reconciliation flatten failed: {error}"

            if status == "F":
                any_fill_this_cycle = True
                risk_manager.record_filled_trade(notional_usd, account_value)
                positions[symbol] = portfolio.flat_position()
                flattened_this_cycle.add(symbol)

            cycle_rows.append((symbol, live_prices[symbol], balances[symbol], action, status, note))

    portfolio.save_positions(positions)

    # Pass 2: manage exits for every held symbol.
    for symbol in active_symbols:
        if symbol not in live_prices:
            continue

        if positions[symbol].get("position") != "LONG" or positions[symbol].get("unknown_position"):
            continue

        try:
            scanner_exit = bool(scan_cache.get(symbol, {}).get("exit_now", False))

            if scanner_exit:
                decision = strategy.Decision(
                    "SELL",
                    live_prices[symbol],
                    note="scanner exit: market quality weakened",
                )
            else:
                days = strategy.WARMUP // 24 + 3
                df = feed.recent_bars(symbol, days=days)

                if len(df) < strategy.WARMUP:
                    cycle_rows.append((
                        symbol,
                        live_prices[symbol],
                        balances[symbol],
                        "HOLD",
                        "",
                        "insufficient warmup, cannot evaluate exit",
                    ))
                    continue

                decision = strategy.decide(
                    df,
                    positions[symbol],
                    live_price=live_prices[symbol],
                    strategy_state=strategy_states[symbol],
                )

            if decision.state_updates:
                positions[symbol].update(decision.state_updates)

            status, note = "", decision.note

            if decision.action == "SELL":
                entry_price = float(positions[symbol].get("entry_price") or 0)

                status, notional_usd = execute_sell(api, symbol, balances[symbol])

                if status == "F":
                    any_fill_this_cycle = True
                    risk_manager.record_filled_trade(notional_usd, account_value)
                    update_cooldown_after_exit(
                        strategy_states[symbol],
                        decision.note,
                        entry_price,
                        live_prices[symbol],
                    )
                    positions[symbol] = portfolio.flat_position()

            cycle_rows.append((symbol, live_prices[symbol], balances[symbol], decision.action, status, note))

        except APIError as error:
            cycle_rows.append((
                symbol,
                live_prices[symbol],
                balances[symbol],
                "HOLD",
                "?",
                f"exit check failed: {error}",
            ))

    portfolio.save_positions(positions)
    portfolio.save_strategy_states(strategy_states)

    # Pass 3: new entries only from Top 5 scanner-approved symbols.
    open_count = sum(
        1
        for s in active_symbols
        if positions[s].get("position") == "LONG"
    )

    slots_available = max(0, MAX_CONCURRENT_POSITIONS - open_count)

    candidates = []

    if slots_available > 0 and risk["allowed_to_buy"] and not btc_weak:
        for symbol in top_symbols:
            if symbol not in active_symbols:
                continue

            if symbol not in live_prices:
                continue

            if positions[symbol].get("position") != "FLAT":
                continue

            if symbol in flattened_this_cycle:
                continue

            cached = scan_cache.get(symbol, {})

            if not cached.get("tradable", False):
                continue

            try:
                days = strategy.WARMUP // 24 + 3
                df = feed.recent_bars(symbol, days=days)

                if len(df) < strategy.WARMUP:
                    cycle_rows.append((
                        symbol,
                        live_prices[symbol],
                        balances[symbol],
                        "HOLD",
                        "",
                        "insufficient warmup, skipping entry scan",
                    ))
                    continue

                decision = strategy.decide(
                    df,
                    positions[symbol],
                    live_price=live_prices[symbol],
                    strategy_state=strategy_states[symbol],
                )

                if decision.action == "BUY":
                    combined_score = float(decision.score) + float(cached.get("score", 0))
                    candidates.append((symbol, decision, combined_score))
                else:
                    cycle_rows.append((
                        symbol,
                        live_prices[symbol],
                        balances[symbol],
                        decision.action,
                        "",
                        decision.note,
                    ))

            except APIError as error:
                cycle_rows.append((
                    symbol,
                    live_prices[symbol],
                    balances[symbol],
                    "HOLD",
                    "?",
                    f"entry scan failed: {error}",
                ))

        candidates.sort(key=lambda item: item[2], reverse=True)

        chosen = candidates[: min(slots_available, MAX_NEW_ENTRIES_PER_CYCLE)]

        skipped = candidates[len(chosen):]

        for symbol, decision, combined_score in skipped:
            note = (
                f"BUY signal skipped: below chosen cutoff "
                f"(combined_score={combined_score:.1f})"
            )
            cycle_rows.append((symbol, live_prices[symbol], balances[symbol], "HOLD", "", note))

        for symbol, decision, combined_score in chosen:
            try:
                fresh_balances = (
                    api.get_balances()
                    if hasattr(api, "get_balances")
                    else {QUOTE: api.get_available(QUOTE)}
                )

                fresh_usdt = float(fresh_balances.get(QUOTE, 0.0))

                status, notional_usd = execute_buy(api, symbol, fresh_usdt, risk)

                if status == "F":
                    any_fill_this_cycle = True
                    risk_manager.record_filled_trade(notional_usd, account_value)

                    positions[symbol] = {
                        "position": "LONG",
                        "entry_price": live_prices[symbol],
                        "tp_price": decision.tp_price,
                        "sl_price": decision.sl_price,
                        "highest_price": live_prices[symbol],
                        "entry_time": datetime.now(timezone.utc).isoformat(),
                        "unknown_position": False,
                        "last_known_price": live_prices[symbol],
                    }

                cycle_rows.append((
                    symbol,
                    live_prices[symbol],
                    balances[symbol],
                    "BUY",
                    status,
                    f"{decision.note} | combined_score={combined_score:.1f} | top5_entry=True",
                ))

            except APIError as error:
                cycle_rows.append((
                    symbol,
                    live_prices[symbol],
                    balances[symbol],
                    "BUY",
                    "?",
                    f"buy failed: {error}",
                ))

        portfolio.save_positions(positions)

    elif slots_available == 0:
        print(f"All {MAX_CONCURRENT_POSITIONS} position slots full. Skipping entries.")
    elif btc_weak:
        print("BTC-weak guard blocked new entries.")
    else:
        print(f"Risk manager blocked entries: {risk.get('block_reason', '')}")

    if any_fill_this_cycle:
        try:
            official_rolling_volume = get_official_volume(api, "DAY")
            official_weekly_volume = get_official_volume(api, "WEEK")
        except Exception:
            pass

    for row in cycle_rows:
        symbol, price, balance, action, status, note = row

        log_cycle_row(
            symbol,
            price,
            balance,
            account_value,
            risk["daily_loss_pct"],
            risk["weekly_loss_pct"],
            official_rolling_volume,
            official_weekly_volume,
            action,
            status,
            note,
        )


def run_forever():
    print("ANDX Dynamic Swing Bot started.")
    print("Press Ctrl + C to stop.")

    api = build_client()
    active_symbols = discover_symbols(api)
    scan_cache = load_scan_cache()

    while True:
        try:
            print("=" * 60)
            print(f"Starting cycle at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
            print(f"Universe: {len(active_symbols)} symbols")

            run_once(api, active_symbols, scan_cache)

        except KeyboardInterrupt:
            print("Bot stopped by user.")
            break

        except APIError as error:
            print(f"ANDX error: {error}")

        except Exception as error:
            print(f"Unexpected error: {error}")

        print(f"Sleeping for {RUN_EVERY_SECONDS / 60:.0f} minutes...\n")
        time.sleep(RUN_EVERY_SECONDS)


if __name__ == "__main__":
    run_forever()