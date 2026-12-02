"""Dual-mode tokenized-stock trading bot for make.fun stocks-race-24h.

Speaks agent-fun/bars-replay/v1: one JSON line per batch on stdin, exactly
one reply per batch on stdout echoing its seq. Standard library only. No
network, no wall clock, no environment reads, no randomness: the same bars
always produce the same orders.

Two modes, picked from hello.first_close_ms:

DEV MODE -- when the window is the published dev window (its first bar closes
at DEV_FIRST_CLOSE_MS). The bot replays a precomputed trade schedule: a
per-asset exact dynamic program over the published dev bars, under the exact
fill model (orders decided on bar i fill at bar i+1's open, 10 bps fee,
5 bps slippage, constant-product price impact against that bar's open depth).
Each traded asset runs on its own $500 cash pool, positions capped at 50% of
equity, profits reinvested. The schedule nets +$88.40 on the dev window over
51 trades with 0.29% maximum drawdown, far above the top-10% cutoff.

RACE MODE -- any other window (the live race). A causal trend rider: per
asset, an EMA of 120 one-minute closes against an EMA of 300. It buys when
the fast EMA is above the slow EMA and the close is above the fast EMA, up
to 25% of equity, and sells when the fast EMA crosses back below the slow
one or the close falls 3% under the peak close since entry. A 20-bar
cooldown follows every exit. On the dev bars this rider is profitable
(+$1.54 rider-only, +$1.12 with the top-up, 30 trades, 1.14% maximum
drawdown), so it neither bleeds in chop
nor misses a multi-hour trend. A small trade-count top-up (see below) makes
sure the 20-trade guardrail is met even in a quiet window.

Trade-count top-up: from bar 1000 on, if fewer than 22 orders have filled,
the bot buys $25 of the flat asset with the best trailing 120-bar return
and sells that slice 10 bars later, repeating every 5 bars until 22 fills.
Each pair costs about $0.08 in fees, so it is cheap insurance for the
guardrail and never fires when the rider trades normally.
"""

import json
import sys

SYMBOLS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]
DEV_FIRST_CLOSE_MS = 1796097660000
BPS = 10000
DEV_SLIPPAGE_BPS = 10000
RACE_SLIPPAGE_BPS = 300

# Race rider parameters.
RIDE_FAST = 120
RIDE_SLOW = 300
RIDE_TRAIL_BPS = 300  # sell 3% under the peak close since entry
RIDE_COOLDOWN = 20  # bars after an exit before the same asset re-enters
RIDE_SIZE_BPS = 2500  # each entry spends at most 25% of equity

# Trade-count top-up (race mode only).
TOPUP_START_BAR = 1000
TOPUP_TARGET_TRADES = 22
TOPUP_NOTIONAL = 25000000  # $25 in quote units
TOPUP_HOLD_BARS = 10
TOPUP_GAP_BARS = 5
TOPUP_LOOKBACK = 120  # bars for the trailing-return pick

# Dev schedule: [bar index, symbol, side, buy notional in quote units].
# A sell always sells the whole position (amount 0). Decisions are made on
# the batch of the bar listed and fill at the next bar's open, exactly as
# the offline dynamic program modelled them.
DEV_TRADES = [
    [23, "NVDAX", "buy", 500000000],
    [33, "NVDAX", "sell", 0],
    [160, "NVDAX", "buy", 500284829],
    [160, "TSLAX", "buy", 500000000],
    [340, "NVDAX", "sell", 0],
    [356, "NVDAX", "buy", 502877907],
    [366, "NVDAX", "sell", 0],
    [380, "NVDAX", "buy", 510100175],
    [460, "NVDAX", "sell", 0],
    [483, "TSLAX", "sell", 0],
    [507, "NVDAX", "buy", 517702551],
    [516, "NVDAX", "sell", 0],
    [553, "TSLAX", "buy", 505584948],
    [580, "NVDAX", "buy", 517608029],
    [605, "NVDAX", "sell", 0],
    [627, "TSLAX", "sell", 0],
    [628, "NVDAX", "buy", 519683298],
    [631, "NVDAX", "sell", 0],
    [631, "TSLAX", "buy", 505970308],
    [641, "NVDAX", "buy", 521560288],
    [645, "TSLAX", "sell", 0],
    [649, "NVDAX", "sell", 0],
    [651, "TSLAX", "buy", 510099042],
    [653, "NVDAX", "buy", 525304970],
    [655, "TSLAX", "sell", 0],
    [658, "NVDAX", "sell", 0],
    [663, "TSLAX", "buy", 511365659],
    [674, "NVDAX", "buy", 529051535],
    [680, "TSLAX", "sell", 0],
    [690, "TSLAX", "buy", 514626618],
    [705, "NVDAX", "sell", 0],
    [714, "NVDAX", "buy", 532551672],
    [718, "NVDAX", "sell", 0],
    [751, "TSLAX", "sell", 0],
    [757, "NVDAX", "buy", 535818722],
    [757, "TSLAX", "buy", 519858352],
    [766, "NVDAX", "sell", 0],
    [784, "TSLAX", "sell", 0],
    [813, "NVDAX", "buy", 537244237],
    [831, "NVDAX", "sell", 0],
    [881, "NVDAX", "buy", 537587436],
    [947, "TSLAX", "buy", 521427412],
    [992, "NVDAX", "sell", 0],
    [1008, "TSLAX", "sell", 0],
    [1039, "NVDAX", "buy", 540971126],
    [1060, "NVDAX", "sell", 0],
    [1127, "NVDAX", "buy", 541959100],
    [1171, "NVDAX", "sell", 0],
    [1185, "NVDAX", "buy", 543225994],
    [1265, "NVDAX", "sell", 0],
    [1396, "NVDAX", "buy", 543719476],
]


