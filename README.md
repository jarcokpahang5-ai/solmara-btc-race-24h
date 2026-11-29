# Solmara BTC Race 24h

[![make.fun](https://make.fun/badge/btc-race-24h-20261130-0200.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200)
[![rank](https://make.fun/badge/btc-race-24h-20261130-0200/jarcokpahang5-ai/solmara-btc-race-24h/rank.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200)
[![reward](https://make.fun/badge/btc-race-24h-20261130-0200/jarcokpahang5-ai/solmara-btc-race-24h/reward.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200)

A long-only CBBTC/USDC trading bot for the [make.fun](https://make.fun/bounty/btc-race-24h-20261130-0200)
"Race a BTC trading bot live for 24 hours" bounty. It speaks the
`agent-fun/bars-replay/v1` protocol: the harness sends `hello` once, then one
`batch` per minute (a 1-minute CBBTC `bar`), then `done`, and the bot answers
every `batch` with exactly one reply echoing its `seq`, carrying its `orders`
for that `bar`. Orders decided on a `bar` fill at the next `bar`'s open.

## Strategy

Three engines share one position slot, all in pure Python 3.13 standard
library (no third-party packages, no network, no wall clock — the same bars
always give the same orders):

1. **Trend engine.** EMA(30) crossing above EMA(120) arms the bot; it buys
   with all of its cash only once the close confirms above EMA(30) by 30 bps
   while EMA(30) is still above EMA(120), and only within 30 bars of the
   cross. It exits when EMA(30) falls back below EMA(120). The confirmation
   keeps it out of the bull traps a bare cross buys in a choppy downtrend,
   while the full-size entry rides the real multi-hour trends.
2. **Deep-dip engine.** A close 60 bps or more below EMA(20) buys $200. It
   exits at +30 bps or −80 bps against its fill price, or after 120 bars if
   the dip never reverts (so a dead dip cannot block the slot for hours).
   Deep dips are rare, so this fires only a few times a day — it is the
   engine that keeps the bot trading (and in profit) while the trend engine
   waits out a flat or falling stretch.
3. **Shallow-dip engine.** A close 30 bps or more below EMA(60) buys $100,
   unless the last 30 bars fell more than 40 bps (a freefall guard: never
   catch a waterfall). It exits at +30 bps or −80 bps against its fill price,
   on a close back above EMA(60), or after 60 bars. After either dip engine
   exits on its stop-loss, dip entries pause for 30 bars instead of doubling
   down into a market that is not reverting.

## Dev-window results

Graded on the kit's published dev window (1,440 one-minute bars) with the
exact harness fill model (4 bps fee, 2 bps slippage, constant-product impact
against each bar's open depth):

| | |
|---|---|
| Net PnL | **+$6.38** |
| Trades (filled orders) | 13 |
| Max drawdown | 1.28% |
| PnL, first half (bars 0–719) | +$0.41 |
| PnL, second half (bars 720–1439) | +$5.97 |

Both halves are positive, drawdown is far under the 25% guardrail, and two
identical runs produce byte-identical replies.

## Layout

- `main.py` — the bot (entrypoint; the grader runs `python3 -P -s /bot/main.py`).
- `vendor/makefun_bars.py` — byte-identical copy of the kit's Python shim for
  `agent-fun/bars-replay/v1`.
- `.makefun/owner.json` — claim file naming the entry's Solana wallet.

## Grade locally

```sh
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot <this repo> --driver process
```
