#!/usr/bin/env python3
"""BTC Ledger bot (agent-fun/btc-ledger/v2) — draft v2.

Long-only relative-momentum bot, cash = BTC. One decision per candle line,
lockstep stdin/stdout, deterministic integer math only (no floats, no time,
no randomness, no network, no stdout logging).

Design (see DESIGN-btc-ledger.md for the v1 rationale, ACC-BTC-LEDGER.md
for the v2 change):
  * Fast trigger: an asset's 2h (8-step) BTC-quoted return above +1.75%, with
    its 8h (32-step) return positive — a sharp relative move confirmed by the
    medium trend. Entry only in the strongest asset by slow momentum per unit
    of volatility (risk-adjusted rank), single position at a time.
  * v2 freshness gate: the 90-min (6-step) return must ALSO be above +1.75%.
    v1's worst training slice (0.9665) came from buying a rally whose 2h
    return was still above threshold while its 90-min return had decayed to
    +1.27% — a stale move. The gate rejects stale entries: the move must
    still be sharp in the last 90 minutes, not merely positive over 2h.
    Measured margin at the rejected signal: 90-min return 127 bps vs the
    175 bps bar. The gate keeps both real v1 entries and costs nothing on
    the full window (grade-local 1.038511, identical to v1) while lifting
    the worst slice to 1.0000 (v1: 0.9665) and the worst perturbed full
    score to 1.0198 (v1: 0.9454). Validated 7 Dec 2026: grade-local
    --driver process score 1038510636671 pBTC, final 1.068179 BTC, worst DD
    2.7774%, 4 trades (all RAY), fees 0.009831 BTC, 0 rejected, L1 regrade
    byte-identical; walk-forward slices 1.000000 / 1.000000 / 1.036020;
    determinism byte-identical over two runs; odd inputs 9/9 hold.
  * Position size 80% of total holdings when recent volatility is low,
    60% mid, 40% high. Size is clamped so the spend never exceeds free BTC
    cash (a buy the engine would reject is never sent).
  * Exits: 8h momentum turns negative, a crash (2h return below -3%), the
    own-equity drawdown brake, or the final flatten at step 283.
  * Drawdown brake: own equity 3% below its peak -> sell everything, no new
    entries for 24 steps, then re-entry needs +1.00% extra slow momentum.
  * Forced trade: if no trade has filled by step 192, buy 20% of the
    strongest asset (prize eligibility needs >= 1 filled trade).
  * No new entries from step 272, no entries after the flatten step.

State mirrors the engine exactly: pending orders fill at the next candle's
open (settled when the asset's next line arrives at t + 15 min); a pending
order whose asset has no candle at the next step is rejected and dropped.
"""

import json
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
START_PBTC = PBTC
ASSETS = ("ETH", "SOL", "RAY")

# ---- parameters (validated; see DESIGN-btc-ledger.md and ACC-BTC-LEDGER.md) ----
FAST_N = 8            # fast momentum lookback, steps (2h)
SLOW_N = 32           # slow momentum lookback, steps (8h)
ENTRY_FAST_BPS = 175  # fast return must exceed +1.75% over 2h
SHARP_N = 6           # freshness lookback, steps (90 min) — v2
SHARP_BPS = 175       # 90-min return must also exceed +1.75% — v2
ENTRY_SLOW_BPS = 0    # slow return must be positive
VOL_N = 16            # volatility window, steps (4h)
VOL_LO_BPS = 40       # mean |15m| return at/below this -> full size
VOL_HI_BPS = 70       # ... at/below this -> mid size, else min size
VOL_MAX_BPS = 120     # above this -> no entry at all
SIZE_BASE = 80        # % of total holdings, low vol
SIZE_MID = 60         # % of total holdings, mid vol
SIZE_MIN = 40         # % of total holdings, high vol
EXIT_FAST_BPS = -300  # crash exit: 2h return below -3.00%
EXIT_SLOW_BPS = 0     # trend exit: 8h return below 0
BRAKE_BPS = 300       # own-equity drawdown brake: 3.00% below peak
COOLDOWN = 24         # steps with no entries after a brake (6h)
BRAKE_REENTRY_BPS = 100  # extra slow momentum needed for first post-brake entry
FORCE_STEP = 192      # if no filled trade by here, force a 20% trade
FORCE_PCT = 20
ENTRY_CUTOFF = 272    # no new entries from this step
FLATTEN_STEP = 283    # sell everything still held from this step
REENTRY_COOLDOWN = 8  # steps with no entries after any sell

