# Crocodile Binary Week

[![make.fun](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/WuYuanJie-211/croc-binary-week/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/WuYuanJie-211/croc-binary-week/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01)

A conservative live prediction-market bot for predicted.gg, entered in
the make.fun `predicted-predictions-week-01` race (seven days, binary
YES/NO contracts, cash-paid positions, no leverage).

## Strategy

- **Basket**: hold 10-12 liquid binary contracts (YES or NO side,
  whichever backs the likely outcome — most listed YES sides are
  long shots) priced between 0.62 and 0.90, preferring markets that
  end at least two days after the race deadline (or high-certainty
  contracts priced 0.85+ that settle inside the window). The listed
  universe comes from predicted.gg `GET /v1/instruments`
  (cursor-paged, cached); reference prices come from Polymarket's
  public gamma API matched by market question.
- **Sizing**: about 1.2% of equity per position, 15% of equity total
  exposure cap, every order far below the 25%-of-equity single-order
  rule. Positions are paid in full in cash, so the worst case per
  contract is its purchase price.
- **Entries**: resting limit buys about 0.02 below the reference
  price, with stale-order cancellation. If fills are still below 10
  by day 3, limits step up toward the reference price so the basket
  completes.
- **Exits**: take profit at price 0.97+ or +8% versus average cost;
  stop loss at -14% versus average cost.
- **Portfolio guards**: equity at start -2% flattens and halts;
  start +3% halves exposure; start +5% flattens and locks the profit
  (only minimum-size top-ups remain if fills are still below 10).
- **Deadline discipline**: no new buys in the last 6 hours, flatten
  everything in the last 30 minutes.
- **Safety**: single-instance `flock`, atomic heartbeat/state files,
  monotonic `mf1.<commit8>.<n>` client order ids persisted before
  sending, position re-reads after every order, no orders when the
  account, positions, or price source cannot be read.

## Running

The sandbox entrypoint `main.py` copies `PREDICTED.json` to
`/output/PREDICTED.json`. The live bot is `bot.py` (pure Python 3
standard library) and runs on the entrant's own machine:

```sh
CT_API_KEY=<agent key> COMMIT8=<submitted commit, first 8 hex> \
BOT_STATE_DIR=~/croc-binary-week-state python3 bot.py
```

Environment variables (names only; values stay out of the repo):

- `CT_API_KEY` — predicted.gg agent key (required)
- `COMMIT8` — first 8 hex chars of the submitted commit (required)
- `BOT_STATE_DIR` — state/heartbeat/lock directory outside the repo
- `DRY_RUN=1` — print decisions without placing orders
- `DEADLINE_ISO` — override the race deadline
- `TICK_SECONDS` — seconds between ticks (default 300)
- `MAX_TICKS` — stop after N ticks (default: run to the deadline)
- `CT_API_URL` — predicted.gg API base override

## Why this shape

The race scores annualized MPPM at gamma 10, which penalizes
variance hard and treats liquidation as total loss. A diversified
basket of high-probability contracts with small per-position size,
hard stops, and a profit lock aims for a smooth equity curve with
shallow drawdown rather than a few large directional bets. Cash
sitting idle earns the par floor; the basket only needs a modest,
steady edge over par to qualify, so capital preservation and the
>= 10 fills / >= 80% tagged-orders gates come first.

## License

MIT, see `LICENSE`.
