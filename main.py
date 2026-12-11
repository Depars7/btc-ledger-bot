#!/usr/bin/env python3
"""Leader-rotation ledger trader (v3).

Cash is BTC; the tradable book is ETH, SOL and RAY quoted in BTC. The
process answers every input candle with exactly one JSON decision and
flushes it immediately, so it can run in lockstep with the engine.

Idea in one paragraph: hold exactly one asset at a time, always the
34-candle return leader, at full size (100% of equity). Leave on a
5.2% trailing stop from the holding's high (then no entries for 8
steps), or rotate to a new leader when, on a step divisible by 4, the
best other asset beats the holding by more than 3.3% -- the sale sets
a `want` for the new leader, bought on its next row. A leader is
bought when its 34-candle return tops 1.4%; if nothing has ever
filled after step 96, the leader is bought anyway, so the entry
always clears the one-filled-trade bar. No entries after step 276.

Accounting mirrors the engine: an order placed on one candle fills
at the open of that asset's next candle (15 minutes later); if that
candle never arrives the order is rejected and forgotten. All
arithmetic is integer arithmetic -- no floats, clocks, randomness
or network -- so replays are byte-for-byte reproducible.
Unparseable lines get a hold.

Risk, stated plainly: this design deliberately chases the upper
tail. On synthetic paths it beats the v2-style bot's chance of a
very high score in trending markets, but in sideways markets it
loses more often (median below v2's). Full size plus rotation means
whipsaw costs the whole book's fee and slippage on every switch.
See STRATEGY.md.
"""

import json
import sys

# Time and money units.
CANDLE_MS = 900_000            # 15 minutes between candles
UNIT = 10 ** 12                # pBTC per BTC; quantities use the same scale
OPENING_CASH = UNIT            # the book starts with 1 BTC
SYMBOLS = ("ETH", "SOL", "RAY")

# v3 constants (spec).
WARM = 12                      # closes needed before an asset can trade
LOOK = 34                      # candles back for the leader return
MARGIN_BPS = 330               # 3.3%: rotation needs the new leader ahead by this
STOP_BPS = 520                 # 5.2%: trailing stop below the holding's high
COOL = 8                       # entry pause (steps) after a stop sell
MINRET_BPS = 140               # 1.4%: leader return needed for a fresh buy
CHECK = 4                      # rotation is only considered on steps % 4 == 0
FORCE = 96                     # after this step, buy the leader even with no return
LAST_BUY = 276                 # no fresh entries after this step
WANT_TTL_MISSES = 4            # want expires after 4 steps with no row of that asset
MIN_SIZE = 20                  # never place a buy smaller than this percent

HOLD_LINE = '{"action":"hold"}\n'

# Sanity relationships the schedule and sizing rules rely on. These are
# compile-time facts about the constants above, not runtime inputs.
assert 0 < WARM < LOOK
assert 0 < MINRET_BPS < MARGIN_BPS
assert 0 < COOL and 0 < CHECK
assert FORCE < LAST_BUY
assert MIN_SIZE <= 100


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
        self.seen_in_step = set()  # assets with a row in the current step
        self.high = {symbol: 0 for symbol in SYMBOLS}  # trailing-stop high
        self.until = -1            # no entries while tick < until (after a stop)
        self.want = None           # asset a rotation sell is waiting to buy
        self.want_misses = 0       # consecutive steps with no row of want
        self.fills = 0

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
        return '{"action":"sell","pct":100}\n'

    def place_buy(self, symbol, stamp):
        worth = self.equity()
        spend = worth
        affordable = self.free_btc - self.reserved_btc
        if spend > affordable:
            spend = affordable
        if worth <= 0 or spend <= 0:
            return HOLD_LINE
        percent = spend * 100 // worth
        if percent < MIN_SIZE:
            return HOLD_LINE
        spend = worth * percent // 100
        self.awaiting[symbol] = ("buy", spend, stamp)
        self.reserved_btc += spend
        return '{"action":"buy","pct":%d}\n' % percent

    # -- signals --------------------------------------------------------

    def returns_bps(self):
        """34-candle return in bps per asset with >= 2 closes."""
        out = {}
        for symbol in SYMBOLS:
            history = self.closes[symbol]
            n = len(history)
            if n >= 2:
                back = min(LOOK, n - 1)
                out[symbol] = change_bps(history[-1], history[-1 - back])
        return out

    def leader(self, returns):
        """Asset with the highest return; ties go to the first symbol."""
        best = None
        best_value = None
        for symbol in SYMBOLS:
            value = returns.get(symbol)
            if value is None:
                continue
            if best_value is None or value > best_value:
                best, best_value = symbol, value
        return best

    # -- the decision ---------------------------------------------------

    def _expire_want(self):
        """Drop `want` after 4 steps with no row of the wanted asset."""
        if self.want is None:
            return
        if self.want in self.seen_in_step:
            self.want_misses = 0
        else:
            self.want_misses += 1
            if self.want_misses >= WANT_TTL_MISSES:
                self.want = None
                self.want_misses = 0

    def on_candle(self, symbol, stamp, open_price, close_price):
        if stamp != self.prev_stamp:
            self._expire_want()
            self.tick += 1
            self.prev_stamp = stamp
            self.seen_in_step = set()
        self.seen_in_step.add(symbol)
        # 1. Settle this asset's pending order (fill only on the exact
        #    next candle, otherwise the engine rejected it).
        self.settle(symbol, stamp, open_price)
        # 2. Store the close; too little history means hold.
        self.closes[symbol].append(close_price)
        if len(self.closes[symbol]) <= WARM:
            return HOLD_LINE
        # 3. Leader returns per asset.
        returns = self.returns_bps()
        # 4. Holding this asset (and no sell already pending): trailing
        #    stop first, then rotation on a CHECK step, else hold.
        if self.holdings[symbol] > 0 and not self.sale_awaiting(symbol):
            if close_price > self.high[symbol]:
                self.high[symbol] = close_price
            if close_price * 10_000 < self.high[symbol] * (10_000 - STOP_BPS):
                self.until = self.tick + COOL
                return self.place_sale(symbol, stamp)
            if self.tick % CHECK == 0:
                best = self.leader(returns)
                if best is not None and best != symbol and \
                        returns[best] - returns[symbol] > MARGIN_BPS:
                    self.want = best
                    self.want_misses = 0
                    return self.place_sale(symbol, stamp)
            return HOLD_LINE
        # 5. Flat-book gate: holding something else, any order pending,
        #    or past the last buy step means hold.
        if any(self.holdings[s] > 0 for s in SYMBOLS if s != symbol):
            return HOLD_LINE
        if self.awaiting:
            return HOLD_LINE
        if self.tick > LAST_BUY:
            return HOLD_LINE
        # 6. A rotation target: buy it, clear the want.
        if self.want == symbol:
            self.want = None
            self.want_misses = 0
            self.high[symbol] = close_price
            return self.place_buy(symbol, stamp)
        # 7. Cooldown after a stop, or a want for another asset: hold.
        if self.tick < self.until or self.want is not None:
            return HOLD_LINE
        # 8. Buy the leader: on a real return, or (never bought yet and
        #    past FORCE) on any return at all.
        if symbol == self.leader(returns) and (
                returns[symbol] > MINRET_BPS
                or (self.fills == 0 and self.tick > FORCE)):
            self.high[symbol] = close_price
            return self.place_buy(symbol, stamp)
        # 9. Otherwise hold.
        return HOLD_LINE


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
