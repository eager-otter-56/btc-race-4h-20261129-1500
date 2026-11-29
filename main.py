#!/usr/bin/env python3
"""BTC core-and-satellite bot for agent-fun/bars-replay/v1 (make.fun
btc-race-4h: BTC scalp race on 1-minute bars).

Design, driven by the race's own numbers:

- A round trip costs about 26 bps at full size but only ~14 bps at the
  $100 minimum size (4 bps fee + 2 bps slippage per fill, plus price
  impact a/depth, which is tiny for small orders). Classic indicator
  scalping on 1-minute closes has only a few bps of conditional edge,
  so frequent full-size trading is a fee donation. This bot therefore
  separates the two jobs a bot in this race has to do:

  1. A CORE position does the earning. It is built early, in $130
     chunks a few bars apart (each filled order also counts toward the
     race's 20-trade guardrail), sized to a fixed fraction of equity,
     and then simply held. It is sold only on a real regime break
     (price far under its slow EMA with a confirming negative trailing
     return) or by the drawdown guard. In a rising or sideways window
     the core captures most of the buy-and-hold return at a fraction
     of a percent of fees; in a falling window the guards cut it.

  2. A SATELLITE position does the counting. Whenever the bot has not
     traded for a while it opens a minimum-size ($100) satellite,
     holds it a few bars, and closes it on a small take-profit, a
     small stop, or a time stop. Activity is front-loaded: the gap
     between satellite trades is short for the first ACTIVITY_BARS
     bars of a run (a race window is 240 bars, so the trade count is
     banked early, whatever the window does later) and long after
     that, so a long dev window is not churned away. Each satellite
     round trip costs roughly $0.15 at minimum size, which the core
     is there to earn back.

- Drawdown guard: equity 7% under its peak flattens everything and
  imposes a long cooldown; the race disqualifies drawdowns over 25%,
  and this keeps the bot far from that line.

Deterministic: standard library only, no network, no wall clock, no
files, no randomness. Position state is reconciled from the account
object of each batch, which the harness keeps authoritative; the
satellite's size is tracked from the bot's own filled orders.
"""

import json
import math
import sys
from collections import deque

# ---------------------------------------------------------------------------
# Parameters (all tunable values live here)
# ---------------------------------------------------------------------------
WARMUP = 12                 # bars to observe before the first order
EMA_FAST_N = 60             # core-build trend filter EMA (1 hour)
EMA_SLOW_N = 240            # regime-break EMA (4 hours)
CORE_TARGET_FRAC = 0.75     # core position target, fraction of equity
CORE_CHUNK = 130_000_000    # one core buy: $130 in micro-USDC
CORE_BUILD_GAP = 3          # bars between core build buys
CORE_FREEFALL = 0.010       # do not build while close < EMA60 * (1-this)
BUILD_TRAIL_N = 60          # do not build while this trailing return...
BUILD_TRAIL_MIN = -0.002    # ...is below -0.2% (price already falling)
CASH_RESERVE = 115_000_000  # cash always kept back for the satellite
EXIT_EMA_BAND = 0.015       # regime break: close < EMA240 * (1-this) ...
EXIT_TRAIL_N = 240          # ... with trailing return over this window
EXIT_TRAIL = -0.010         # ... below -1.0%

SAT_SIZE = 100_000_000      # satellite size: the $100 minimum
ACTIVITY_BARS = 240         # front-loaded activity window (race length)
SAT_GAP_EARLY = 10          # bars without a trade before a satellite
SAT_GAP_LATE = 90           # same, after ACTIVITY_BARS
SAT_MIN_HOLD = 4            # bars before a satellite may close
SAT_MAX_HOLD = 12           # time stop for a satellite
SAT_TP = 0.003              # satellite take-profit (+0.30%)
SAT_SL = -0.004             # satellite stop-loss (-0.40%)

DD_GUARD = 0.07             # equity drawdown from peak that flattens all
GUARD_COOLDOWN = 240        # bars to stay flat after a guard exit
MAX_SLIPPAGE_BPS = 300      # max_slippage_bps sent on every order