HOLD = '{"action":"hold"}\n'


def bps(new, old):
    """Return of new vs old in basis points, integer math (floor division)."""
    return (new - old) * 10000 // old


def value(qty, price):
    """pBTC that qty (1e-12 units) is worth at price (pBTC per whole unit)."""
    return qty * price // PBTC


def after_fee(x):
    """x after the 0.3% fee."""
    return x * 9970 // 10000


class Bot:
    def __init__(self):
        self.hist = {a: [] for a in ASSETS}
        self.cash = START_PBTC
        self.qty = {a: 0 for a in ASSETS}
        # asset -> ("buy", spend, t) | ("sell", qty, t)
        self.pending = {}
        self.pending_buy_spend = 0
        self.step = -1
        self.last_t = None
        self.peak = START_PBTC
        self.brake_until = -1
        self.braked = False
        self.post_brake = False
        self.trades_filled = 0
        self.forced = False
        self.no_entry_until = -1

    def equity(self):
        e = self.cash
        for a in ASSETS:
            q = self.qty[a]
            if q > 0 and self.hist[a]:
                e += value(q, self.hist[a][-1])
        return e

    def _settle(self, asset, t, op, cl):
        """Settle this asset's pending order: it filled at this candle's open
        only when this candle is the very next step; otherwise it was rejected
        (no candle at the next step) and nothing changed."""
        pend = self.pending.get(asset)
        if pend is None:
            return
        side, amount, pt = pend
        if t != pt + STEP_MS:
            del self.pending[asset]
            if side == "buy":
                self.pending_buy_spend -= amount
            return
        if side == "buy":
            q = after_fee(amount) * PBTC // op
            if q > 0:
                self.cash -= amount
                self.qty[asset] += q
                self.trades_filled += 1
            self.pending_buy_spend -= amount
        else:
            got = after_fee(value(amount, op))
            self.cash += got
            self.qty[asset] -= amount
            self.trades_filled += 1
        del self.pending[asset]

    def _signals(self, asset):
        h = self.hist[asset]
        n = len(h)
        fast = bps(h[-1], h[-1 - FAST_N]) if n > FAST_N else None
        slow = bps(h[-1], h[-1 - SLOW_N]) if n > SLOW_N else None
        vol = None
        if n > VOL_N:
            s = 0
            for i in range(n - VOL_N, n):
                s += abs(bps(h[i], h[i - 1]))
            vol = s // VOL_N
        return fast, slow, vol

    def _sharp(self, asset):
        """90-min return in bps, or None without enough history. The v2
        freshness gate: the move must still be sharp in the last 90 min."""
        h = self.hist[asset]
        if len(h) > SHARP_N:
            return bps(h[-1], h[-1 - SHARP_N])
        return None

    def _size_pct(self, vol):
        if vol is None:
            return SIZE_BASE
        if vol <= VOL_LO_BPS:
            return SIZE_BASE
        if vol <= VOL_HI_BPS:
            return SIZE_MID
        return SIZE_MIN

    def _sell(self, asset, t):
        self.pending[asset] = ("sell", self.qty[asset], t)
        self.no_entry_until = self.step + REENTRY_COOLDOWN
        return '{"action":"sell","pct":100}\n'

    def decide(self, asset, t, op, cl):
        if t != self.last_t:
            self.step += 1
            self.last_t = t
        self._settle(asset, t, op, cl)
        self.hist[asset].append(cl)
        eq = self.equity()
        if eq > self.peak:
            self.peak = eq
        # --- drawdown brake on own equity ---
        if not self.braked and eq * 10000 < self.peak * (10000 - BRAKE_BPS):
            self.braked = True
            self.post_brake = True
            self.brake_until = self.step + COOLDOWN
            if self.qty[asset] > 0 and not (
                self.pending.get(asset) and self.pending[asset][0] == "sell"
            ):
                return self._sell(asset, t)
            return HOLD
        if self.braked and self.step < self.brake_until:
            return HOLD
        if self.braked and self.step >= self.brake_until:
            self.braked = False
        # --- exits for the held asset ---
        if self.qty[asset] > 0 and not (
            self.pending.get(asset) and self.pending[asset][0] == "sell"
        ):
            fast, slow, _vol = self._signals(asset)
            exit_now = False
            if fast is not None and fast < EXIT_FAST_BPS:
                exit_now = True
            if slow is not None and slow < EXIT_SLOW_BPS:
                exit_now = True
            if self.step >= FLATTEN_STEP:
                exit_now = True
            if exit_now:
                return self._sell(asset, t)
            return HOLD
        # --- entries: only when flat everywhere (single position) ---
        held = any(
            self.qty[a] > 0
            or (self.pending.get(a) and self.pending[a][0] == "buy")
            for a in ASSETS
        )
        if held:
            return HOLD
        if self.pending.get(asset) and self.pending[asset][0] == "sell":
            return HOLD
        if self.step >= ENTRY_CUTOFF or self.step < self.no_entry_until:
            return HOLD
        if FLATTEN_STEP is not None and self.step >= FLATTEN_STEP:
            return HOLD
        if len(self.hist[asset]) <= SLOW_N:
            return HOLD
        # best asset by slow momentum per unit of volatility
        best, best_key = None, None
        for a in ASSETS:
            if len(self.hist[a]) > SLOW_N:
                _f, s, v = self._signals(a)
                if s is None:
                    continue
                key = s * 100 // v if v else s
                if best_key is None or key > best_key:
                    best, best_key = a, key
        if asset != best:
            return HOLD
        fast, slow, vol = self._signals(asset)
        sharp = self._sharp(asset)
        entry_slow = ENTRY_SLOW_BPS + (BRAKE_REENTRY_BPS if self.post_brake else 0)
        force = (
            self.trades_filled == 0
            and not self.forced
            and self.step >= FORCE_STEP
            and not self.braked
        )
        ok = False
        if force:
            ok = True
        elif vol is not None and vol > VOL_MAX_BPS:
            ok = False
        elif (
            slow is not None
            and fast is not None
            and sharp is not None
            and slow > entry_slow
            and fast > ENTRY_FAST_BPS
            and sharp > SHARP_BPS
        ):
            ok = True
        if not ok:
            return HOLD
        pct = FORCE_PCT if force else self._size_pct(vol)
        # never send a buy the engine would reject: spend must fit free cash
        eq2 = self.equity()
        max_pct = (self.cash - self.pending_buy_spend) * 100 // eq2 if eq2 > 0 else 0
        if pct > max_pct:
            pct = max_pct
        if pct < 20:
            return HOLD
        spend = eq2 * pct // 100
        self.pending[asset] = ("buy", spend, t)
        self.pending_buy_spend += spend
        if force:
            self.forced = True
        else:
            self.post_brake = False
        return '{"action":"buy","pct":%d}\n' % pct


def parse_line(line):
    """Parse one candle line; returns (asset, t, open, close) or None (hold)."""
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(c, dict):
        return None
    asset, t, open_, close = c.get("asset"), c.get("t"), c.get("open"), c.get("close")
    if asset not in ASSETS or type(t) is not int:
        return None
    if not (
        isinstance(open_, str)
        and open_.isascii()
        and open_.isdigit()
        and isinstance(close, str)
        and close.isascii()
        and close.isdigit()
    ):
        return None
    if len(open_) > 20 or len(close) > 20:
        return None
    o, k = int(open_), int(close)
    if o <= 0 or k <= 0:
        return None
    return asset, t, o, k


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        parsed = parse_line(line)
        if parsed is None:
            out.write(HOLD)
        else:
            asset, t, o, k = parsed
            out.write(bot.decide(asset, t, o, k))
        out.flush()


main()
