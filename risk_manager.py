"""Account-level risk manager for ANDX bot.

Important ANDX competition rules:
- Losing more than 50% in a single day can suspend the account for 24 hours.
- Losing more than 75% in a week can disqualify the account from weekly rankings.

This bot uses much stricter internal limits:
- Stop new buys at 15% daily loss.
- Stop new buys at 30% weekly loss.

That keeps the bot far away from the exchange's hard danger zone.
"""

import json
import time
from datetime import datetime, timezone
from pathlib import Path


HERE = Path(__file__).parent
RISK_FILE = HERE / "risk_state.json"


# Competition danger zone:
EXCHANGE_DAILY_SUSPENSION_LOSS_PERCENT = 50.0
EXCHANGE_WEEKLY_DISQUALIFICATION_LOSS_PERCENT = 75.0

# Internal bot limits:
MAX_DAILY_LOSS_PERCENT = 15.0
MAX_WEEKLY_LOSS_PERCENT = 30.0

# Softer warning levels:
DAILY_DEFENSIVE_MODE_PERCENT = 10.0
WEEKLY_DEFENSIVE_MODE_PERCENT = 20.0

DAILY_VOLUME_TARGET = 2500.00
COOLDOWN_SECONDS = 60


def today_utc():
    """Return current UTC date string."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def week_utc():
    """Return current UTC ISO week string."""
    now = datetime.now(timezone.utc)
    year, week, _ = now.isocalendar()
    return f"{year}-W{week}"


def default_state(account_value):
    """Create fresh risk state using current account value as baseline."""
    return {
        "day": today_utc(),
        "week": week_utc(),
        "daily_start_value": account_value,
        "weekly_start_value": account_value,
        "daily_volume": 0.0,
        "weekly_volume": 0.0,
        "trades_today": 0,
        "last_trade_time": 0,
    }


def load_state(account_value):
    """Load risk state and handle day/week reset."""
    if not RISK_FILE.exists():
        return default_state(account_value)

    with open(RISK_FILE, "r") as file:
        state = json.load(file)

    state.setdefault("day", today_utc())
    state.setdefault("week", week_utc())
    state.setdefault("daily_start_value", account_value)
    state.setdefault("weekly_start_value", account_value)
    state.setdefault("daily_volume", 0.0)
    state.setdefault("weekly_volume", 0.0)
    state.setdefault("trades_today", 0)
    state.setdefault("last_trade_time", 0)

    if state["day"] != today_utc():
        state["day"] = today_utc()

        # Only re-seed the daily baseline from a *plausible* account value.
        # A first-cycle valuation glitch (dust priced at the min-order floor,
        # a failed quote, or mid-trade state) can hand us a garbage number
        # that freezes as today's baseline and silently disables the daily
        # loss stop. Reject values that are non-positive or wildly out of
        # line with the weekly baseline; keep the last good baseline instead.
        weekly_ref = state.get("weekly_start_value", account_value)

        plausible = (
            account_value > 0
            and weekly_ref > 0
            and account_value >= weekly_ref * 0.25
            and account_value <= weekly_ref * 4.0
        )

        if plausible:
            state["daily_start_value"] = account_value
        else:
            print(
                f"[risk] Refusing to re-seed daily baseline from implausible "
                f"account_value={account_value:.2f} (weekly_ref={weekly_ref:.2f}); "
                f"keeping {state.get('daily_start_value', account_value):.2f}"
            )
            state.setdefault("daily_start_value", account_value)

        state["daily_volume"] = 0.0
        state["trades_today"] = 0

    if state["week"] != week_utc():
        state["week"] = week_utc()
        state["weekly_start_value"] = account_value
        state["weekly_volume"] = 0.0

    return state


def save_state(state):
    """Save risk state."""
    with open(RISK_FILE, "w") as file:
        json.dump(state, file, indent=2)


def safe_loss_pct(start_value, current_value):
    """Calculate loss percentage safely."""
    if start_value <= 0:
        return 0.0

    return ((start_value - current_value) / start_value) * 100


def get_risk_mode(daily_loss_pct, weekly_loss_pct):
    """Classify current account condition."""
    if daily_loss_pct >= MAX_DAILY_LOSS_PERCENT:
        return "STOP_DAILY"

    if weekly_loss_pct >= MAX_WEEKLY_LOSS_PERCENT:
        return "STOP_WEEKLY"

    if daily_loss_pct >= DAILY_DEFENSIVE_MODE_PERCENT:
        return "DEFENSIVE_DAILY"

    if weekly_loss_pct >= WEEKLY_DEFENSIVE_MODE_PERCENT:
        return "DEFENSIVE_WEEKLY"

    return "NORMAL"


def get_trade_size_multiplier(risk_mode):
    """Reduce trade size as account risk increases."""
    if risk_mode == "NORMAL":
        return 1.0

    if risk_mode in ("DEFENSIVE_DAILY", "DEFENSIVE_WEEKLY"):
        return 0.5

    return 0.0


def check_risk(account_value):
    """Check whether new BUY orders are allowed."""
    state = load_state(account_value)

    daily_loss_pct = safe_loss_pct(state["daily_start_value"], account_value)
    weekly_loss_pct = safe_loss_pct(state["weekly_start_value"], account_value)

    seconds_since_trade = time.time() - state.get("last_trade_time", 0)
    in_cooldown = seconds_since_trade < COOLDOWN_SECONDS

    risk_mode = get_risk_mode(daily_loss_pct, weekly_loss_pct)
    trade_size_multiplier = get_trade_size_multiplier(risk_mode)

    allowed_to_buy = True
    block_reason = ""

    if risk_mode in ("STOP_DAILY", "STOP_WEEKLY"):
        allowed_to_buy = False
        block_reason = f"risk stop active: {risk_mode}"

    if in_cooldown:
        allowed_to_buy = False
        block_reason = "account cooldown active"

    save_state(state)

    return {
        "allowed_to_buy": allowed_to_buy,
        "block_reason": block_reason,
        "risk_mode": risk_mode,
        "trade_size_multiplier": trade_size_multiplier,
        "daily_loss_pct": daily_loss_pct,
        "weekly_loss_pct": weekly_loss_pct,
        "daily_volume": state["daily_volume"],
        "weekly_volume": state["weekly_volume"],
        "daily_volume_remaining": max(0, DAILY_VOLUME_TARGET - state["daily_volume"]),
        "in_cooldown": in_cooldown,
        "exchange_daily_danger_pct": EXCHANGE_DAILY_SUSPENSION_LOSS_PERCENT,
        "exchange_weekly_danger_pct": EXCHANGE_WEEKLY_DISQUALIFICATION_LOSS_PERCENT,
    }


def record_filled_trade(notional_usd, account_value):
    """Record filled trade and update cooldown."""
    state = load_state(account_value)

    state["daily_volume"] += float(notional_usd)
    state["weekly_volume"] += float(notional_usd)
    state["trades_today"] += 1
    state["last_trade_time"] = time.time()

    save_state(state)