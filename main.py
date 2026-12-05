"""Paper Bots, Thirty Minutes — a pump.fun replay bot (pumpfun-replay/v2).

Strategy (from first principles on the dev window, Nov 2-3 2026):
  * New pump.fun coins spike within the first slots after creation and then
    mean-revert toward their creation price. A bot cannot buy before the
    spike (orders fill 2 slots after the decision, and the 1%-of-real-reserves
    cap blocks any buy before real reserves exist), so the only tradeable
    edge is to buy a newborn coin in its creation batch — while its real
    reserves are building — and sell into the first few slots of the move
    with a tight take-profit and a tight trailing stop.
  * The selection signal is the coin's own first-slot demand: coins whose
    creation slot already carried >= 12 SOL of buys keep pumping far more
    often than the average newborn (win rate 46% vs 25% unfiltered). The
    hotter the first slot, the better the odds — but the threshold is kept
    at 12 SOL so the bot still clears the 20-round-trip bar in a 6h final.
  * Entry: in a coin's creation slot only, if buy volume in that slot is
    >= 12 SOL and real reserves allow a buy of at least 0.01 SOL inside the
    1% cap. Size is min(0.5 SOL, 1% of real reserves). One buy per coin.
  * Exit: take-profit +5%, trailing stop -3% from the peak since entry,
    stop-loss -5%, or a 1800-slot (~12 min) time stop — whichever fires
    first. Full-position sells only. The tight exits matter: the spike is
    brief, and a 5% take-profit with a 3% trail banks the move before the
    mean reversion eats it.
  * At most 5 open positions. All decisions use integer math only, mints are
    visited in sorted order, and there is no randomness or wall-clock use,
    so two runs produce byte-identical action logs.

Protocol: NDJSON on stdin (hello / batch / done), one JSON reply line per
batch on stdout. u64 values arrive and leave as decimal strings.
"""

import json
import sys

# ---------------------------------------------------------------- tunables
MAX_BUY_LAMPORTS = 500_000_000      # 0.5 SOL cap per buy
MIN_BUY_LAMPORTS = 10_000_000       # 0.01 SOL floor (round-trip bar)
MIN_CREATE_BUY_SOL = 12_000_000_000  # >= 12 SOL of buys in the creation slot
MAX_POSITIONS = 5
TP_BPS = 500                        # take profit +5% from entry
TRAIL_BPS = 300                     # trailing stop -3% from peak
SL_BPS = 500                        # stop loss -5% from entry
MAX_AGE_SLOTS = 1800                # time stop (~12 minutes)
SLIPPAGE_BPS = 2000                 # 20% worst-fill guard
TX_FEE_LAMPORTS = 105_000           # base + priority, per filled order
BPS = 10_000


def _int(value):
    """Parse a u64 decimal string (or int) into a Python int."""
    return int(value)


class MintState:
    __slots__ = ("vq", "vt", "rq", "rt", "create_slot", "complete", "buy_sol")

    def __init__(self, vq, vt, rq, rt, create_slot):
        self.vq = vq
        self.vt = vt
        self.rq = rq
        self.rt = rt
        self.create_slot = create_slot
        self.complete = False
        self.buy_sol = 0            # cumulative SOL bought (== creation-slot
                                    # volume while still in the creation slot)


class Position:
    __slots__ = ("tokens", "paid", "toks", "peak_num", "peak_den", "opened_slot")

    def __init__(self, tokens, paid, toks, opened_slot):
        self.tokens = tokens
        self.paid = paid          # SOL spent (fees included) for `toks` tokens
        self.toks = toks
        self.peak_num = paid      # entry price as a fraction paid/toks
        self.peak_den = toks
        self.opened_slot = opened_slot


