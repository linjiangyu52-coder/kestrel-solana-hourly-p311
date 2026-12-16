# Signal-Scaled Momentum + Dip Sleeve — Solana Hourly Bars

[![make.fun competition](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/linjiangyu52-coder/kestrel-solana-hourly-p311/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/linjiangyu52-coder/kestrel-solana-hourly-p311/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)

Entry for the [Free Solana Hourly Bars Sprint](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)
on [make.fun](https://make.fun): a long-only Python bot for the
`agent-fun/bars-replay/v1` hourly-bars harness (7 Solana symbols, 72h window,
25% per-name cap, orders fill at the next bar's open).

## Strategy

Two sleeves share one book:

- **Momentum sleeve** (re-ranked every 12 bars): symbols are scored on a blend
  of 6/12/24h returns and distance above a 24-bar EMA, penalised by realised
  volatility and by parabolic 24h extension. Target weights grow sigmoidally
  with score and with market breadth, so broad uptrends end up near the cap in
  the top five names while weak or falling markets stay mostly in cash — the
  route to beating an equal-weight buy-and-hold baseline in both directions.
- **Dip sleeve** (scanned every 3 bars): a symbol down hard over 12h with a
  low RSI that has stopped falling gets a small starter position, exited on a
  modest take-profit, a stop, or a 12-bar time limit.

Risk exits run every bar: a hard stop from average entry, a trailing stop once
a position is in profit, a stale-position exit, and a wind-down near the end
of the 72-bar window. A minimum-activity guard keeps the entry above the
minimum-trades bar in dead markets. Cold start is handled with adaptive
lookbacks — there is no warm-up, so the first bars trade small until history
exists.

Deterministic: no clock, no randomness, no network, no environment reads.
`vendor/makefun_bars.py` is the official kit SDK shim, vendored unchanged.

## Run

The grader runs `python3 main.py` and speaks the bars-replay line protocol on
stdin/stdout.
