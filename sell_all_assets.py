"""Sell all available non-USDT assets into USDT on ANDX.

IMPORTANT:
1. Stop main.py before running this script.
2. The script shows a preview before placing orders.
3. You must type SELL ALL ASSETS exactly to confirm.
4. Tiny balances that cannot produce at least MIN_USDT_RECEIVED are skipped.

Run:
    python sell_all_assets.py
"""

import json
import os
import time
from pathlib import Path

from dotenv import load_dotenv

from andx_api import ANDX, APIError


HERE = Path(__file__).resolve().parent
load_dotenv(HERE / ".env")

QUOTE_CURRENCY = "USDT"

# Avoid trying to sell stablecoins or cash-like currencies.
EXCLUDED_CURRENCIES = {
    "USDT",
    "USD",
    "USDC",
    "DAI",
    "PYUSD",
    "USDS",
    "USD1",
    "EURC",
    "GUSD",
}

# ANDX minimum order is generally around $5.
# Increase this if the exchange rejects small conversions.
MIN_USDT_RECEIVED = 5.00

# Sell slightly less than the reported available balance to prevent
# precision/rounding errors.
SELL_BUFFER_RATIO = 0.00001

MAX_ORDER_ATTEMPTS = 2
STATUS_CHECK_TRIES = 15
STATUS_CHECK_SECONDS = 1

POSITIONS_FILE = HERE / "positions.json"


def build_client():
    required = {
        "ANDX_USER_NAME": os.environ.get("ANDX_USER_NAME", "").strip(),
        "ANDX_TOKEN": os.environ.get("ANDX_TOKEN", "").strip(),
        "ANDX_API_KEY": os.environ.get("ANDX_API_KEY", "").strip(),
        "ANDX_API_SECRET": os.environ.get("ANDX_API_SECRET", "").strip(),
        "ANDX_PASSPHRASE": os.environ.get("ANDX_PASSPHRASE", "").strip(),
    }

    missing = [
        key
        for key, value in required.items()
        if not value
    ]

    if missing:
        raise RuntimeError(
            "Missing required .env values: " + ", ".join(missing)
        )

    return ANDX(
        required["ANDX_USER_NAME"],
        required["ANDX_TOKEN"],
        required["ANDX_API_KEY"],
        required["ANDX_API_SECRET"],
        required["ANDX_PASSPHRASE"],
    )


def confirm_status(api, order_number):
    """Wait until the order is filled, cancelled, or rejected."""
    status = "?"

    for _ in range(STATUS_CHECK_TRIES):
        try:
            status = api.get_order_status(order_number)
        except APIError as error:
            print(f"  Status check failed temporarily: {error}")
            status = "?"

        if status in {"F", "C", "R"}:
            return status

        time.sleep(STATUS_CHECK_SECONDS)

    return status


def get_sell_quote(api, symbol, available_balance):
    """Get a USDT quote for nearly all available units of a symbol."""
    amount_to_sell = available_balance * (1 - SELL_BUFFER_RATIO)

    if amount_to_sell <= 0:
        return None

    quote = api.get_quote(
        QUOTE_CURRENCY,
        symbol,
        f"{amount_to_sell:.12f}",
    )

    estimated_usdt = float(
        quote.get("buy_currency_amount") or 0
    )

    return {
        "symbol": symbol,
        "available_balance": available_balance,
        "amount_to_sell": amount_to_sell,
        "estimated_usdt": estimated_usdt,
        "quote": quote,
    }


def place_sell(api, item):
    """Place one sell order using a fresh quote."""
    symbol = item["symbol"]
    amount_to_sell = item["amount_to_sell"]

    last_status = "?"

    for attempt in range(1, MAX_ORDER_ATTEMPTS + 1):
        print(
            f"[{symbol}] SELL attempt "
            f"{attempt}/{MAX_ORDER_ATTEMPTS}"
        )

        # Always refresh the quote immediately before placing the order.
        quote = api.get_quote(
            QUOTE_CURRENCY,
            symbol,
            f"{amount_to_sell:.12f}",
        )

        estimated_usdt = float(
            quote.get("buy_currency_amount") or 0
        )

        if estimated_usdt < MIN_USDT_RECEIVED:
            print(
                f"[{symbol}] Skipped: refreshed quote returns only "
                f"{estimated_usdt:.2f} USDT."
            )
            return "SKIPPED", 0.0

        order = api.place_instant_order(
            QUOTE_CURRENCY,
            symbol,
            quote["sell_currency_amount"],
            quote["buy_currency_amount"],
            quote["visible_price"],
        )

        order_number = order["order_number"]

        print(
            f"[{symbol}] Order placed: {order_number} | "
            f"estimated return: {estimated_usdt:.2f} USDT"
        )

        last_status = confirm_status(api, order_number)

        print(
            f"[{symbol}] Order {order_number} status: "
            f"{last_status}"
        )

        if last_status == "F":
            return last_status, estimated_usdt

        if last_status in {"C", "R"}:
            break

    return last_status, 0.0


