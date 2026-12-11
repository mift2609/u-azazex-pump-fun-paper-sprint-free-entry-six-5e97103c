# Pump.fun paper sprint bot.
# Protocol recap: the harness says hello, then sends each batch with events at a
# slot; we answer every batch with orders. Buys are sized in lamports, sells in
# token_amount, and every order pays a tx fee, so small frequent orders bleed.
#
# Strategy: momentum sniper with hard exits.
# - Watch fresh coins; only buy once real demand shows (several trades and the
#   real quote reserve has grown), never on the create batch itself.
# - Stake 0.05 SOL, capped by the per-order reserve cap; skip if cap < 0.02.
# - Exit fast: take profit at +45% over entry price, stop at -30%, or bail
#   after a long hold with no follow-through. Round trips on >=20 coins are
#   required by the guardrails, so turnover matters more than moonshots.
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE = SOL // 20            # 0.05 SOL per coin
MIN_CAP = SOL // 50          # need cap >= 0.02 SOL to bother
MIN_TRADES = 6               # demand proof before entry
MIN_REAL_QUOTE = SOL // 2    # curve already holds >= 0.5 SOL real
MAX_AGE_SLOTS = 900          # only young coins (~6 min at 0.4s/slot)
TAKE_PROFIT = 1.40
STOP_LOSS = 0.72
MAX_HOLD_SLOTS = 1500        # ~10 min, then free the slot
SLIPPAGE_BPS = 3000

seen = {}       # mint -> first slot seen
entry = {}      # mint -> (entry_price, entry_slot)
sold = set()    # mints already exited; never rebuy


def price(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def on_batch(state, batch):
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []
    slot = state.slot

    # Exits first: free position slots and lock in moves.
    for mint, holding in list(state.positions.items()):
        curve = state.curves.get(mint)
        if curve is None or curve.complete or holding.token_amount <= 0:
            continue
        if mint not in entry:
            entry[mint] = (price(curve), slot)
        entry_price, entry_slot = entry[mint]
        now = price(curve)
        ratio = now / entry_price if entry_price > 0 else 1.0
        stale = slot - entry_slot > MAX_HOLD_SLOTS
        if ratio >= TAKE_PROFIT or ratio <= STOP_LOSS or stale:
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            sold.add(mint)
            entry.pop(mint, None)
            free -= tx

    # Entries: fresh coins with proven demand, best reserve growth first.
    slots = caps["max_open_positions"] - state.committed_position_count()
    candidates = []
    for e in batch["events"]:
        mint = e["mint"]
        if mint not in seen:
            seen[mint] = slot
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in sold:
            continue
        if mint in state.positions or mint in entry:
            continue
        if curve.trades < MIN_TRADES:
            continue
        if curve.real_quote_reserves < MIN_REAL_QUOTE:
            continue
        created = curve.created_slot if curve.created_slot is not None else seen[mint]
        if slot - created > MAX_AGE_SLOTS:
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_CAP:
            continue
        candidates.append((curve.real_quote_reserves, mint, cap))

    candidates.sort(reverse=True)
    for _reserve, mint, cap in candidates:
        if slots <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        amount = min(cap, STAKE)
        if free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        entry[mint] = (price(state.curves[mint]), slot)
        free -= amount + tx
        slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