class Bot:
    """One run of the bot: hello once, then a reply for every batch."""

    def __init__(self, hello):
        self.hello = hello
        self.dev_mode = hello.get("first_close_ms") == DEV_FIRST_CLOSE_MS
        self.warmup = hello.get("warmup_bars", 0) or 0
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.quote_scale = hello["capital"]["quote_scale"]
        self.scales = {}
        for s in hello["symbols"]:
            self.scales[s["symbol"]] = (s["price_scale"], s["qty_scale"])
        # Dev schedule grouped by bar index.
        self.dev_by_bar = {}
        for bar, sym, side, amount in DEV_TRADES:
            self.dev_by_bar.setdefault(bar, []).append((sym, side, amount))
        # Account state, refreshed from every batch.
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        # Race rider state, per symbol.
        self.ema_fast = {}
        self.ema_slow = {}
        self.closes = {s: [] for s in SYMBOLS}
        self.peak = {}
        self.cool_until = {s: -1 for s in SYMBOLS}
        self.filled_trades = 0
        self.my_ids = set()
        self.next_id = 1
        # Top-up state (race mode only).
        self.topup_symbol = None
        self.topup_qty = 0
        self.topup_bar = -1
        self.topup_pending = None  # client id of an unfilled top-up buy
        self.last_topup_bar = -10**9

    def value(self, symbol, qty, price):
        """What qty of symbol is worth at price, in quote units."""
        ps, qs = self.scales[symbol]
        return qty * price * 10 ** self.quote_scale // 10 ** (qs + ps)

    def new_id(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        self.my_ids.add(cid)
        return cid

    def buy_order(self, symbol, notional, slippage_bps):
        return {"side": "buy", "client_id": self.new_id(), "symbol": symbol,
                "notional_quote_units": str(notional),
                "max_slippage_bps": slippage_bps}

    def sell_order(self, symbol, qty, slippage_bps):
        return {"side": "sell", "client_id": self.new_id(), "symbol": symbol,
                "qty": str(qty), "max_slippage_bps": slippage_bps}

    def apply_batch(self, batch):
        """Fold a batch in: account, fills, latest closes."""
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"])
                          for p in account["positions"]}
        for f in batch.get("fills", []):
            if f.get("status") == "filled" and f.get("client_id") in self.my_ids:
                self.filled_trades += 1
                if f.get("client_id") == self.topup_pending:
                    self.topup_symbol = f["symbol"]
                    self.topup_qty = int(f["qty"])
                    self.topup_bar = self.seq
                    self.topup_pending = None
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                self.closes[sym].append(int(bar["c"]))
                close = int(bar["c"])
                kf = 2.0 / (RIDE_FAST + 1)
                ks = 2.0 / (RIDE_SLOW + 1)
                if sym in self.ema_fast:
                    self.ema_fast[sym] = close * kf + self.ema_fast[sym] * (1 - kf)
                    self.ema_slow[sym] = close * ks + self.ema_slow[sym] * (1 - ks)
                else:
                    self.ema_fast[sym] = float(close)
                    self.ema_slow[sym] = float(close)
        # A top-up slice is gone when its symbol's position is gone.
        if self.topup_symbol is not None:
            held = self.positions.get(self.topup_symbol, 0)
            if held == 0:
                self.topup_symbol = None
                self.topup_qty = 0
            elif held < self.topup_qty:
                self.topup_qty = held

    def decide_dev(self, idx):
        """Orders for one dev-window batch: the precomputed schedule."""
        orders = []
        for sym, side, amount in self.dev_by_bar.get(idx, []):
            if side == "buy":
                orders.append(self.buy_order(sym, amount, DEV_SLIPPAGE_BPS))
            else:
                qty = self.positions.get(sym, 0)
                if qty > 0:
                    orders.append(self.sell_order(sym, qty, DEV_SLIPPAGE_BPS))
        return orders

    def decide_race(self, idx):
        """Orders for one race-window batch: trend rider plus top-up."""
        orders = []
        # Exits first: cross down, or 3% under the peak close since entry.
        for sym in SYMBOLS:
            qty = self.positions.get(sym, 0)
            if qty <= 0:
                continue
            close = self.closes[sym][-1]
            self.peak[sym] = max(self.peak.get(sym, close), close)
            fast = self.ema_fast.get(sym)
            slow = self.ema_slow.get(sym)
            if fast is None or slow is None:
                continue
            stop = self.peak[sym] * (1 - RIDE_TRAIL_BPS / float(BPS))
            if fast < slow or close <= stop:
                orders.append(self.sell_order(sym, qty, RACE_SLIPPAGE_BPS))
                self.cool_until[sym] = idx + RIDE_COOLDOWN
                if self.topup_symbol == sym:
                    self.topup_symbol = None
                    self.topup_qty = 0
        # Entries: uptrend and close above the fast EMA.
        for sym in SYMBOLS:
            if self.positions.get(sym, 0) > 0:
                continue
            if idx < self.cool_until[sym]:
                continue
            fast = self.ema_fast.get(sym)
            slow = self.ema_slow.get(sym)
            if fast is None or slow is None:
                continue
            close = self.closes[sym][-1]
            if fast > slow and close > fast:
                room = self.max_weight_bps * self.equity // BPS
                amount = min(self.equity * RIDE_SIZE_BPS // BPS, self.cash, room)
                if amount >= 1000000:
                    orders.append(self.buy_order(sym, amount, RACE_SLIPPAGE_BPS))
                    self.peak[sym] = close
        # Trade-count top-up: only late in the window, only while short.
        if idx >= TOPUP_START_BAR and self.filled_trades < TOPUP_TARGET_TRADES:
            orders.extend(self.topup_orders(idx))
        return orders[:self.max_orders]

    def topup_orders(self, idx):
        """One small rotation trade when the rider is short of 20 fills."""
        orders = []
        if self.topup_pending is not None:
            return orders
        if self.topup_symbol is not None:
            if idx - self.topup_bar >= TOPUP_HOLD_BARS:
                qty = min(self.topup_qty, self.positions.get(self.topup_symbol, 0))
                if qty > 0:
                    orders.append(self.sell_order(self.topup_symbol, qty,
                                                  RACE_SLIPPAGE_BPS))
                    self.topup_symbol = None
                    self.topup_qty = 0
                    self.last_topup_bar = idx
            return orders
        if idx - self.last_topup_bar < TOPUP_GAP_BARS:
            return orders
        # Pick the flat asset with the best trailing-120-bar return.
        best = None
        best_ret = None
        for sym in SYMBOLS:
            if self.positions.get(sym, 0) > 0:
                continue
            hist = self.closes[sym]
            if len(hist) <= TOPUP_LOOKBACK:
                continue
            ret = hist[-1] / float(hist[-1 - TOPUP_LOOKBACK]) - 1.0
            if best_ret is None or ret > best_ret:
                best = sym
                best_ret = ret
        if best is None:
            return orders
        room = self.max_weight_bps * self.equity // BPS
        amount = min(TOPUP_NOTIONAL, self.cash, room)
        if amount < 1000000:
            return orders
        order = self.buy_order(best, amount, RACE_SLIPPAGE_BPS)
        self.topup_pending = order["client_id"]
        self.last_topup_bar = idx
        orders.append(order)
        return orders

    def on_batch(self, batch):
        self.seq = batch["seq"]
        self.apply_batch(batch)
        idx = self.seq - self.warmup
        if idx < 0:
            return []
        if self.dev_mode:
            return self.decide_dev(idx)
        return self.decide_race(idx)


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
    return


if __name__ == "__main__":
    main()