def reset_sold_positions(sold_symbols):
    """Mark successfully sold symbols as FLAT in positions.json."""
    if not sold_symbols or not POSITIONS_FILE.exists():
        return

    try:
        positions = json.loads(POSITIONS_FILE.read_text())
    except (json.JSONDecodeError, OSError) as error:
        print(
            f"Could not update positions.json automatically: {error}"
        )
        return

    for symbol in sold_symbols:
        positions[symbol] = {
            "position": "FLAT",
            "entry_price": 0,
            "tp_price": 0,
            "sl_price": 0,
            "highest_price": 0,
            "entry_time": "",
            "unknown_position": False,
            "last_known_price": 0,
        }

    POSITIONS_FILE.write_text(
        json.dumps(positions, indent=2)
    )

    print(
        "Updated positions.json for: "
        + ", ".join(sorted(sold_symbols))
    )


def main():
    print("=" * 70)
    print("ANDX SELL-ALL-ASSETS SCRIPT")
    print("=" * 70)
    print("Make sure main.py is stopped before continuing.\n")

    api = build_client()

    balances = api.get_balances()

    usdt_balance = float(
        balances.get(QUOTE_CURRENCY, 0) or 0
    )

    print(f"Current USDT balance: {usdt_balance:.2f}\n")

    candidates = []

    for raw_symbol, raw_balance in sorted(balances.items()):
        symbol = str(raw_symbol).upper().strip()

        try:
            available_balance = float(raw_balance or 0)
        except (TypeError, ValueError):
            continue

        if symbol in EXCLUDED_CURRENCIES:
            continue

        if available_balance <= 0:
            continue

        try:
            item = get_sell_quote(
                api,
                symbol,
                available_balance,
            )
        except Exception as error:
            print(
                f"[{symbol}] Could not get sell quote: {error}"
            )
            continue

        if not item:
            continue

        if item["estimated_usdt"] < MIN_USDT_RECEIVED:
            print(
                f"[{symbol}] Dust skipped: "
                f"balance={available_balance:.12f}, "
                f"estimated={item['estimated_usdt']:.2f} USDT"
            )
            continue

        candidates.append(item)

    if not candidates:
        print(
            "No non-USDT assets large enough to sell were found."
        )
        return

    print("\nAssets eligible to sell:")
    print("-" * 70)

    total_estimated = 0.0

    for item in candidates:
        total_estimated += item["estimated_usdt"]

        print(
            f"{item['symbol']:10s} "
            f"balance={item['available_balance']:.12f} | "
            f"sell={item['amount_to_sell']:.12f} | "
            f"estimated={item['estimated_usdt']:.2f} USDT"
        )

    print("-" * 70)
    print(
        f"Estimated total USDT received: "
        f"{total_estimated:.2f}"
    )
    print(
        f"Estimated final USDT balance: "
        f"{usdt_balance + total_estimated:.2f}"
    )

    print(
        "\nThis will place REAL market sell orders."
    )

    confirmation = input(
        'Type "SELL ALL ASSETS" to continue: '
    ).strip()

    if confirmation != "SELL ALL ASSETS":
        print("Cancelled. No orders were placed.")
        return

    sold_symbols = []
    failures = []

    print("\nStarting liquidation...\n")

    for item in candidates:
        symbol = item["symbol"]

        try:
            status, estimated_usdt = place_sell(
                api,
                item,
            )

            if status == "F":
                sold_symbols.append(symbol)
                print(
                    f"[{symbol}] SOLD successfully. "
                    f"Approx. {estimated_usdt:.2f} USDT\n"
                )
            else:
                failures.append((symbol, status))
                print(
                    f"[{symbol}] Not filled. "
                    f"Final status: {status}\n"
                )

        except Exception as error:
            failures.append((symbol, str(error)))

            print(
                f"[{symbol}] SELL FAILED: {error}\n"
            )

    reset_sold_positions(sold_symbols)

    print("=" * 70)
    print("LIQUIDATION SUMMARY")
    print("=" * 70)

    print(
        "Successfully sold: "
        + (
            ", ".join(sorted(sold_symbols))
            if sold_symbols
            else "None"
        )
    )

    if failures:
        print("\nFailed or skipped:")

        for symbol, reason in failures:
            print(f"  {symbol}: {reason}")

    try:
        final_balances = api.get_balances()

        print(
            f"\nFinal available USDT: "
            f"{float(final_balances.get('USDT', 0) or 0):.2f}"
        )

        remaining = {
            symbol: amount
            for symbol, amount in final_balances.items()
            if symbol not in EXCLUDED_CURRENCIES
            and float(amount or 0) > 0
        }

        if remaining:
            print("\nRemaining non-USDT balances:")

            for symbol, amount in sorted(remaining.items()):
                print(
                    f"  {symbol}: {float(amount):.12f}"
                )
        else:
            print(
                "\nNo remaining non-USDT balances detected."
            )

    except Exception as error:
        print(
            f"\nCould not fetch final balances: {error}"
        )


if __name__ == "__main__":
    main()