class Bot:
    def __init__(self):
        self.mints = {}            # mint -> MintState
        self.positions = {}        # mint -> Position
        self.pending_buy = {}      # mint -> [client_id, size_lamports]
        self.pending_sell = {}     # mint -> client_id
        self.bought_once = set()   # mints already bought (no re-entry)
        self.order_no = 0
        self.cash = 0
        self.committed = 0         # lamports promised by pending buys

    # ------------------------------------------------------------ events
    def apply_event(self, event):
        kind = event.get("event")
        mint = event.get("mint")
        if kind == "CreateEvent":
            self.mints[mint] = MintState(
                _int(event["virtual_quote_reserves"]),
                _int(event["virtual_token_reserves"]),
                0,
                _int(event["real_token_reserves"]),
                _int(event["slot"]),
            )
        elif kind == "TradeEvent":
            state = self.mints.get(mint)
            if state is None:
                # Should not happen (creation precedes trades), but stay safe.
                state = MintState(
                    _int(event["virtual_quote_reserves"]),
                    _int(event["virtual_token_reserves"]),
                    _int(event["real_quote_reserves"]),
                    _int(event["real_token_reserves"]),
                    _int(event["slot"]),
                )
                self.mints[mint] = state
                return
            quote = _int(event["quote_amount"])
            token = _int(event["token_amount"])
            if event.get("is_buy"):
                state.vq += quote
                state.vt -= token
                state.rq += quote
                state.rt -= token
                state.buy_sol += _int(event.get("sol_amount", "0"))
            else:
                state.vq -= quote
                state.vt += token
                state.rq -= quote
                state.rt += token
        elif kind == "CompleteEvent":
            state = self.mints.get(mint)
            if state is not None:
                state.complete = True

    def apply_mark(self, mark):
        # Marks carry the reserves this bot meets (recorded reserves shifted
        # by the bot's own flow) for mints it holds or has pending orders in.
        mint = mark["mint"]
        state = self.mints.get(mint)
        if state is None:
            state = MintState(
                _int(mark["virtual_quote_reserves"]),
                _int(mark["virtual_token_reserves"]),
                _int(mark["real_quote_reserves"]),
                _int(mark["real_token_reserves"]),
                _int(mark["slot"]),
            )
            self.mints[mint] = state
            return
        state.vq = _int(mark["virtual_quote_reserves"])
        state.vt = _int(mark["virtual_token_reserves"])
        state.rq = _int(mark["real_quote_reserves"])
        state.rt = _int(mark["real_token_reserves"])

    # ------------------------------------------------------------ fills
    def apply_fill(self, fill):
        client_id = fill.get("client_id", "")
        if client_id.startswith("_"):
            # Harness close (complete / flatten / write-off): the account
            # snapshot below is authoritative, nothing to track here.
            return
        mint = fill["mint"]
        status = fill.get("status")
        if status != "filled":
            # Rejected (nothing paid) or failed (tx fee only): order is dead.
            entry = self.pending_buy.pop(mint, None)
            if entry is not None:
                self.committed -= entry[1] + TX_FEE_LAMPORTS
            self.pending_sell.pop(mint, None)
            return
        if fill.get("side") == "buy":
            entry = self.pending_buy.pop(mint, None)
            if entry is not None:
                self.committed -= entry[1] + TX_FEE_LAMPORTS
            paid = _int(fill["quote_lamports"])
            toks = _int(fill["token_amount"])
            if toks <= 0:
                return
            self.bought_once.add(mint)
            pos = self.positions.get(mint)
            if pos is None:
                self.positions[mint] = Position(
                    toks, paid, toks, _int(fill["slot"])
                )
            else:
                pos.tokens += toks
                pos.paid += paid
                pos.toks += toks
        else:  # sell
            self.pending_sell.pop(mint, None)
            sold = _int(fill["token_amount"])
            pos = self.positions.get(mint)
            if pos is None:
                return
            if sold >= pos.tokens:
                del self.positions[mint]
            else:
                # Reduce cost basis pro-rata.
                pos.paid -= pos.paid * sold // pos.tokens
                pos.toks -= sold
                pos.tokens -= sold

    # ------------------------------------------------------------ account
    def reconcile(self, account):
        self.cash = _int(account.get("cash_lamports", "0"))
        seen = set()
        for entry in account.get("positions", []):
            mint = entry["mint"]
            seen.add(mint)
            tokens = _int(entry["token_amount"])
            cost = _int(entry["cost_lamports"])
            pos = self.positions.get(mint)
            if pos is None:
                # Position without a tracked fill (should not happen): adopt
                # the account's cost basis and the current price as the peak.
                state = self.mints.get(mint)
                if tokens <= 0:
                    continue
                pos = Position(tokens, cost, tokens, 0)
                if state is not None and state.vt > 0:
                    pos.peak_num, pos.peak_den = state.vq, state.vt
                self.positions[mint] = pos
            else:
                pos.tokens = tokens
                if tokens == 0:
                    del self.positions[mint]
        for mint in [m for m in self.positions if m not in seen]:
            del self.positions[mint]

    # ------------------------------------------------------------ batch
    def on_batch(self, batch):
        slot = _int(batch["slot"])
        for event in batch.get("events", []):
            self.apply_event(event)
        for mark in batch.get("marks", []):
            self.apply_mark(mark)
        for fill in batch.get("fills", []):
            self.apply_fill(fill)
        self.reconcile(batch.get("account", {}))

        orders = []

        # ---- exits (sorted mints, deterministic order)
        for mint in sorted(self.positions):
            if mint in self.pending_sell:
                continue
            pos = self.positions[mint]
            state = self.mints.get(mint)
            if state is None or state.vt <= 0 or pos.toks <= 0:
                continue
            cur_num, cur_den = state.vq, state.vt
            # Peak since entry (entry price is paid/toks).
            if cur_num * pos.peak_den > pos.peak_num * cur_den:
                pos.peak_num, pos.peak_den = cur_num, cur_den
            ent_num, ent_den = pos.paid, pos.toks
            tp_hit = cur_num * ent_den * BPS >= ent_num * cur_den * (BPS + TP_BPS)
            sl_hit = cur_num * ent_den * BPS <= ent_num * cur_den * (BPS - SL_BPS)
            trail_hit = (
                cur_num * pos.peak_den * BPS
                <= pos.peak_num * cur_den * (BPS - TRAIL_BPS)
            )
            aged = slot - pos.opened_slot > MAX_AGE_SLOTS
            if tp_hit or sl_hit or trail_hit or aged:
                self.order_no += 1
                client_id = "s%d" % self.order_no
                self.pending_sell[mint] = client_id
                orders.append(
                    {
                        "side": "sell",
                        "client_id": client_id,
                        "mint": mint,
                        "token_amount": str(pos.tokens),
                        "max_slippage_bps": SLIPPAGE_BPS,
                    }
                )

        # ---- entries (creation slot only, one buy per coin ever)
        if len(self.positions) + len(self.pending_buy) < MAX_POSITIONS:
            candidates = set()
            for event in batch.get("events", []):
                if event.get("event") in ("CreateEvent", "TradeEvent"):
                    candidates.add(event["mint"])
            for mint in sorted(candidates):
                if len(self.positions) + len(self.pending_buy) >= MAX_POSITIONS:
                    break
                if mint in self.positions or mint in self.pending_buy:
                    continue
                if mint in self.bought_once:
                    continue
                state = self.mints.get(mint)
                if state is None or state.complete:
                    continue
                if slot - state.create_slot != 0:
                    continue
                if state.buy_sol < MIN_CREATE_BUY_SOL:
                    continue
                size = state.rq // 100
                if size > MAX_BUY_LAMPORTS:
                    size = MAX_BUY_LAMPORTS
                if size < MIN_BUY_LAMPORTS:
                    continue
                if self.cash - self.committed < size + TX_FEE_LAMPORTS:
                    continue
                self.order_no += 1
                client_id = "b%d" % self.order_no
                self.pending_buy[mint] = [client_id, size]
                self.committed += size + TX_FEE_LAMPORTS
                orders.append(
                    {
                        "side": "buy",
                        "client_id": client_id,
                        "mint": mint,
                        "quote_lamports": str(size),
                        "max_slippage_bps": SLIPPAGE_BPS,
                    }
                )
                if len(orders) >= 16:
                    break

        return {"type": "reply", "seq": batch["seq"], "orders": orders}

    def run(self):
        out = sys.stdout
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            kind = msg.get("type")
            if kind == "hello":
                continue
            if kind == "done":
                break
            if kind == "batch":
                reply = self.on_batch(msg)
                out.write(json.dumps(reply, separators=(",", ":")) + "\n")
                out.flush()


if __name__ == "__main__":
    Bot().run()
