# Revision: pace-triggered fillers kept small and late; the
# guardrail must never crowd out the momentum positions.
"""Pump.fun 6H paper sprint bot: selective near-graduation momentum.

Idea: most pump.fun coins die near zero; the ones that pay are those that
climb most of the bonding curve (real reserves heading toward the ~85 SOL
graduation point) on broad, sustained buying. This bot waits for that
specific shape instead of sniping launches or buying dips:

  * real reserves already 18-62 SOL (proven demand, still room to graduate),
  * price up 25-90% over the last ~200 slots (momentum, not a vertical blow-off),
  * buy volume at least 3.5x sell volume in that window, from >=6 buyers,
  * then rides it with a wide exit ladder: +80% take-profit, a 15% trailing
    stop once up 35%+, a -15% hard stop, and time stops so dead positions
    free their slot (max 5 open, order cap is 1% of real reserves).

Guardrail insurance: the contest needs round trips of >=0.01 SOL on >=20
coins. If the main strategy has not produced enough distinct round trips
part-way through the 6h window (~54k slots), small 0.02 SOL "filler" trades
on liquid, mildly rising coins top the count up; fillers use tight exits and
never take more than 2 of the 5 position slots. Everything is deterministic:
candidates are ranked by a fixed score with mint address as tie-break, no
clock, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Main-entry shape (lamports / ratios / slots; a slot is ~0.4s).
MIN_REAL = 18 * SOL          # near-graduation zone starts here
MAX_REAL = 62 * SOL          # past this, graduation pop is mostly priced in
TRACK_REAL = 4 * SOL         # start keeping history well before entry zone
WINDOW = 200                 # momentum lookback, slots (~80s)
MIN_MOMENTUM = 1.25          # price at least +12% over the window
MAX_MOMENTUM = 1.90          # but not a vertical blow-off
MIN_BUY_RATIO = 3.5          # buy SOL >= 2.2x sell SOL in window
MIN_BUYERS = 6               # distinct buyers in window
MIN_BUY_TRADES = 6
MAX_STAKE = 900_000_000      # 0.9 SOL; the 1%-of-reserves cap usually binds first
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 2500     # exits are urgent; a failed tx still costs fees

# Exit ladder for main positions.
TAKE_PROFIT = 1.80
TRAIL_ARM = 1.35             # trailing stop arms once up 28%
TRAIL_DROP = 0.85            # ...and fires 18% below the peak
STOP_LOSS = 0.85
SOFT_TIME_STOP = 600         # ~6 min: leave if not up 8% by then
SOFT_TIME_MIN_GAIN = 1.08
HARD_TIME_STOP = 3000        # ~20 min regardless

# Filler trades (guardrail top-up only).
FILLER_STAKE = 20_000_000    # 0.02 SOL, safely over the 0.01 SOL round-trip bar
FILLER_MIN_REAL = 5 * SOL
FILLER_MAX_REAL = 70 * SOL
FILLER_TP = 1.10
FILLER_SL = 0.92
FILLER_TIME_STOP = 500
TARGET_ROUND_TRIPS = 24      # guardrail is 20; aim a little past it
EXPECTED_SLOTS = 54_000      # ~6 hours

info = {}          # mint -> tracking dict (history, recent trades, peak real)
positions = {}     # mint -> our meta for an open/pending position
round_tripped = set()
entries_per_mint = {}
cooldown_until = {}
first_slot = None
batch_count = 0


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def track(mint, slot, curve):
    d = info.get(mint)
    if d is None:
        d = {"hist": [], "trades": [], "peak_real": 0, "last_slot": slot}
        info[mint] = d
    d["last_slot"] = slot
    if curve.real_quote_reserves > d["peak_real"]:
        d["peak_real"] = curve.real_quote_reserves
    hist = d["hist"]
    if not hist or hist[-1][0] < slot:
        hist.append((slot, price_of(curve), curve.real_quote_reserves))
    cutoff = slot - WINDOW - 50
    while hist and hist[0][0] < cutoff:
        hist.pop(0)
    trades = d["trades"]
    while trades and trades[0][0] < cutoff:
        trades.pop(0)
    return d


def window_stats(d, slot):
    """(momentum ratio, buy_sol, sell_sol, buyers, buy_trades) over WINDOW slots."""
    hist = d["hist"]
    if len(hist) < 2:
        return None
    now_price = hist[-1][1]
    then_price = None
    for s, p, _r in hist:
        if s >= slot - WINDOW:
            then_price = p
            break
    if not then_price or then_price <= 0 or now_price <= 0:
        return None
    # Require the lookback to actually span most of the window.
    if hist[-1][0] - max(hist[0][0], slot - WINDOW) < WINDOW // 2:
        return None
    buy_sol = sell_sol = buy_trades = 0
    buyers = set()
    for s, is_buy, amount, user in d["trades"]:
        if s < slot - WINDOW:
            continue
        if is_buy:
            buy_sol += amount
            buy_trades += 1
            buyers.add(user)
        else:
            sell_sol += amount
    return now_price / then_price, buy_sol, sell_sol, len(buyers), buy_trades


def exit_reason(meta, ratio, slot):
    held = slot - meta["entry_slot"]
    if meta["kind"] == "filler":
        if ratio >= FILLER_TP or ratio <= FILLER_SL or held >= FILLER_TIME_STOP:
            return True
        return False
    if ratio >= TAKE_PROFIT or ratio <= STOP_LOSS:
        return True
    if meta["peak_ratio"] >= TRAIL_ARM and ratio <= meta["peak_ratio"] * TRAIL_DROP:
        return True
    if held >= HARD_TIME_STOP:
        return True
    if held >= SOFT_TIME_STOP and ratio < SOFT_TIME_MIN_GAIN:
        return True
    return False


def on_batch(state, batch):
    global first_slot, batch_count
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    batch_count += 1
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()

    # Fold fills into our bookkeeping.
    for f in batch["fills"]:
        mint = f["mint"]
        if f["status"] != "filled":
            if f["side"] == "buy" and mint in positions and mint not in state.positions:
                del positions[mint]
            continue
        if f["side"] == "buy":
            meta = positions.get(mint)
            tokens = int(f["token_amount"])
            if meta is not None and tokens > 0:
                meta["entry_price"] = int(f["quote_lamports"]) / tokens
                meta["entry_slot"] = f["slot"]
                meta["buy_quote"] = int(f["quote_lamports"])
        else:
            meta = positions.pop(mint, None)
            if meta is not None and meta.get("buy_quote", 0) >= SOL // 100:
                round_tripped.add(mint)
            cooldown_until[mint] = slot + 1500

    # Track curves touched this batch; collect entry candidates from them.
    touched = []
    seen = set()
    for e in batch["events"]:
        mint = e["mint"]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if e["event"] == "TradeEvent":
            if curve.real_quote_reserves >= TRACK_REAL or mint in positions:
                d = track(mint, slot, curve)
                d["trades"].append(
                    (slot, bool(e.get("is_buy")), int(e.get("sol_amount") or 0), e.get("user", ""))
                )
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)

    # Occasionally drop stale tracking to bound memory.
    if batch_count % 2000 == 0 and len(info) > 3000:
        for mint in [m for m, d in info.items()
                     if m not in positions and slot - d["last_slot"] > 4000]:
            del info[mint]

    orders = []
    pending_sell = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"}
    pending_buy = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"}

    # Exits first: they free slots and cash for new entries.
    for mint in sorted(state.positions):
        meta = positions.get(mint)
        curve = state.curves.get(mint)
        if meta is None or curve is None or curve.complete or mint in pending_sell:
            continue
        if not meta.get("entry_price"):
            continue
        ratio = price_of(curve) / meta["entry_price"]
        if ratio > meta["peak_ratio"]:
            meta["peak_ratio"] = ratio
        if exit_reason(meta, ratio, slot) and len(orders) < caps["max_orders_per_batch"]:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": state.positions[mint].token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    free_cash = state.free_cash_lamports()
    elapsed = slot - first_slot
    # Pace guardrail fillers: needed if round trips lag the window's progress.
    done_or_open = len(round_tripped) + len(state.positions) + len(pending_buy)
    behind_pace = done_or_open + 2 < TARGET_ROUND_TRIPS * elapsed / EXPECTED_SLOTS
    filler_due = done_or_open < TARGET_ROUND_TRIPS and (behind_pace or elapsed > 30000)
    filler_open = sum(1 for m in positions.values() if m["kind"] == "filler")

    # Rank this batch's candidates by a fixed score, mint as tie-break.
    scored = []
    for mint in touched:
        if mint in positions or mint in pending_buy or mint in state.positions:
            continue
        if slot < cooldown_until.get(mint, 0) or entries_per_mint.get(mint, 0) >= 2 or mint in round_tripped:
            continue
        curve = state.curves[mint]
        real = curve.real_quote_reserves
        d = info.get(mint)
        if d is None:
            continue
        stats = window_stats(d, slot)
        if stats is None:
            continue
        momentum, buy_sol, sell_sol, buyers, buy_trades = stats
        if MIN_REAL <= real <= MAX_REAL:
            if not (MIN_MOMENTUM <= momentum <= MAX_MOMENTUM):
                continue
            if buy_trades < MIN_BUY_TRADES or buyers < MIN_BUYERS:
                continue
            if buy_sol < MIN_BUY_RATIO * max(sell_sol, 1):
                continue
            if buy_sol < SOL // 2:  # at least 0.5 SOL of fresh buying in window
                continue
            score = momentum * (buy_sol / (buy_sol + sell_sol + 1)) * (real / SOL) ** 0.5
            scored.append((-score, mint, "main"))
        elif filler_due and filler_open < 2 and FILLER_MIN_REAL <= real <= FILLER_MAX_REAL:
            if momentum < 0.98 or momentum > 1.60 or buy_sol < 0.8 * max(sell_sol, 1):
                continue
            if buy_trades < 2:
                continue
            scored.append((-(momentum * real), mint, "filler"))
    scored.sort()

    for _neg_score, mint, kind in scored:
        if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        if kind == "filler" and filler_open >= 2:
            continue
        if kind == "main" and behind_pace and slots_free <= 1 and filler_open == 0:
            continue  # keep the last slot for a guardrail filler
        cap = state.max_buy_lamports(mint)
        stake = min(MAX_STAKE, cap * 98 // 100) if kind == "main" else min(FILLER_STAKE, cap * 98 // 100)
        if stake < SOL // 100:  # below the 0.01 SOL round-trip bar: pointless
            continue
        if free_cash < stake + tx:
            continue
        curve = state.curves[mint]
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": stake,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        positions[mint] = {
            "kind": kind,
            "entry_slot": slot,
            "entry_price": price_of(curve),
            "peak_ratio": 1.0,
            "buy_quote": stake,
        }
        entries_per_mint[mint] = entries_per_mint.get(mint, 0) + 1
        if kind == "filler":
            filler_open += 1
        slots_free -= 1
        free_cash -= stake + tx

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
