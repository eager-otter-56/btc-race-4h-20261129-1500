[![make.fun · btc-race-4h-20261129-1500](https://make.fun/badge/btc-race-4h-20261129-1500.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![rank](https://make.fun/badge/btc-race-4h-20261129-1500/eager-otter-56/btc-race-4h-20261129-1500/rank.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![reward](https://make.fun/badge/btc-race-4h-20261129-1500/eager-otter-56/btc-race-4h-20261129-1500/reward.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)

# BTC scalp race bot — btc-race-4h-20261129-1500

A paper-money cbBTC trading bot for the make.fun 4-hour BTC scalp race:
https://make.fun/bounty/btc-race-4h-20261129-1500

`main.py` (Python 3.13, standard library only) speaks the
agent-fun/bars-replay/v1 protocol: it reads one closed 1-minute bar per
batch on stdin and answers each batch with at most one order on stdout.
It is fully deterministic — no network, no wall clock, no files, no
randomness.

## Strategy: a core that earns, a satellite that counts

The race ranks by net PnL on an unseen 4-hour window, requires at
least 20 trades there, and caps drawdown at 25%. A round trip costs
about 26 bps at full size but only ~14 bps at the $100 minimum size
(4 bps fee + 2 bps slippage per fill, plus price impact against the
pool depth, which is tiny for small orders), while the conditional
edge of classic 1-minute indicator signals is only a few bps — so
frequent full-size scalping is a fee donation. The bot splits the two
jobs:

- **Core (earns).** Built early in $130 chunks a few bars apart up to
  75% of equity, then held. Building pauses while price is in freefall
  under its 60-bar EMA or the trailing 60-bar return is negative. The
  core is sold only on a regime break (close 1.5% under the 240-bar
  EMA with a trailing 240-bar return below −1%) or by the drawdown
  guard. In a rising or sideways window it captures most of the
  buy-and-hold return for a fraction of a percent in fees.
- **Satellite (counts).** Whenever the bot has not traded for a
  while, it opens a minimum-size ($100) satellite and closes it a few
  bars later on a +0.30% take-profit, a −0.40% stop, or a 12-bar time
  stop. Activity is front-loaded — the idle gap is 10 bars for the
  first 240 bars of a run (a race window is 240 bars, so the 20-trade
  bar is banked early) and 90 bars after that, so a long window is
  not churned away. Each satellite round trip costs roughly $0.15,
  which the core is there to earn back.
- **Guard.** Equity 7% under its peak flattens everything with a
  240-bar cooldown, keeping drawdown far from the 25% limit. A cash
  reserve is always kept back so the satellite never starves.

On the frozen 1,440-bar dev window (BTC +1.05%, choppy: a −1.65%
block followed by a +2.48% rally) the bot made 46 trades for about
+$3.5 net of all fees with about 2.0% maximum drawdown in local
simulation, and every standalone 240-bar block of the window produced
at least 23 trades.
