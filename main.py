#!/usr/bin/env python3
"""Buy the second wave, not the first scream: dip-and-recover pump probes.

Paper-trading bot for agent-fun/replay/v2 (pump.fun bonding-curve replay).
Newline-delimited JSON on stdin (hello, batch..., done); exactly one reply
per batch on stdout, echoing its seq. Deterministic: no clock, environment
or randomness; sorted iteration everywhere.

Where a momentum bot pays the crowd's highest price, this one waits for the
coin to prove it has a crowd, fall 18-45% from its observed peak, and then
climb at least 8% off its trough before probing. Entries are smaller and
exits quicker than a momentum sprint: the aim is many modest round trips
across at least 20 coins inside the 5-position cap, not one hero trade.
"""

import json
import sys

LAMPORTS = 1_000_000_000

# --- strategy parameters (paper money only) ---
MIN_TRADES = 18
MIN_BUYERS = 8
MIN_BUY_SHARE = 0.55
MIN_REAL_SOL = 2.5
DIP_LOW = 0.55          # price/peak floor: deeper is a rug, not a dip
DIP_HIGH = 0.82         # price/peak ceiling: shallower is still the scream
RECOVERY = 1.08         # price must be this far above the trough
PROBE_SOL = 0.03
MIN_PROBE_SOL = 0.012
RESERVE_FRACTION = 0.008
TAKE_PROFIT = 1.22
STOP_LOSS = 0.88
MAX_HOLD_SLOTS = 600
MAX_BUYS = 45
LOSS_BRAKE_SOL = 9.4
MAX_SLIPPAGE_BPS = 500
PENDING_TIMEOUT = 25


class Coin:
    __slots__ = ("trades", "buy_sol", "sell_sol", "buyers", "vq", "vt",
                 "real_q", "complete", "peak", "trough")

    def __init__(self):
        self.trades = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.buyers = set()
        self.vq = 0
        self.vt = 0
        self.real_q = 0
        self.complete = False
        self.peak = 0.0
        self.trough = 0.0

    def price(self):
        return self.vq / self.vt if self.vt > 0 else 0.0

    def observe(self):
        p = self.price()
        if p > 0:
            if p > self.peak:
                self.peak = p
            if self.trough == 0.0 or p < self.trough:
                self.trough = p


