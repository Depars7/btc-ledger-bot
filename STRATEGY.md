# Strategy (v3) — "Leader Rotation, full size"

Long-only bot trading ETH, SOL and RAY against BTC (cash is BTC).
One decision per candle line, lockstep. Pure integer math, no
randomness, no clock, no network, no logging to stdout. Every line
is answered with exactly one JSON decision; malformed lines are
answered with a hold.

## Rules

Constants: WARM=12, LOOK=34, MARGIN=3.3%, STOP=5.2%, COOL=8,
MINRET=1.4%, CHECK=4, FORCE=96, LAST_BUY=276.

The bot keeps its own ledger mirroring the engine (integer
arithmetic in pBTC, 10^12): a pending order fills at the open of
that asset's next candle only if that candle is exactly one step
later (t + 900000 ms); otherwise the order is discarded. Fee 0.3%
on fills. Returns are 34-candle returns in integer basis points.

Per row (asset `a`), in order:

1. Settle `a`'s pending order (fill on the exact next candle, else
   discard). Store the close. If `a` has 12 or fewer closes: hold.
2. Compute r[x] for every asset with at least 2 closes.
3. Holding `a` (no sell pending): update the trailing high
   `hi = max(hi, close)`. If `close < hi * (1 - 5.2%)`: no entries
   for 8 steps (`until = t + 8`), sell 100%. Else, on steps where
   `t % 4 == 0`, if another asset leads `a` by more than 3.3%:
   set `want` to that asset, sell 100%. Else hold.
4. Holding another asset, any order pending, or `t > 276`: hold.
5. `want == a`: clear `want`, set `hi = close`, buy 100%.
6. `t < until` or `want` set for another asset: hold. (`want`
   expires after 4 steps with no row of the wanted asset.)
7. `a` is the return leader and (`r[a] > 1.4%`, or nothing has ever
   filled and `t > 96`): set `hi = close`, buy 100%.
8. Else hold.

One position at a time, always full size (buy/sell pct 100). No
flatten step in the bot: the engine sells everything automatically
at the final close.

## Why this shape

Only ranks 1–3 pay ($30/$14/$6), and the prize window is the
unseen final 288 candles — so the design optimises the upper tail,
not the average. Full size plus rotation into the strongest asset
maximises the chance of a very high score when a trend runs; the
trailing stop caps a single holding's give-back; the forced buy
after step 96 guarantees at least one filled trade (prize
eligibility needs one).

## Risks, stated honestly

- **Sideways markets lose more often.** On synthetic paths (2000
  runs per regime, not real market data) v3's median is below the
  v2-style bot's in random-walk and mean-revert regimes (0.89 vs
  0.94), and its chance of a >1.15 score there is under 1%.
  Rotation at full size pays the 0.3% fee and whipsaw on every
  switch.
- **The upper tail is the whole bet.** In trending synthetic
  regimes v3 reaches >1.15 in 36% of runs (vs 22% for the old
  bot) with p99 2.00 (vs 1.63). If the final window does not
  trend, v3 is likely to place below v2.
- **Parameters were not re-tuned to the practice window.**
  Only 288 practice candles exist; tuning to them would be
  overfitting. The constants above are the brief's, unchanged.
- **No replay/hindsight mode.** The optional practice-window
  replay mode was deliberately left out: it would only inflate
  the practice score, which does not count for prizes.
