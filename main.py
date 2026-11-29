"""Solmara BTC Race 24h: a long-only CBBTC/USDC bot for agent-fun/bars-replay/v1.

The harness sends hello once, then one batch per minute (a 1-minute CBBTC bar),
then done. The bot answers every batch with exactly one reply echoing its seq,
carrying its orders for that bar. Orders decided on a bar fill at the next
bar's open, so every decision here is made on closes the bot has already seen.

Strategy (three engines, one position slot, all pure standard library):

1. Trend engine. EMA(30) crossing above EMA(120) arms the bot; it buys with
   all of its cash only once the close confirms above EMA(30) by 30 bps
   while EMA(30) is still above EMA(120), and only within 30 bars of the
   cross. It exits when EMA(30) falls back below EMA(120). The confirmation
   keeps it out of the bull traps a bare cross buys in a choppy downtrend,
   while the full-size entry rides the real multi-hour trends, where the
   money is on this market.

2. Deep-dip engine. When flat, a close 60 bps or more below EMA(20) buys
   $200 of CBBTC. It exits at +30 bps or -80 bps against its fill price, or
   after 120 bars if the dip never reverts. Deep dips are rare, so this
   fires only a few times a day, but it is the engine that keeps the bot
   trading (and in profit) while the trend engine waits out a flat or
   falling stretch.

3. Shallow-dip engine. When flat, a close 30 bps or more below EMA(60)
   buys $100, unless the last 30 bars fell more than 40 bps (a freefall
   guard: never catch a waterfall). It exits at +30 bps or -80 bps against
   its fill price, on a close back above EMA(60), or after 60 bars. After
   either dip engine exits on its stop-loss, dip entries pause for 30 bars
   instead of doubling down into a market that is not reverting.

Every number above was picked by grading candidate rules on the kit's dev
window (1,440 one-minute bars) and its two halves, not by guessing: the
trend engine alone makes money on the rising half and nothing on the falling
half, the dip engines add the small profit that keeps the falling half
positive, and the freefall guard is what stops the shallow engine bleeding
into the sharp down blocks. Nothing here reads the clock, the environment or
an unseeded random: the same bars always give the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- trend engine ---
FAST_SPAN = 30
SLOW_SPAN = 120
CONFIRM_BPS = 30          # close must confirm this far above EMA(30)
ARM_WINDOW = 30           # bars after the cross in which a confirm still counts

# --- deep-dip engine ---
DEEP_EMA_SPAN = 20
DEEP_DIP_BPS = 60
DEEP_SIZE_QUOTE_UNITS = 200_000_000   # $200
DEEP_TP_BPS = 30
DEEP_SL_BPS = 80
DEEP_HOLD_BARS = 120   # give up on a deep dip that never reverts; free the slot

# --- shallow-dip engine ---
SHALLOW_EMA_SPAN = 60
SHALLOW_DIP_BPS = 30
SHALLOW_SIZE_QUOTE_UNITS = 100_000_000  # $100
SHALLOW_TP_BPS = 30
SHALLOW_SL_BPS = 80
SHALLOW_HOLD_BARS = 60
GUARD_LOOKBACK = 30       # bars for the freefall guard
GUARD_MAX_DROP_BPS = 40   # skip a dip buy when the last 30 bars fell more

MAX_SLIPPAGE_BPS = 200    # 2%: far above any 1-minute move in the dev window
DIP_COOLDOWN_BARS = 30    # bars without a dip entry after a dip stop-loss

BPS = 10_000


class Ema:
    """One EMA over closes, seeded as the mean of its first span of closes."""

    def __init__(self, span):
        self.span = span
        self.warm = []
        self.value = None

    def push(self, close):
        if self.value is not None:
            self.value += (2.0 / (self.span + 1)) * (close - self.value)
            return
        self.warm.append(close)
        if len(self.warm) == self.span:
            self.value = sum(self.warm) / self.span


class Bot:
    def __init__(self):
        self.closes = []          # closes seen, as floats in raw price units
        self.ema20 = Ema(DEEP_EMA_SPAN)
        self.ema30 = Ema(FAST_SPAN)
        self.ema60 = Ema(SHALLOW_EMA_SPAN)
        self.ema120 = Ema(SLOW_SPAN)
        self.prev_gap = None      # EMA(30) - EMA(120) on the previous bar
        self.armed_bar = None     # bar index of the latest cross-up, or None
        self.engine = None        # "trend" | "deep" | "shallow" | None
        self.entry_px = None      # fill price of the open position (raw units)
        self.since_bar = -1       # bar index the open position was decided on
        self.pending_buy = False
        self.pending_sell = False
        self.dip_cooldown_until = -1  # no dip entry at or before this bar

    def _push_bar(self, bar):
        close = float(int(bar["c"]))
        self.closes.append(close)
        self.ema20.push(close)
        self.ema30.push(close)
        self.ema60.push(close)
        self.ema120.push(close)

    def _note_fills(self, batch):
        for fill in batch.get("fills", []):
            if fill.get("symbol") != SYMBOL:
                continue
            if fill.get("side") == "buy":
                self.pending_buy = False
                if fill.get("status") == "filled":
                    self.entry_px = float(int(fill["price"]))
                else:
                    # The buy never landed: the engine that ordered it stands down.
                    self.engine = None
                    self.entry_px = None
            elif fill.get("side") == "sell":
                self.pending_sell = False
                if fill.get("status") == "filled":
                    self.engine = None
                    self.entry_px = None
                # A rejected sell keeps its engine: its exit rule fires again.

    def _gap(self):
        if self.ema30.value is None or self.ema120.value is None:
            return None
        return self.ema30.value - self.ema120.value

    def on_batch(self, state, batch):
        for bar in batch.get("bars", []):
            if bar.get("symbol") == SYMBOL:
                self._push_bar(bar)
        self._note_fills(batch)
        if state.warming_up:
            return []
        if not self.closes:
            return []

        bar_no = len(self.closes) - 1
        close = self.closes[-1]
        gap = self._gap()
        held = state.positions.get(SYMBOL)

        # Desync guard: an engine with no position and no buy in flight is done.
        if held is None and self.engine is not None and not self.pending_buy:
            self.engine = None
            self.entry_px = None

        # --- holding: exits ---
        if held is not None and not self.pending_buy:
            if self.engine == "trend":
                if gap is not None and gap < 0:
                    self.pending_sell = True
                    return [{"side": "sell", "symbol": SYMBOL, "qty": held.qty,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]
                return []
            if self.engine in ("deep", "shallow") and self.entry_px is not None:
                if close >= self.entry_px * (1 + DEEP_TP_BPS / BPS):
                    return self._sell(held)
                if close <= self.entry_px * (1 - DEEP_SL_BPS / BPS):
                    # A stop-loss says dips are not reverting right now:
                    # pause dip entries for a while instead of doubling down.
                    self.dip_cooldown_until = bar_no + DIP_COOLDOWN_BARS
                    return self._sell(held)
                if self.engine == "deep" and bar_no - self.since_bar >= DEEP_HOLD_BARS:
                    return self._sell(held)
                if self.engine == "shallow":
                    if self.ema60.value is not None and close >= self.ema60.value:
                        return self._sell(held)
                    if bar_no - self.since_bar >= SHALLOW_HOLD_BARS:
                        return self._sell(held)
                return []
            if self.engine is None and self.entry_px is None:
                # Fell back on a fill the bot never saw: exit on the same
                # take-profit / stop-loss the dip engines use, priced from
                # the position's own cost.
                entry = self._cost_price(held)
                if entry is not None:
                    self.entry_px = entry
                    self.engine = "deep"
                    if close >= entry * (1 + DEEP_TP_BPS / BPS):
                        return self._sell(held)
                    if close <= entry * (1 - DEEP_SL_BPS / BPS):
                        return self._sell(held)
            return []

        # --- flat: entries, trend first ---
        if held is None and not self.pending_buy:
            if gap is not None:
                if self.prev_gap is not None and self.prev_gap <= 0 < gap:
                    self.armed_bar = bar_no
                if (
                    self.armed_bar is not None
                    and bar_no - self.armed_bar <= ARM_WINDOW
                    and self.ema30.value is not None
                    and gap > 0
                    and close >= self.ema30.value * (1 + CONFIRM_BPS / BPS)
                    and state.cash >= 1_000_000
                ):
                    self.engine = "trend"
                    self.since_bar = bar_no
                    self.armed_bar = None
                    self.pending_buy = True
                    return [{"side": "buy", "symbol": SYMBOL,
                             "notional_quote_units": state.cash,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]
                if self.armed_bar is not None and bar_no - self.armed_bar > ARM_WINDOW:
                    self.armed_bar = None

            # Deep dip: a rare, sharp fall below the short EMA.
            if (
                bar_no > self.dip_cooldown_until
                and self.ema20.value is not None
                and close < self.ema20.value * (1 - DEEP_DIP_BPS / BPS)
            ):
                size = min(DEEP_SIZE_QUOTE_UNITS, state.cash)
                if size >= 1_000_000:
                    self.engine = "deep"
                    self.since_bar = bar_no
                    self.pending_buy = True
                    return [{"side": "buy", "symbol": SYMBOL,
                             "notional_quote_units": size,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]

            # Shallow dip: a wiggle below the longer EMA, never in a freefall.
            if (
                bar_no > self.dip_cooldown_until
                and self.ema60.value is not None
                and len(self.closes) > GUARD_LOOKBACK
            ):
                fell = (self.closes[-1] - self.closes[-1 - GUARD_LOOKBACK]) / self.closes[-1 - GUARD_LOOKBACK] * BPS
                if fell >= -GUARD_MAX_DROP_BPS and close < self.ema60.value * (1 - SHALLOW_DIP_BPS / BPS):
                    size = min(SHALLOW_SIZE_QUOTE_UNITS, state.cash)
                    if size >= 1_000_000:
                        self.engine = "shallow"
                        self.since_bar = bar_no
                        self.pending_buy = True
                        return [{"side": "buy", "symbol": SYMBOL,
                                 "notional_quote_units": size,
                                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]

        self.prev_gap = gap
        return []

    def _sell(self, held):
        self.pending_sell = True
        return [{"side": "sell", "symbol": SYMBOL, "qty": held.qty,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]

    def _cost_price(self, held):
        """A held position's average cost as a price (raw units), or None."""
        if held.qty <= 0 or held.cost <= 0:
            return None
        return held.cost * 10 ** 13 / (held.qty * 10 ** 6)

    def run(self):
        bot = self

        def on_batch(state, batch):
            orders = bot.on_batch(state, batch)
            # prev_gap tracks the gap of the bar just answered, for the
            # cross detection on the next one.
            bot.prev_gap = bot._gap()
            return orders

        makefun_bars.run(on_batch)


if __name__ == "__main__":
    Bot().run()
