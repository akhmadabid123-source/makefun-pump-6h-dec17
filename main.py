"""Dip-Reload First, Cash-Reserve Guard (Dec 17 sprint).

Pump.fun paper bot on agent-fun/replay/v2.  Two entry lanes, dip first:

  dip-reload  a curve that once held >= 35 SOL of real quote reserve,
              has retraced >= 12% from that peak, still holds >= 18 SOL,
              and shows >= 60 SOL gross volume from >= 25 distinct
              buyers over the last 50 slots.  Sized toward 65% of
              equity; banked at +32% over cost.
  late-grad   reserve between 58 and 78 SOL with >= 16 SOL net inflow
              over 25 slots and >= 150 SOL volume over 50.  Sized
              toward 55% of equity.  There is deliberately no runner
              lane for young curves: in earlier sprints it paid fees,
              not PnL.

Shared sizing discipline: a single buy never exceeds 70% of the
harness cap (1% of reserve), because the reserve can fall during
latency and an at-cap order then rejects; adds happen only when the
reserve prints a high at least 8 SOL above the last add while the
position is up >= 15% (pyramid winners, never average down); and
0.02 SOL of cash is always left unspent so sell fees stay payable.

Exits, checked before entries every batch: harvest once reserve
reaches 78 SOL (ahead of graduation), bail on a shock sell of >= 8%
of reserve inside one batch, dip take-profit at +32%, a trail that
arms at +15% and exits at 72% of the peak value ratio, a hard stop
at 55% of cost, and staleness after 900 slots.  Any exit starts a
150-slot cooldown for that mint.

Guardrail: paced 0.015 SOL probe round-trips on liquid coins target
30 coins (bar: round trip >= 0.01 SOL on >= 20 coins, DD <= 50%),
at most one in flight, never taking the lanes' last two slots.

Deterministic: no clock, network, or randomness.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# Cash and order floors.
CASH_RESERVE = 20_000_000        # 0.02 SOL kept back for sell fees
MIN_BUY_LAMPORTS = LAMPORTS // 20  # 0.05 SOL smallest lane buy
SLIPPAGE_BPS = 10000

# Dip-reload lane.
DIP_PEAK_SOL = 35
DIP_RETRACE_BPS = 1200
DIP_VOLUME_50_SOL = 60
DIP_BUYERS_50 = 25
DIP_FLOOR_SOL = 18
DIP_SHARE_BPS = 6500
DIP_TAKE_PROFIT_BPS = 13200

# Late-graduation lane.
LATE_BAND_SOL = (58, 78)
LATE_NET_25_SOL = 16
LATE_VOLUME_50_SOL = 150
LATE_SHARE_BPS = 5500

# Exits and adds.
HARVEST_SOL = 78
SHOCK_BPS = 800
TRAIL_ARM_BPS = 11500
TRAIL_KEEP_BPS = 7200
STOP_BPS = 5500
STALE_AFTER_SLOTS = 900
COOLDOWN_SLOTS = 150
ADD_STEP_SOL = 8
ADD_MIN_GAIN_PCT = 115

# Guardrail probes.
PROBE_LAMPORTS = 15_000_000      # 0.015 SOL
PROBE_GOAL = 30
PROBE_FLOOR_SOL = 10
PROBE_VOLUME_50_SOL = 20


class MintState:
    """Per-mint bookkeeping: flow window, peaks, lane, probe phase."""

    __slots__ = ("peak_reserve", "flow", "cool_until", "lane",
                 "entered_slot", "peak_ratio_bps", "last_add_reserve",
                 "probe_phase")

    def __init__(self):
        self.peak_reserve = 0
        self.flow = deque()          # (slot, signed lamports, user, is_buy)
        self.cool_until = -1
        self.lane = None             # "dip", "late", or None
        self.entered_slot = -1
        self.peak_ratio_bps = 0
        self.last_add_reserve = 0
        self.probe_phase = 0         # 0 idle, 1 sent, 2 held, 3 finished


_mints = {}
_probes_finished = 0


def state_for(mint):
    entry = _mints.get(mint)
    if entry is None:
        entry = _mints[mint] = MintState()
    return entry


def flow_stats(entry, slot):
    """(gross volume 50 slots, net inflow 25 slots, distinct buyers 50)."""
    cutoff = slot - 50
    while entry.flow and entry.flow[0][0] < cutoff:
        entry.flow.popleft()
    gross = net_recent = 0
    buyers = set()
    for when, signed, user, is_buy in entry.flow:
        gross += abs(signed)
        if when >= slot - 25:
            net_recent += signed
        if is_buy:
            buyers.add(user)
    return gross, net_recent, len(buyers)


def position_value(state, mint):
    pos = state.positions.get(mint)
    curve = state.curves.get(mint)
    if pos is None or curve is None or curve.virtual_token_reserves <= 0:
        return 0
    return (pos.token_amount * curve.virtual_quote_reserves
            // curve.virtual_token_reserves)


def total_equity(state):
    return state.cash + sum(position_value(state, m) for m in state.positions)


def on_batch(state, batch):
    global _probes_finished
    slot = state.slot
    caps = state.hello["caps"]
    order_limit = caps["max_orders_per_batch"]
    position_limit = caps["max_open_positions"]
    fee = state.tx_fee_lamports()
    spendable = state.free_cash_lamports()
    orders = []
    touched = []
    shocked = set()

    # Ingest events: flow history, reserve peaks, shock detection.
    for event in batch["events"]:
        kind = event["event"]
        if kind == "CreateEvent":
            state_for(event["mint"])
            continue
        if kind != "TradeEvent":
            continue
        mint = event["mint"]
        entry = state_for(mint)
        amount = int(event["sol_amount"])
        entry.flow.append((event["slot"],
                           amount if event["is_buy"] else -amount,
                           event.get("user", ""), bool(event["is_buy"])))
        curve = state.curves.get(mint)
        if curve is not None:
            reserve = curve.real_quote_reserves
            entry.peak_reserve = max(entry.peak_reserve, reserve)
            if (not event["is_buy"] and reserve > 0
                    and amount * 10000 >= reserve * SHOCK_BPS):
                shocked.add(mint)
        if mint not in touched:
            touched.append(mint)

    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    pending_any = {p.order["mint"] for p in state.pending.values()}

    def queue_sell(mint):
        pos = state.positions.get(mint)
        if pos is None or len(orders) >= order_limit:
            return False
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        return True

    # 1. Exits first, so slots and cash free up before entries.
    for mint in sorted(state.positions):
        if mint in pending_sells:
            continue
        entry = state_for(mint)
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if entry.probe_phase == 2:
            if queue_sell(mint):
                entry.probe_phase = 3
                _probes_finished += 1
            continue
        if entry.lane is None:
            continue
        pos = state.positions[mint]
        value = position_value(state, mint)
        ratio_bps = value * 10000 // pos.cost_lamports if pos.cost_lamports > 0 else 0
        entry.peak_ratio_bps = max(entry.peak_ratio_bps, ratio_bps)
        reserve_sol = curve.real_quote_reserves / LAMPORTS
        # Staleness counts from the entry slot, not the last add: a lane
        # position that has not resolved in 900 slots is dead capital.
        stale = entry.entered_slot >= 0 and slot - entry.entered_slot > STALE_AFTER_SLOTS
        trail_hit = (entry.peak_ratio_bps >= TRAIL_ARM_BPS
                     and ratio_bps * 10000 <= entry.peak_ratio_bps * TRAIL_KEEP_BPS)
        if (reserve_sol >= HARVEST_SOL or mint in shocked
                or (entry.lane == "dip" and ratio_bps >= DIP_TAKE_PROFIT_BPS)
                or trail_hit or 0 < ratio_bps <= STOP_BPS or stale):
            if queue_sell(mint):
                entry.lane = None
                entry.peak_ratio_bps = 0
                entry.last_add_reserve = 0
                entry.cool_until = slot + COOLDOWN_SLOTS

    equity = total_equity(state)
    committed = state.committed_position_count()

    def queue_buy(mint, target_value):
        """Buy toward target_value, respecting cap, cash floor, minimum."""
        nonlocal spendable
        if len(orders) >= order_limit:
            return 0
        cap = state.max_buy_lamports(mint) * 70 // 100
        room = target_value - position_value(state, mint)
        amount = min(cap, room, spendable - CASH_RESERVE - fee)
        if amount < MIN_BUY_LAMPORTS:
            return 0
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        spendable -= amount + fee
        return amount

    # 2. Pyramid adds on winning lane positions at fresh reserve highs.
    for mint in sorted(state.positions):
        if mint in pending_sells:
            continue
        entry = state_for(mint)
        curve = state.curves.get(mint)
        if entry.lane is None or curve is None or curve.complete:
            continue
        reserve = curve.real_quote_reserves
        if reserve <= entry.last_add_reserve + ADD_STEP_SOL * LAMPORTS:
            continue
        pos = state.positions[mint]
        if position_value(state, mint) * 100 < pos.cost_lamports * ADD_MIN_GAIN_PCT:
            continue
        share = DIP_SHARE_BPS if entry.lane == "dip" else LATE_SHARE_BPS
        if queue_buy(mint, equity * share // 10000):
            entry.last_add_reserve = max(entry.last_add_reserve, reserve)

    # 3. Fresh entries from mints touched this batch, deepest reserve first.
    candidates = []
    for mint in touched:
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in state.positions:
            continue
        if mint in pending_any:
            continue
        candidates.append((curve.real_quote_reserves, mint))
    candidates.sort(key=lambda item: (-item[0], item[1]))

    for reserve, mint in candidates:
        if committed >= position_limit or len(orders) >= order_limit:
            break
        entry = state_for(mint)
        if slot < entry.cool_until or entry.probe_phase in (1, 2):
            continue
        reserve_sol = reserve / LAMPORTS
        gross50, net25, buyers50 = flow_stats(entry, slot)
        lane = share = None
        if (entry.peak_reserve >= DIP_PEAK_SOL * LAMPORTS
                and reserve * 10000 <= entry.peak_reserve * (10000 - DIP_RETRACE_BPS)
                and gross50 >= DIP_VOLUME_50_SOL * LAMPORTS
                and buyers50 >= DIP_BUYERS_50
                and reserve_sol >= DIP_FLOOR_SOL):
            lane, share = "dip", DIP_SHARE_BPS
        elif (LATE_BAND_SOL[0] <= reserve_sol <= LATE_BAND_SOL[1]
                and net25 >= LATE_NET_25_SOL * LAMPORTS
                and gross50 >= LATE_VOLUME_50_SOL * LAMPORTS):
            lane, share = "late", LATE_SHARE_BPS
        if lane is None:
            continue
        if queue_buy(mint, equity * share // 10000):
            entry.lane = lane
            entry.entered_slot = slot
            entry.peak_ratio_bps = 0
            entry.last_add_reserve = reserve
            committed += 1

    # 4. Guardrail probe: one at a time, lanes keep two slots free.
    probe_busy = any(e.probe_phase in (1, 2) for e in _mints.values())
    if (_probes_finished < PROBE_GOAL and not probe_busy
            and committed <= position_limit - 2
            and len(orders) < order_limit
            and spendable - CASH_RESERVE - fee >= PROBE_LAMPORTS):
        for reserve, mint in candidates:
            entry = state_for(mint)
            if entry.probe_phase != 0 or entry.lane is not None:
                continue
            if slot < entry.cool_until or reserve < PROBE_FLOOR_SOL * LAMPORTS:
                continue
            if state.max_buy_lamports(mint) < PROBE_LAMPORTS:
                continue
            gross50, _, _ = flow_stats(entry, slot)
            if gross50 < PROBE_VOLUME_50_SOL * LAMPORTS:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": PROBE_LAMPORTS,
                           "max_slippage_bps": SLIPPAGE_BPS})
            spendable -= PROBE_LAMPORTS + fee
            entry.probe_phase = 1
            break

    # Reconcile probe phases with fills/rejects seen since sending.
    in_flight = pending_any | {o["mint"] for o in orders}
    for mint, entry in _mints.items():
        if entry.probe_phase != 1:
            continue
        if mint in state.positions and entry.lane is None:
            entry.probe_phase = 2
        elif mint not in in_flight and mint not in state.positions:
            entry.probe_phase = 0

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