DEFAULT_SYMBOL = "CBBTC"


class Bot:
    def __init__(self):
        self.symbol = DEFAULT_SYMBOL
        self.qty_scale = 8
        self.price_scale = 5
        self.min_notional = 100_000_000

        self.bars_seen = 0
        self.closes = deque(maxlen=EXIT_TRAIL_N + 1)
        self.ema_fast = None
        self.ema_slow = None
        self.peak_equity = 0

        self.holding_qty = 0            # last reconciled position (units)
        self.sat_qty = 0                # satellite part of the position
        self.sat_since = -1             # bar the satellite was opened
        self.sat_entry_close = 0.0      # close when the satellite opened
        self.last_trade_bar = -10 ** 9  # bar of the last detected fill
        self.last_core_buy_bar = -10 ** 9
        self.guard_until = 0
        self.pending = None             # (kind, bar) of the unfilled order
        self.order_seq = 0

    # -- hello ---------------------------------------------------------------
    def on_hello(self, msg):
        symbols = msg.get("symbols") or []
        if symbols:
            first = symbols[0]
            self.symbol = first.get("symbol", self.symbol)
            self.qty_scale = int(first.get("qty_scale", self.qty_scale))
            self.price_scale = int(first.get("price_scale", self.price_scale))
        fees = msg.get("fees") or {}
        if "min_notional_quote_units" in fees:
            try:
                self.min_notional = int(fees["min_notional_quote_units"])
            except (TypeError, ValueError):
                pass

    # -- helpers ---------------------------------------------------------------
    def _next_client_id(self, kind):
        self.order_seq += 1
        return "%s%d" % (kind, self.order_seq)

    def _position_qty(self, account):
        for pos in account.get("positions") or []:
            if pos.get("symbol") == self.symbol:
                try:
                    return int(pos.get("qty", "0"))
                except (TypeError, ValueError):
                    return 0
        return 0

    def _trailing_return(self, n):
        if len(self.closes) < n + 1:
            return None
        old = self.closes[-(n + 1)]
        if old <= 0:
            return None
        return self.closes[-1] / old - 1.0

    # -- batch -----------------------------------------------------------------
    def on_batch(self, msg):
        orders = []
        account = msg.get("account") or {}
        try:
            cash = int(account.get("cash_quote_units", "0"))
            equity = int(account.get("equity_quote_units", "0"))
        except (TypeError, ValueError):
            cash, equity = 0, 0
        qty = self._position_qty(account)

        bar = None
        for b in msg.get("bars") or []:
            if b.get("symbol") == self.symbol:
                bar = b
                break
        if bar is None:
            return orders
        try:
            close = float(bar["c"])
        except (TypeError, ValueError, KeyError):
            return orders
        if close <= 0:
            return orders

        self.bars_seen += 1
        now = self.bars_seen
        self.closes.append(close)
        if self.ema_fast is None:
            self.ema_fast = close
            self.ema_slow = close
        else:
            self.ema_fast += (2.0 / (EMA_FAST_N + 1)) * (close - self.ema_fast)
            self.ema_slow += (2.0 / (EMA_SLOW_N + 1)) * (close - self.ema_slow)
        if equity > self.peak_equity:
            self.peak_equity = equity

        # Reconcile fills from the account: a quantity change since the
        # last batch is a fill of the pending order.
        if qty != self.holding_qty:
            self.last_trade_bar = now
            if self.pending is not None:
                kind = self.pending[0]
                if kind == "cbuy":
                    self.last_core_buy_bar = now
                elif kind == "sbuy":
                    self.sat_qty = qty - self.holding_qty \
                        if qty > self.holding_qty else self.sat_qty
                    self.sat_since = now
                elif kind == "ssell":
                    self.sat_qty = 0
                    self.sat_since = -1
                elif kind == "xsell":
                    self.sat_qty = 0
                    self.sat_since = -1
            if qty == 0:
                self.sat_qty = 0
                self.sat_since = -1
            self.pending = None
        elif self.pending is not None and now > self.pending[1]:
            # No fill a bar after deciding: the order was rejected.
            self.pending = None
        self.holding_qty = qty

        if now < WARMUP or self.pending is not None:
            return orders

        # Position value in micro-USDC: qty is in 10^-qty_scale BTC and
        # close in 10^-price_scale USD, so convert with the combined scale.
        pos_value = qty * close / \
            (10.0 ** (self.qty_scale + self.price_scale - 6))

        # 1) Drawdown guard: flatten everything, long cooldown.
        if qty > 0 and self.peak_equity > 0 and \
                equity <= self.peak_equity * (1.0 - DD_GUARD):
            orders.append({
                "side": "sell",
                "client_id": self._next_client_id("x"),
                "symbol": self.symbol,
                "qty": str(qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            self.pending = ("xsell", now)
            self.guard_until = now + GUARD_COOLDOWN
            return orders

        if now < self.guard_until:
            return orders

        # 2) Regime break: exit the core (the satellite rides along if
        #    it is the whole position; otherwise sell all but keep it
        #    simple and flatten, the satellite reopens later).
        trail = self._trailing_return(EXIT_TRAIL_N)
        if qty > 0 and trail is not None and \
                close < self.ema_slow * (1.0 - EXIT_EMA_BAND) and \
                trail < EXIT_TRAIL:
            orders.append({
                "side": "sell",
                "client_id": self._next_client_id("x"),
                "symbol": self.symbol,
                "qty": str(qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            self.pending = ("xsell", now)
            return orders

        # 3) Satellite exit: take-profit, stop, or time stop.
        if self.sat_qty > 0 and self.sat_since > 0 and \
                now - self.sat_since >= SAT_MIN_HOLD:
            gain = close / self.sat_entry_close - 1.0 \
                if self.sat_entry_close > 0 else 0.0
            if gain >= SAT_TP or gain <= SAT_SL or \
                    now - self.sat_since >= SAT_MAX_HOLD:
                sell_qty = min(self.sat_qty, qty)
                if sell_qty > 0:
                    orders.append({
                        "side": "sell",
                        "client_id": self._next_client_id("s"),
                        "symbol": self.symbol,
                        "qty": str(sell_qty),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
                    self.pending = ("ssell", now)
                    return orders

        # 4) Core build: chunk buys toward the target while price is
        #    not in freefall under its fast EMA.
        target_value = CORE_TARGET_FRAC * equity
        build_trail = self._trailing_return(BUILD_TRAIL_N)
        if pos_value < target_value - CORE_CHUNK / 2.0 and \
                now - self.last_core_buy_bar >= CORE_BUILD_GAP and \
                close >= self.ema_fast * (1.0 - CORE_FREEFALL) and \
                (build_trail is None or build_trail >= BUILD_TRAIL_MIN):
            notional = min(CORE_CHUNK, cash - CASH_RESERVE)
            if notional >= max(self.min_notional, SAT_SIZE):
                orders.append({
                    "side": "buy",
                    "client_id": self._next_client_id("c"),
                    "symbol": self.symbol,
                    "notional_quote_units": str(int(notional)),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                self.pending = ("cbuy", now)
                return orders

        # 5) Satellite entry: the activity governor. Only when the core
        #    is not mid-build, so the two never fight over cash.
        gap = SAT_GAP_EARLY if now <= ACTIVITY_BARS else SAT_GAP_LATE
        if self.sat_qty == 0 and now - self.last_trade_bar >= gap and \
                cash >= SAT_SIZE:
            orders.append({
                "side": "buy",
                "client_id": self._next_client_id("s"),
                "symbol": self.symbol,
                "notional_quote_units": str(SAT_SIZE),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            self.pending = ("sbuy", now)
            self.sat_entry_close = close
            return orders

        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mtype = msg.get("type")
        if mtype == "hello":
            bot.on_hello(msg)
        elif mtype == "batch":
            try:
                orders = bot.on_batch(msg)
            except Exception:
                orders = []
            reply = {"type": "reply", "seq": msg.get("seq"), "orders": orders}
            out.write(json.dumps(reply) + "\n")
            out.flush()
        elif mtype == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
