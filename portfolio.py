"""Per-symbol position and cooldown state for the multi-asset bot.

Sample-5 tracked one BTC position in state.json and one cooldown in
strategy_state.json. Sample-6 needs the same information per symbol, so
both files become dicts keyed by symbol, e.g.:

    positions.json:
        {
          "BTC": {"position": "FLAT", "entry_price": 0, ...},
          "ETH": {"position": "LONG", "entry_price": 3450.2, ...},
          ...
        }

    strategy_state.json:
        {
          "BTC": {"cooldown_until": "", "last_exit_reason": "", ...},
          "ETH": {...},
          ...
        }
"""

import json
from pathlib import Path

HERE = Path(__file__).parent
POSITIONS_FILE = HERE / "positions.json"
STRATEGY_STATE_FILE = HERE / "strategy_state.json"


def flat_position():
    """Return a fresh no-position state for one symbol."""
    return {
        "position": "FLAT",
        "entry_price": 0,
        "tp_price": 0,
        "sl_price": 0,
        "highest_price": 0,
        "entry_time": "",
        "unknown_position": False,
        "last_known_price": 0,
    }


def default_symbol_strategy_state():
    """Return a fresh cooldown state for one symbol."""
    return {
        "cooldown_until": "",
        "last_exit_reason": "",
        "last_exit_time": "",
    }


def _normalize_position(position):
    """Fill in any missing fields on a loaded position dict."""
    position.setdefault("entry_price", 0)
    position.setdefault("tp_price", 0)
    position.setdefault("sl_price", 0)
    position.setdefault("highest_price", position.get("entry_price", 0))
    position.setdefault("entry_time", "")
    position.setdefault("unknown_position", False)
    position.setdefault("position", "FLAT")
    position.setdefault("last_known_price", 0)
    return position


def _normalize_strategy_state(state):
    """Fill in any missing fields on a loaded strategy state dict."""
    state.setdefault("cooldown_until", "")
    state.setdefault("last_exit_reason", "")
    state.setdefault("last_exit_time", "")
    return state


def load_positions(symbols):
    """Load positions.json, ensuring every symbol has an entry."""
    if POSITIONS_FILE.exists():
        positions = json.loads(POSITIONS_FILE.read_text())
    else:
        positions = {}

    for symbol in symbols:
        positions[symbol] = _normalize_position(positions.get(symbol, flat_position()))

    return positions


def save_positions(positions):
    """Save positions.json."""
    POSITIONS_FILE.write_text(json.dumps(positions, indent=2))


def load_strategy_states(symbols):
    """Load strategy_state.json, ensuring every symbol has an entry."""
    if STRATEGY_STATE_FILE.exists():
        states = json.loads(STRATEGY_STATE_FILE.read_text())
    else:
        states = {}

    for symbol in symbols:
        states[symbol] = _normalize_strategy_state(
            states.get(symbol, default_symbol_strategy_state())
        )

    return states


def save_strategy_states(states):
    """Save strategy_state.json."""
    STRATEGY_STATE_FILE.write_text(json.dumps(states, indent=2))


def reconcile_symbol_position(symbol, position, has_balance):
    """Compare one symbol's local state with its real ANDX balance.

    `has_balance` is a precomputed bool (caller decides what counts as
    "dust" -- typically balance * live_price < some small USD amount,
    since a fixed coin-amount threshold doesn't work across assets with
    very different unit prices, e.g. BTC vs DOGE).

    Returns (possibly updated) position dict. Caller is responsible for
    persisting the full positions.json after calling this for each symbol.
    """
    if position.get("position") == "FLAT" and has_balance:
        print(f"WARNING [{symbol}]: state says FLAT, but ANDX shows a balance.")
        print(f"[{symbol}] Marking position as UNKNOWN LONG and preparing safety flatten.")

        return {
            "position": "LONG",
            "entry_price": 0,
            "tp_price": 0,
            "sl_price": 0,
            "highest_price": 0,
            "entry_time": "",
            "unknown_position": True,
            "last_known_price": 0,
        }

    if position.get("position") == "LONG" and not has_balance:
        print(f"WARNING [{symbol}]: state says LONG, but ANDX shows no meaningful balance.")
        print(f"[{symbol}] Resetting position to FLAT.")

        return flat_position()

    return position