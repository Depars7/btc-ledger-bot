# Strategy

Long-only relative-momentum bot trading ETH, SOL and RAY against BTC
(cash is BTC). One decision per candle line, lockstep.

## Entry

An asset is bought only when it is the strongest asset by slow momentum per
unit of volatility, its 2-hour return exceeds +1.75%, its 90-minute return
also exceeds +1.75% (freshness gate, v2: the move must still be sharp in the
last 90 minutes — a 2-hour return can stay above the bar on a rally that has
already gone stale), and its 8-hour return is positive. Only one position is
held at a time. Size is 80% of total
holdings when recent volatility is low, 60% mid, 40% high, and is clamped so
the spend never exceeds free BTC cash. No entry before 33 closes of history,
none from step 272, none after the flatten step.

## Exit

Sell 100% when the 8-hour momentum turns negative, on a 2-hour crash below
-3%, when own equity falls 3% below its peak (drawdown brake: sell all, no
entries for 24 steps, then re-entry needs +1% extra slow momentum), or at
the final flatten (step 283). No trailing stop: it was tested and exits
mid-rally on ordinary chop. No re-entry for 8 steps after any sell.

## Forced trade

If no trade has filled by step 192, buy 20% of the strongest asset, so the
entry always clears the one-filled-trade bar for prize eligibility.

## Determinism

Pure integer math, no randomness, no clock, no network, no logging to
stdout. Every line is answered with exactly one JSON decision.
Malformed lines are answered with a hold.
