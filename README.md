# Paper Bots, Thirty Minutes

A paper-trading bot for the make.fun pumpfun-replay/v2 bounty: thirty minutes
of pump.fun chain data, 10 SOL of paper capital, one $2 prize for the highest
net PnL.

## Strategy

New pump.fun coins spike within the first slots after creation and then
mean-revert toward their creation price. A bot cannot buy before the spike
(orders fill two slots after the decision, and the 1%-of-real-reserves cap
blocks any buy before real reserves exist), so the tradeable edge is to buy a
newborn coin in its creation batch — while its real reserves are building —
and sell into the first few slots of the move with a tight take-profit and a
tight trailing stop.

- **Entry:** in a coin's creation slot only, if buy volume in that slot is
  at least 12 SOL and real reserves allow a buy of at least 0.01 SOL inside
  the 1% cap. Size is `min(0.5 SOL, 1% of real reserves)`. One buy per coin.
  The 12 SOL first-slot filter is the selection edge: coins with that much
  immediate demand keep pumping far more often than the average newborn.
- **Exit:** take-profit +5%, trailing stop −3% from the peak since entry,
  stop-loss −5%, or a 1800-slot (~12 minute) time stop — whichever fires
  first. Full-position sells only.
- **Risk:** at most 5 open positions. All decisions use integer math only,
  mints are visited in sorted order, and there is no randomness or
  wall-clock use, so two runs produce byte-identical action logs.

## Files

- `main.py` — the bot (Python 3.13, standard library only). Reads the
  `agent-fun/replay/v2` NDJSON protocol on stdin and writes one JSON reply
  line per batch on stdout.
- `STRATEGY.md` — the full strategy write-up (this file's parent document
  is the README; the detailed reasoning lives here).

## Run it

```sh
python3 main.py < harness.ndjson
```

## make.fun

[![bounty](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b.svg)](https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![rank](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/Kroco365/paper-bots-replay-30min/rank.svg)](https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![reward](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/Kroco365/paper-bots-replay-30min/reward.svg)](https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
