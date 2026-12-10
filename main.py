#!/usr/bin/env python3
"""Relative-momentum ledger trader (v2).

Cash is BTC; the tradable book is ETH, SOL and RAY quoted in BTC. The
process answers every input candle with exactly one JSON decision and
flushes it immediately, so it can run in lockstep with the engine.

Idea in one paragraph: buy only the asset that leads on 8-hour momentum
per unit of recent volatility, and only while its move is still fresh --
both the 2-hour return and the 90-minute return must clear +1.75% with
the 8-hour return positive. The 90-minute condition is the v2 freshness
gate: a 2-hour figure can stay elevated after a rally has gone stale,
whereas requiring the shorter window to clear the same bar means the
move is still sharp right now. One position at a time, sized by
volatility (80/60/40 percent of equity), never spending more than the
free cash balance.

Risk controls: leave when 8-hour momentum rolls over or the 2-hour
return crashes through -3%; a 3% fall of own equity from its peak trips
a brake that exits, pauses entries for 24 steps, and then demands an
extra +1% of slow momentum for the first re-entry; eight quiet steps
follow any sale; entries stop at step 272 and everything is flattened
from step 283. If nothing has filled by step 192 a small 20% purchase
of the leading asset guarantees at least one filled trade.

Accounting mirrors the engine: an order placed on one candle fills at
the open of that asset's next candle (15 minutes later); if that candle
never arrives the order is rejected and forgotten. All arithmetic is
integer arithmetic -- no floats, clocks, randomness or network -- so
replays are byte-for-byte reproducible. Unparseable lines get a hold.
"""

import json
import sys

# Time and money units.
CANDLE_MS = 900_000            # 15 minutes between candles
UNIT = 10 ** 12                # pBTC per BTC; quantities use the same scale
OPENING_CASH = UNIT            # the book starts with 1 BTC
SYMBOLS = ("ETH", "SOL", "RAY")

# Momentum windows, counted in candles.
FAST_WINDOW = 8                # 2 hours
SLOW_WINDOW = 32               # 8 hours
FRESH_WINDOW = 6               # 90 minutes (v2 freshness gate)

# Entry thresholds, in basis points.
FAST_BAR_BPS = 175             # 2-hour return must exceed +1.75%
FRESH_BAR_BPS = 175            # 90-minute return must also exceed +1.75%
SLOW_BAR_BPS = 0               # 8-hour return must be positive

# Volatility gauge: mean absolute 15-minute return over 4 hours.
VOL_WINDOW = 16
VOL_CALM_BPS = 40              # at or below: largest size
VOL_BUSY_BPS = 70              # at or below: middle size, above: smallest
VOL_CEILING_BPS = 120          # above: stay out entirely
SIZE_CALM = 80                 # percent of equity
SIZE_BUSY = 60
SIZE_WILD = 40

# Exit and brake settings.
CRASH_BPS = -300               # 2-hour return below -3% forces an exit
TREND_FLOOR_BPS = 0            # 8-hour return below zero forces an exit
BRAKE_DROP_BPS = 300           # equity 3% under its peak trips the brake
BRAKE_PAUSE = 24               # entry pause after a brake, in steps
BRAKE_EXTRA_BPS = 100          # extra slow momentum for first re-entry
POST_SALE_PAUSE = 8            # entry pause after any sale, in steps

# Schedule guards.
FORCED_STEP = 192              # force a trade if none has filled by here
FORCED_SIZE = 20               # percent of equity for that trade
LAST_ENTRY_STEP = 272          # no fresh entries from here on
FLATTEN_STEP = 283             # sell whatever remains from here on
MIN_SIZE = 20                  # never place a buy smaller than this percent

HOLD_LINE = '{"action":"hold"}\n'

# Sanity relationships the schedule and sizing rules rely on. These are
# compile-time facts about the constants above, not runtime inputs.
assert FRESH_WINDOW < FAST_WINDOW < SLOW_WINDOW
assert VOL_CALM_BPS < VOL_BUSY_BPS < VOL_CEILING_BPS
assert SIZE_WILD < SIZE_BUSY < SIZE_CALM <= 100
assert FORCED_SIZE == MIN_SIZE
assert FORCED_STEP < LAST_ENTRY_STEP < FLATTEN_STEP
assert BRAKE_DROP_BPS > 0 and CRASH_BPS < TREND_FLOOR_BPS


def change_bps(now, before):
    """Basis-point move from ``before`` to ``now`` (floor division)."""
    return (now - before) * 10_000 // before