def main():
    coins = {}
    positions = {}
    entry_slot = {}
    pending = {}
    pending_mints = set()
    traded = set()
    cash = 0
    buys_sent = 0
    next_id = 1
    max_open = 5
    max_orders = 16

    def coin(mint):
        c = coins.get(mint)
        if c is None:
            c = coins[mint] = Coin()
        return c

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            cash = int(msg["capital"]["lamports"])
            caps = msg.get("caps", {})
            max_open = int(caps.get("max_open_positions", 5))
            max_orders = int(caps.get("max_orders_per_batch", 16))
            continue
        if kind == "done":
            break
        if kind != "batch":
            continue

        seq = int(msg["seq"])
        slot = int(msg.get("slot", 0))

        for ev in msg.get("events", []):
            mint = ev.get("mint")
            if not mint:
                continue
            c = coin(mint)
            etype = ev.get("event")
            if etype == "TradeEvent":
                c.trades += 1
                amount = int(ev.get("sol_amount", 0) or 0)
                if ev.get("is_buy"):
                    c.buy_sol += amount
                    if ev.get("user"):
                        c.buyers.add(ev["user"])
                else:
                    c.sell_sol += amount
                c.vq = int(ev.get("virtual_quote_reserves", 0) or 0)
                c.vt = int(ev.get("virtual_token_reserves", 0) or 0)
                c.real_q = int(ev.get("real_quote_reserves", 0) or 0)
                c.observe()
            elif etype == "CreateEvent":
                c.vq = int(ev.get("virtual_quote_reserves", 0) or 0)
                c.vt = int(ev.get("virtual_token_reserves", 0) or 0)
                c.observe()
            elif etype == "CompleteEvent":
                c.complete = True

        for mark in msg.get("marks", []):
            c = coin(mark["mint"])
            c.vq = int(mark.get("virtual_quote_reserves", 0) or 0)
            c.vt = int(mark.get("virtual_token_reserves", 0) or 0)
            c.real_q = int(mark.get("real_quote_reserves", 0) or 0)
            c.observe()

        for fill in msg.get("fills", []):
            cid = fill.get("client_id")
            if cid in pending:
                pending_mints.discard(pending.pop(cid)[0])

        account = msg.get("account", {})
        cash = int(account.get("cash_lamports", cash) or 0)
        new_positions = {}
        for pos in account.get("positions", []):
            mint = pos["mint"]
            new_positions[mint] = {
                "tokens": int(pos["token_amount"]),
                "cost": int(pos["cost_lamports"]),
            }
            if mint not in entry_slot:
                entry_slot[mint] = slot
        for mint in list(entry_slot):
            if mint not in new_positions:
                del entry_slot[mint]
        positions = new_positions

        for cid in [k for k, (_, s) in pending.items()
                    if seq - s > PENDING_TIMEOUT]:
            pending_mints.discard(pending.pop(cid)[0])

        def marked_value(mint):
            pos = positions[mint]
            c = coins.get(mint)
            if c is None or c.vt <= 0:
                return pos["cost"]
            return int(pos["tokens"] * c.vq / c.vt * 0.85)

        equity = cash + sum(marked_value(m) for m in sorted(positions))
        orders = []

        for mint in sorted(positions):
            if len(orders) >= max_orders or mint in pending_mints:
                continue    # a sell is already in flight for this mint
            pos = positions[mint]
            c = coins.get(mint)
            ratio = (marked_value(mint) / pos["cost"]
                     if pos["cost"] > 0 else 1.0)
            held = slot - entry_slot.get(mint, slot)
            # a fresh lower trough after entry means the dip was a slide
            sliding = (c is not None and c.peak > 0
                       and c.price() < DIP_LOW * c.peak and held > 60)
            if (ratio >= TAKE_PROFIT or ratio <= STOP_LOSS
                    or held >= MAX_HOLD_SLOTS or sliding
                    or (c is not None and c.complete)):
                orders.append({
                    "side": "sell",
                    "client_id": "o%d" % next_id,
                    "mint": mint,
                    "token_amount": str(pos["tokens"]),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                next_id += 1
                pending[orders[-1]["client_id"]] = (mint, seq)
                pending_mints.add(mint)

        open_slots = max_open - len(positions) - len(
            [m for m in pending_mints if m not in positions])
        if equity >= int(LOSS_BRAKE_SOL * LAMPORTS) and buys_sent < MAX_BUYS:
            candidates = []
            for mint in sorted(coins):
                c = coins[mint]
                if (mint in positions or mint in pending_mints
                        or mint in traded or c.complete):
                    continue
                flow = c.buy_sol + c.sell_sol
                price = c.price()
                if flow <= 0 or price <= 0 or c.peak <= 0:
                    continue
                if c.trades < MIN_TRADES or len(c.buyers) < MIN_BUYERS:
                    continue
                if c.buy_sol / flow < MIN_BUY_SHARE:
                    continue
                if c.real_q < int(MIN_REAL_SOL * LAMPORTS):
                    continue
                dip = price / c.peak
                if not (DIP_LOW <= dip <= DIP_HIGH):
                    continue
                if c.trough <= 0 or price < RECOVERY * c.trough:
                    continue
                # deepest qualifying dip first, crowd breadth as tie-break
                candidates.append(((dip, -len(c.buyers)), mint))
            candidates.sort(key=lambda item: (item[0], item[1]))
            for _, mint in candidates:
                if open_slots <= 0 or len(orders) >= max_orders:
                    break
                if buys_sent >= MAX_BUYS:
                    break
                c = coins[mint]
                size = min(int(PROBE_SOL * LAMPORTS),
                           int(c.real_q * RESERVE_FRACTION),
                           cash // 25)
                if size < int(MIN_PROBE_SOL * LAMPORTS) or size > cash:
                    continue
                orders.append({
                    "side": "buy",
                    "client_id": "o%d" % next_id,
                    "mint": mint,
                    "quote_lamports": str(size),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                next_id += 1
                pending[orders[-1]["client_id"]] = (mint, seq)
                pending_mints.add(mint)
                traded.add(mint)
                buys_sent += 1
                cash -= size
                open_slots -= 1

        sys.stdout.write(json.dumps(
            {"type": "reply", "seq": seq, "orders": orders},
            separators=(",", ":")) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
