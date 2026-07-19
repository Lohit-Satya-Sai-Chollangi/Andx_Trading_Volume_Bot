# ANDX Momentum Trading Bot — Volume Mode

Competition-final configuration of the ANDX trading bot, tuned for the last
session where the scoring metric was **total trading volume** on
exchange-provided capital (not profit).

This is the same bot as the selective/original version, with the objective
deliberately shifted from trade *quality* to trade *count*. The single-line
revert to profit-oriented behavior is `use_trend_entry: False` in
`strategy.py`.

## What differs from the selective version

**A third entry path (`strategy.py`).** Pullback entries need a dip to the
EMA; breakout entries need a fresh high. A steadily-grinding uptrend offers
neither, so the bot would sit idle for hours in exactly the markets it most
wanted to trade. The trend-participation path buys any scanner-approved
uptrend directly:

```python
trend_entry = (use_trend_entry and uptrend
               and 50 <= rsi <= 76 and regime_ok)
```

It is scored *below* pullback and breakout so genuine setups still win the
ranking when they exist.

**Widened gates and forced turnover:**

| Setting | Selective | Volume mode |
|---|---|---|
| Trade size | $80 (1 position) | $80 (1 position) |
| Cycle interval | 300s | 120s |
| Entry cost ceiling | 1.0% | 1.5% |
| Candidate list | Top 5 | Top 15 |
| Scanner score gate | 64 | 58 |
| Volume gate | 35 | 25 |
| ADX minimum | 20 | 15 |
| Soft / hard max hold | 24h / 48h | 60min / 120min |
| Stop-loss cooldown | 120min | 15min |
| Account cooldown | 300s | 60s |

**Take-profit (3.5%) and stop-loss (2%) are unchanged** — shrinking them to
force faster exits is the scalping trap that hands the fixed ~$0.58 toll a
larger share of each trade.

## Why volume ≠ profit here

Four backtests established that the strategy's average winning trade returned
~0.41% while the round-trip spread cost was ~0.9%. Trades were
negative-expectancy at entry. Volume mode therefore does not chase profit —
it maximizes volume while the risk manager keeps the account clear of the
exchange's suspension/disqualification thresholds. On provided capital with
volume-only scoring, the account's decline is the fuel.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env      # fill in real ANDX credentials (never committed)
python main.py            # live trading (volume mode)
python backtest_engine.py --days 60 --symbols LINK ETH SOL
```

Full architecture and risk-control documentation matches the selective
version; see that repository's README for the module-by-module breakdown.

## Verifying the bot runs

No live trading or credentials required for either check:

```bash
pip install -r requirements.txt

# 1. Dry-run integration test (fake orders in a sandbox, no real trades):
python test_dry_run.py          # expect: "ALL 5 TESTS PASSED"

# 2. Strategy backtest against real historical data:
python backtest_engine.py --days 60 --symbols LINK ETH SOL
```

To run live, copy `.env.example` to `.env`, fill in ANDX credentials, then
`python main.py`.