def marked_value(quantity, price):
    """Value in pBTC of ``quantity`` units marked at ``price``."""
    return quantity * price // UNIT


def net_of_fee(amount):
    """``amount`` after the engine's 0.3% fee."""
    return amount * 9_970 // 10_000


class Ledger:
    """Mutable book plus the decision rule, one candle at a time."""

    def __init__(self):
        self.closes = {symbol: [] for symbol in SYMBOLS}
        self.free_btc = OPENING_CASH
        self.holdings = {symbol: 0 for symbol in SYMBOLS}
        # symbol -> (side, amount, stamp); amount is pBTC to spend on a
        # buy and quantity to deliver on a sale.
        self.awaiting = {}
        self.reserved_btc = 0      # cash earmarked by awaiting buys
        self.tick = -1             # index of the current candle step
        self.prev_stamp = None
        self.high_water = OPENING_CASH
        self.brake_on = False
        self.brake_releases = -1
        self.needs_extra_momentum = False
        self.fills = 0
        self.forced_done = False
        self.entries_blocked_until = -1

    # -- bookkeeping ---------------------------------------------------

    def equity(self):
        total = self.free_btc
        for symbol in SYMBOLS:
            quantity = self.holdings[symbol]
            history = self.closes[symbol]
            if quantity > 0 and history:
                total += marked_value(quantity, history[-1])
        return total

    def settle(self, symbol, stamp, open_price):
        """Apply or drop this symbol's awaiting order.

        It fills at this candle's open only when this candle is the
        immediate successor of the one that placed the order; a gap
        means the engine rejected it and the book is untouched.
        """
        order = self.awaiting.get(symbol)
        if order is None:
            return
        side, amount, placed_at = order
        del self.awaiting[symbol]
        if stamp != placed_at + CANDLE_MS:
            if side == "buy":
                self.reserved_btc -= amount
            return
        if side == "buy":
            received = net_of_fee(amount) * UNIT // open_price
            if received > 0:
                self.free_btc -= amount
                self.holdings[symbol] += received
                self.fills += 1
            self.reserved_btc -= amount
        else:
            self.free_btc += net_of_fee(marked_value(amount, open_price))
            self.holdings[symbol] -= amount
            self.fills += 1

    def sale_awaiting(self, symbol):
        order = self.awaiting.get(symbol)
        return order is not None and order[0] == "sell"

    def place_sale(self, symbol, stamp):
        self.awaiting[symbol] = ("sell", self.holdings[symbol], stamp)
        self.entries_blocked_until = self.tick + POST_SALE_PAUSE
        return '{"action":"sell","pct":100}\n'

    # -- signals --------------------------------------------------------

    def readings(self, symbol):
        """(fast, slow, volatility) in bps; None where history is short."""
        history = self.closes[symbol]
        depth = len(history)
        fast = change_bps(history[-1], history[-1 - FAST_WINDOW]) \
            if depth > FAST_WINDOW else None
        slow = change_bps(history[-1], history[-1 - SLOW_WINDOW]) \
            if depth > SLOW_WINDOW else None
        volatility = None
        if depth > VOL_WINDOW:
            wiggle = 0
            for index in range(depth - VOL_WINDOW, depth):
                wiggle += abs(change_bps(history[index], history[index - 1]))
            volatility = wiggle // VOL_WINDOW
        return fast, slow, volatility

    def fresh_return(self, symbol):
        """90-minute return in bps, or None without enough closes."""
        history = self.closes[symbol]
        if len(history) > FRESH_WINDOW:
            return change_bps(history[-1], history[-1 - FRESH_WINDOW])
        return None

    def size_for(self, volatility):
        if volatility is None or volatility <= VOL_CALM_BPS:
            return SIZE_CALM
        if volatility <= VOL_BUSY_BPS:
            return SIZE_BUSY
        return SIZE_WILD

    def affordable_percent(self, worth):
        """Largest buy percent of ``worth`` that free cash can cover.

        Cash already earmarked by an awaiting buy is not free, and a
        worthless book affords nothing. Integer floor division keeps
        the resulting spend at or below the cash actually available.
        """
        if worth <= 0:
            return 0
        return (self.free_btc - self.reserved_btc) * 100 // worth

    def leading_symbol(self):
        """Strongest symbol by slow momentum per unit of volatility."""
        leader = None
        leader_score = None
        for symbol in SYMBOLS:
            if len(self.closes[symbol]) <= SLOW_WINDOW:
                continue
            _fast, slow, volatility = self.readings(symbol)
            if slow is None:
                continue
            score = slow * 100 // volatility if volatility else slow
            if leader_score is None or score > leader_score:
                leader, leader_score = symbol, score
        return leader

    # -- the decision ---------------------------------------------------

    def on_candle(self, symbol, stamp, open_price, close_price):
        if stamp != self.prev_stamp:
            self.tick += 1
            self.prev_stamp = stamp
        self.settle(symbol, stamp, open_price)
        self.closes[symbol].append(close_price)

        worth = self.equity()
        if worth > self.high_water:
            self.high_water = worth

        # Drawdown brake on own equity.
        if not self.brake_on and \
                worth * 10_000 < self.high_water * (10_000 - BRAKE_DROP_BPS):
            self.brake_on = True
            self.needs_extra_momentum = True
            self.brake_releases = self.tick + BRAKE_PAUSE
            if self.holdings[symbol] > 0 and not self.sale_awaiting(symbol):
                return self.place_sale(symbol, stamp)
            return HOLD_LINE
        if self.brake_on:
            if self.tick < self.brake_releases:
                return HOLD_LINE
            self.brake_on = False

        # A held symbol is only ever sold or kept; it never adds.
        if self.holdings[symbol] > 0 and not self.sale_awaiting(symbol):
            fast, slow, _volatility = self.readings(symbol)
            leaving = self.tick >= FLATTEN_STEP
            if fast is not None and fast < CRASH_BPS:
                leaving = True
            if slow is not None and slow < TREND_FLOOR_BPS:
                leaving = True
            if leaving:
                return self.place_sale(symbol, stamp)
            return HOLD_LINE

        # Entries require a completely flat book: nothing held and no
        # buy already on its way.
        busy = any(
            self.holdings[s] > 0
            or (self.awaiting.get(s) is not None and self.awaiting[s][0] == "buy")
            for s in SYMBOLS
        )
        if busy or self.sale_awaiting(symbol):
            return HOLD_LINE
        if self.tick >= LAST_ENTRY_STEP or self.tick < self.entries_blocked_until:
            return HOLD_LINE
        if self.tick >= FLATTEN_STEP:
            return HOLD_LINE
        if len(self.closes[symbol]) <= SLOW_WINDOW:
            return HOLD_LINE
        if symbol != self.leading_symbol():
            return HOLD_LINE

        fast, slow, volatility = self.readings(symbol)
        fresh = self.fresh_return(symbol)
        slow_bar = SLOW_BAR_BPS + (BRAKE_EXTRA_BPS if self.needs_extra_momentum else 0)
        forcing = (
            self.fills == 0
            and not self.forced_done
            and self.tick >= FORCED_STEP
            and not self.brake_on
        )
        if forcing:
            wanted = True
        elif volatility is not None and volatility > VOL_CEILING_BPS:
            wanted = False
        else:
            wanted = (
                slow is not None
                and fast is not None
                and fresh is not None
                and slow > slow_bar
                and fast > FAST_BAR_BPS
                and fresh > FRESH_BAR_BPS
            )
        if not wanted:
            return HOLD_LINE

        percent = FORCED_SIZE if forcing else self.size_for(volatility)
        # Clamp to free cash so the engine never sees an unaffordable buy.
        worth = self.equity()
        affordable = self.affordable_percent(worth)
        if percent > affordable:
            percent = affordable
        if percent < MIN_SIZE:
            return HOLD_LINE

        spend = worth * percent // 100
        self.awaiting[symbol] = ("buy", spend, stamp)
        self.reserved_btc += spend
        if forcing:
            self.forced_done = True
        else:
            self.needs_extra_momentum = False
        return '{"action":"buy","pct":%d}\n' % percent


def decode_candle(line):
    """Parse one candle line into (symbol, stamp, open, close) or None."""
    try:
        payload = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    symbol = payload.get("asset")
    stamp = payload.get("t")
    open_text = payload.get("open")
    close_text = payload.get("close")
    if symbol not in SYMBOLS or type(stamp) is not int:
        return None
    for text in (open_text, close_text):
        if not (isinstance(text, str) and text.isascii() and text.isdigit()):
            return None
        if len(text) > 20:
            return None
    open_price, close_price = int(open_text), int(close_text)
    if open_price <= 0 or close_price <= 0:
        return None
    return symbol, stamp, open_price, close_price


def run():
    ledger = Ledger()
    source = sys.stdin.buffer
    sink = sys.stdout
    while True:
        raw = source.readline()
        if not raw:
            return
        text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        candle = decode_candle(text)
        if candle is None:
            sink.write(HOLD_LINE)
        else:
            sink.write(ledger.on_candle(*candle))
        sink.flush()


run()
