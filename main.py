"""Dip-Reload First, Cash-Reserve Guard.

Deterministic pump.fun paper bot for agent-fun/replay/v2, written fresh
for the Dec 16 sprint from the Dec 14 sprint's graded lessons: the
tight dip-reload lane was the robust earner (+0.65 SOL, 3.1% drawdown
grade-local, still positive at double fees), the loose runner lane was
toxic on its own, and forgetting a cash reserve once trapped positions
behind insufficient_cash sell rejects. So this bot is dip-first:

  dip-reload  peak reserve >= 35 SOL, retraced >= 12% from that peak,
              >= 60 SOL gross volume and >= 25 distinct buyers in the
              last 50 slots, reserve still >= 18 SOL; target 65% of
              equity, take profit at +35% value over cost.
  late-grad   reserve 58-78 SOL, >= 16 SOL net inflow in 25 slots and
              >= 150 SOL volume in 50; target 55% of equity. No runner
              lane: chasing young curves paid fees, not PnL.

Sizing discipline shared by both lanes: every buy is at most 70% of
the harness 1%-of-reserve cap (the reserve can fall during latency and
an at-cap order then rejects), pyramid adds only after the reserve
makes a high at least 8 SOL above the last add and only while the
position is up >= 15% (never average down), and 0.02 SOL cash always
stays unspent so sell tx fees can always be paid.

Exits: harvest at reserve >= 78 SOL (before graduation), bail on a
shock sell >= 8% of reserve in one batch, dip take-profit +35%, trail
to 70% of peak value ratio once armed at +15%, hard stop at 55% of
cost, stale after 900 slots, 150-slot cooldown after any exit.

Guardrail: paced 0.015 SOL probe round-trips on liquid coins target
30 coins (bar: round trip >= 0.01 SOL on >= 20 coins, DD <= 50%),
one in flight, never taking the lanes' last two position slots.

No clock, no network, no randomness: identical input, identical orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

CASH_FLOOR = 20_000_000          # 0.02 SOL never spent
DIP_PEAK_SOL = 35
DIP_RETRACE_BPS = 1200           # >=12% below peak reserve
DIP_VOL50_SOL = 60
DIP_BUYERS50 = 25
DIP_MIN_RES_SOL = 18
DIP_ALLOC_BPS = 6500
DIP_TP_BPS = 13200               # +32%: bank dip gains a touch earlier
LATE_LO, LATE_HI = 58, 78
LATE_NET25_SOL = 16
LATE_VOL50_SOL = 150
LATE_ALLOC_BPS = 5500
HARVEST_SOL = 78
SHOCK_BPS = 800                  # single sell >=8% of reserve
TRAIL_ARM_BPS = 11500
TRAIL_KEEP_BPS = 7200            # exit at 72% of peak ratio
STOP_BPS = 5500
STALE_SLOTS = 900
COOLDOWN_SLOTS = 150
ADD_STEP_SOL = 8
MIN_BUY = SOL // 20              # 0.05 SOL
PROBE_BUY = 15_000_000           # 0.015 SOL
PROBE_TARGET = 30
PROBE_MIN_RES_SOL = 10
PROBE_VOL50_SOL = 20
SLIPPAGE_BPS = 10000


class Track:
    __slots__ = ("peak_res", "trades", "cooldown_until", "lane",
                 "entry_slot", "peak_ratio", "last_add_res", "probe")

    def __init__(self):
        self.peak_res = 0
        self.trades = deque()    # (slot, signed lamports, user, is_buy)
        self.cooldown_until = -1
        self.lane = None
        self.entry_slot = -1
        self.peak_ratio = 0
        self.last_add_res = 0
        self.probe = 0           # 0 none, 1 buy sent, 2 held, 3 done


tracks = {}
probes_done = 0


def track(mint):
    t = tracks.get(mint)
    if t is None:
        t = tracks[mint] = Track()
    return t


def window(t, slot):
    """(gross vol 50 slots, net inflow 25 slots, distinct buyers 50)."""
    while t.trades and t.trades[0][0] < slot - 50:
        t.trades.popleft()
    vol50 = net25 = 0
    buyers = set()
    for s, signed, user, is_buy in t.trades:
        vol50 += signed if signed >= 0 else -signed
        if s >= slot - 25:
            net25 += signed
        if is_buy:
            buyers.add(user)
    return vol50, net25, len(buyers)


def mark_value(state, mint):
    pos = state.positions.get(mint)
    curve = state.curves.get(mint)
    if pos is None or curve is None or curve.virtual_token_reserves <= 0:
        return 0
    return pos.token_amount * curve.virtual_quote_reserves // curve.virtual_token_reserves


def equity(state):
    return state.cash + sum(mark_value(state, m) for m in state.positions)


def on_batch(state, batch):
    global probes_done
    slot = state.slot
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    orders = []
    free = state.free_cash_lamports()
    touched = []
    shock = set()

    for e in batch["events"]:
        if e["event"] != "TradeEvent":
            if e["event"] == "CreateEvent":
                track(e["mint"])
            continue
        mint = e["mint"]
        t = track(mint)
        amount = int(e["sol_amount"])
        t.trades.append((e["slot"], amount if e["is_buy"] else -amount,
                         e.get("user", ""), bool(e["is_buy"])))
        curve = state.curves.get(mint)
        if curve is not None:
            res = curve.real_quote_reserves
            t.peak_res = max(t.peak_res, res)
            if not e["is_buy"] and res > 0 and amount * 10000 >= res * SHOCK_BPS:
                shock.add(mint)
        if mint not in touched:
            touched.append(mint)

    def sell_all(mint):
        pos = state.positions.get(mint)
        if pos is None or len(orders) >= max_orders:
            return False
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        return True

    def pending(side):
        return {p.order["mint"] for p in state.pending.values()
                if p.order["side"] == side}

    # Exits first: free slots and cash before any entry.
    for mint in sorted(state.positions):
        if mint in pending("sell"):
            continue
        t = track(mint)
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if t.probe == 2:
            if sell_all(mint):
                t.probe = 3
                probes_done += 1
            continue
        if t.lane is None:
            continue
        pos = state.positions[mint]
        value = mark_value(state, mint)
        ratio = value * 10000 // pos.cost_lamports if pos.cost_lamports > 0 else 0
        t.peak_ratio = max(t.peak_ratio, ratio)
        res_sol = curve.real_quote_reserves / SOL
        if (res_sol >= HARVEST_SOL or mint in shock
                or (t.lane == "dip" and ratio >= DIP_TP_BPS)
                or (t.peak_ratio >= TRAIL_ARM_BPS
                    and ratio * 10000 <= t.peak_ratio * TRAIL_KEEP_BPS)
                or (0 < ratio <= STOP_BPS)
                or (t.entry_slot >= 0 and slot - t.entry_slot > STALE_SLOTS)):
            if sell_all(mint):
                t.lane = None
                t.peak_ratio = 0
                t.last_add_res = 0
                t.cooldown_until = slot + COOLDOWN_SLOTS

    eq = equity(state)
    committed = state.committed_position_count()
    max_pos = caps["max_open_positions"]

    def try_buy(mint, target):
        nonlocal free
        if len(orders) >= max_orders:
            return 0
        cap = state.max_buy_lamports(mint) * 70 // 100
        room = target - mark_value(state, mint)
        amount = min(cap, room, free - CASH_FLOOR - tx)
        if amount < MIN_BUY:
            return 0
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        free -= amount + tx
        return amount

    # Pyramid adds: fresh reserve high + winning only, never average down.
    for mint in sorted(state.positions):
        if mint in pending("sell"):
            continue
        t = track(mint)
        curve = state.curves.get(mint)
        if t.lane is None or curve is None or curve.complete:
            continue
        res = curve.real_quote_reserves
        if res <= t.last_add_res + ADD_STEP_SOL * SOL:
            continue
        pos = state.positions[mint]
        if mark_value(state, mint) * 100 < pos.cost_lamports * 115:
            continue
        alloc = DIP_ALLOC_BPS if t.lane == "dip" else LATE_ALLOC_BPS
        if try_buy(mint, eq * alloc // 10000):
            t.last_add_res = max(t.last_add_res, res)

    # Fresh entries, deepest reserve first.
    candidates = []
    for mint in touched:
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in state.positions:
            continue
        if any(p.order["mint"] == mint for p in state.pending.values()):
            continue
        candidates.append((curve.real_quote_reserves, mint))
    candidates.sort(key=lambda item: (-item[0], item[1]))

    for res, mint in candidates:
        if committed >= max_pos or len(orders) >= max_orders:
            break
        t = track(mint)
        if slot < t.cooldown_until or t.probe in (1, 2):
            continue
        res_sol = res / SOL
        vol50, net25, buyers50 = window(t, slot)
        lane = alloc = None
        if (t.peak_res >= DIP_PEAK_SOL * SOL
                and res * 10000 <= t.peak_res * (10000 - DIP_RETRACE_BPS)
                and vol50 >= DIP_VOL50_SOL * SOL and buyers50 >= DIP_BUYERS50
                and res_sol >= DIP_MIN_RES_SOL):
            lane, alloc = "dip", DIP_ALLOC_BPS
        elif (LATE_LO <= res_sol <= LATE_HI and net25 >= LATE_NET25_SOL * SOL
                and vol50 >= LATE_VOL50_SOL * SOL):
            lane, alloc = "late", LATE_ALLOC_BPS
        if lane is None:
            continue
        if try_buy(mint, eq * alloc // 10000):
            t.lane = lane
            t.entry_slot = slot
            t.peak_ratio = 0
            t.last_add_res = res
            committed += 1

    # Guardrail probes: one in flight, lanes keep their slots.
    probe_in_flight = any(t.probe in (1, 2) for t in tracks.values())
    if (probes_done < PROBE_TARGET and not probe_in_flight
            and committed <= max_pos - 2 and len(orders) < max_orders
            and free - CASH_FLOOR - tx >= PROBE_BUY):
        for res, mint in candidates:
            t = track(mint)
            if t.probe != 0 or t.lane is not None or slot < t.cooldown_until:
                continue
            if res < PROBE_MIN_RES_SOL * SOL or state.max_buy_lamports(mint) < PROBE_BUY:
                continue
            vol50, _, _ = window(t, slot)
            if vol50 < PROBE_VOL50_SOL * SOL:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": PROBE_BUY,
                           "max_slippage_bps": SLIPPAGE_BPS})
            free -= PROBE_BUY + tx
            t.probe = 1
            break

    pending_mints = {p.order["mint"] for p in state.pending.values()}
    pending_mints.update(o["mint"] for o in orders)
    for mint, t in tracks.items():
        if t.probe != 1:
            continue
        if mint in state.positions and t.lane is None:
            t.probe = 2
        elif mint not in pending_mints and mint not in state.positions:
            t.probe = 0

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
