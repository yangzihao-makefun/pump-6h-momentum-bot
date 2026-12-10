"""Pump.fun 6h paper sprint bot: proven-momentum entries, hard exits.

Paper money only, deterministic, standard library only. The equal-weight
baseline buys every new coin blind and holds; most pump.fun coins die, so
this bot does the opposite in three ways:

1. Proof before entry. A coin must already have real demand: at least 10
   trades, at least 1.5 SOL of real quote reserves on its curve, and a price
   1.25x-4x its creation price (momentum, but not already parabolic), all
   within its first 6000 slots. No proof, no buy, ever -- one buy per coin.
2. Small, capped stakes. 0.12 SOL per coin out of the 10 SOL bankroll, at
   most 12 open positions, so a string of rugs cannot sink the run and the
   bot can keep taking fresh signals for the whole 6 hours.
3. Exits are rules, not hope. Sell everything at +80% (take the win before
   the curve turns), at -38% (cut the rug), on a 25% pullback from a peak
   above +50% (trailing stop), or after 12000 slots without a +10% gain
   (dead money goes back to work). Anything still open at the end is
   flattened by the replay itself.

Price is the curve's virtual quote/token reserve ratio; a holding's value
ratio is token_amount * price / cost_lamports. No clock, no randomness, no
set iteration: the same window always produces the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE_LAMPORTS = SOL * 12 // 100          # 0.12 SOL per coin
MIN_REAL_QUOTE = SOL * 3 // 2             # 1.5 SOL of real demand on the curve
MIN_TRADES = 10
MIN_AGE_SLOTS = 20
MAX_AGE_SLOTS = 6000
MIN_PRICE_RATIO = 1.25                    # vs creation price: momentum proven
MAX_PRICE_RATIO = 4.0                     # but not already parabolic
MAX_POSITIONS = 12
TAKE_PROFIT = 1.80
STOP_LOSS = 0.62
TRAIL_ARM = 1.50                          # trailing stop arms above +50%
TRAIL_PULLBACK = 0.75                     # sell on a 25% fall from the peak
TIME_STOP_SLOTS = 12000
TIME_STOP_MIN_RATIO = 1.10
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 2500

first_price = {}    # mint -> price at its CreateEvent
peak_price = {}     # mint -> highest curve price seen since creation
created_slot = {}   # mint -> slot of its CreateEvent
bought = {}         # mint -> slot the buy was sent (one buy per coin)
peak_ratio = {}     # mint -> best value ratio seen while held
exit_sent = {}      # mint -> True once a sell has been sent


def price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def on_batch(state, batch):
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    orders = []

    # Remember every coin's creation price and slot, and track its peak
    # price so entries never chase a coin that already topped and retraced.
    for e in batch["events"]:
        if e["event"] == "CreateEvent" and e["mint"] not in first_price:
            curve = state.curves.get(e["mint"])
            p = price(curve)
            if p:
                first_price[e["mint"]] = p
                peak_price[e["mint"]] = p
                created_slot[e["mint"]] = e["slot"]
    for mint in list(first_price):
        p = price(state.curves.get(mint))
        if p and p > peak_price.get(mint, 0):
            peak_price[mint] = p

    # Exits first: they free slots and cash for fresh signals.
    for mint, holding in list(state.positions.items()):
        if len(orders) >= max_orders:
            break
        if mint in exit_sent or holding.cost_lamports <= 0:
            continue
        curve = state.curves.get(mint)
        p = price(curve)
        if p is None or (curve is not None and curve.complete):
            continue
        ratio = holding.token_amount * p / holding.cost_lamports
        peak = peak_ratio.get(mint, ratio)
        if ratio > peak:
            peak = ratio
            peak_ratio[mint] = peak
        held_slots = state.slot - bought.get(mint, state.slot)
        # Liquidity collapse: if the curve's real quote reserves have
        # drained under 0.5 SOL, exit while a sell can still fill.
        drained = curve is not None and curve.real_quote_reserves < SOL // 2
        should_exit = (
            ratio >= TAKE_PROFIT
            or ratio <= STOP_LOSS
            or drained
            or (peak >= TRAIL_ARM and ratio <= peak * TRAIL_PULLBACK)
            or (held_slots >= TIME_STOP_SLOTS and ratio < TIME_STOP_MIN_RATIO)
        )
        if should_exit:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            exit_sent[mint] = True

    # Entries: only coins that have already proven demand.
    slots = min(caps["max_open_positions"], MAX_POSITIONS) - state.committed_position_count()
    free = state.free_cash_lamports()
    for mint, start_price in list(first_price.items()):
        if len(orders) >= max_orders or slots <= 0:
            break
        if mint in bought or mint in state.positions:
            continue
        age = state.slot - created_slot.get(mint, state.slot)
        if age < MIN_AGE_SLOTS:
            continue
        if age > MAX_AGE_SLOTS:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if curve.trades < MIN_TRADES or curve.real_quote_reserves < MIN_REAL_QUOTE:
            continue
        p = price(curve)
        if p is None or start_price <= 0:
            continue
        ratio = p / start_price
        if ratio < MIN_PRICE_RATIO or ratio > MAX_PRICE_RATIO:
            continue
        # Still near its high: a coin 25%+ off its peak is distribution,
        # not momentum, however good the ratio vs creation looks.
        if p < peak_price.get(mint, p) * 0.75:
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(cap, STAKE_LAMPORTS)
        if amount < SOL // 50:  # under 0.02 SOL is not worth the fees
            continue
        if free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        bought[mint] = state.slot
        free -= amount + tx
        slots -= 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
