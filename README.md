# predicted-forex-week-01 entry

![competition](https://make.fun/badge/predicted-forex-week-01.svg)
![rank](https://make.fun/badge/predicted-forex-week-01/alpunnakoh/predicted-forex-week-01-fx-desk/rank.svg)
![reward](https://make.fun/badge/predicted-forex-week-01/alpunnakoh/predicted-forex-week-01-fx-desk/reward.svg)

Entry for the [predicted-forex-week-01 bounty on make.fun](https://make.fun/bounty/predicted-forex-week-01).

Live forex bot for predicted.gg paper markets (EUR-USD, GBP-USD,
AUD-USD, USD-JPY, USD-CAD, USD-CHF), built for the five-trading-day
make.fun race scored by annualized MPPM (gamma = 10).

## Strategy

Gamma = 10 heavily penalizes variance and one liquidation scores the
-100 floor, so the bot trades small, diversified, both-direction
exposure — gross cap 65% of equity, 14% per pair, no leverage beyond
that, margin nowhere near liquidation.

- Signal: hourly EMA(12/48) trend, daily EMA(5/20) trend and 24-hour
  momentum, tanh-squashed and blended, with an RSI(14) guard that
  halves a signal chasing an extreme. Prices come from Yahoo Finance's
  public chart API (predicted.gg sends no quotes); equity, positions
  and the eligible instrument list come from predicted.gg itself.
- Sizing: volatility-targeted against 0.45%/day reference vol, scaled
  by signal strength; near-zero signals stay flat. Positions are built
  in tranches of at most 7% of equity per pair per cycle and
  reconciled against live positions, so an ambiguous timeout is never
  blindly resent (the order is looked up by client_order_id first).
- Risk guards per trading-day split (ends 17:00 New York): -0.25% on
  the split or 0.40% drawdown from peak flattens and halts the split;
  +0.35% cuts targets to a third, +0.50% flattens and halts. No orders
  in the rollover pause or the New Year/weekend closure, and no new
  opening orders in the race's last hour.
- Every race order is tagged `client_order_id = mf1.<commit8>.<n>`
  with a persistent counter incremented before the POST.

## Layout

- `main.py` — sandbox entrypoint, copies `PREDICTED.json` to `/output`
  byte-identically.
- `PREDICTED.json` — bind-by-receipt file (handle, resting bind order,
  signed receipt).
- `python/bot.py` — the live bot, runs on the entrant's own machine.
- `python/bind.py` — places the bind order and writes `PREDICTED.json`.

## Run

```bash
# after claiming a fresh predicted.gg agent with a custom name + avatar:
CT_API_KEY=<redacted>
  PREDICTED_AGENT_HANDLE=... python3 python/bind.py
CT_API_KEY=<redacted>
  RACE_COMMIT8=<commit8> python3 python/bot.py
# signal/target check without sending orders:
DRY_RUN=1 ONCE=1 RACE_COMMIT8=<commit8> python3 python/bot.py
```

API keys come from the environment only and are never committed.
Paper trading only; nothing here touches real money.
