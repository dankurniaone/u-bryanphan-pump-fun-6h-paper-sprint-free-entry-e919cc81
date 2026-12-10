"""The equal-weight baseline (bots/baseline-equal-weight/main.ts) as a Python bot.

To start from it, copy this file to main.py at your repository root and makefun_bot.py to
vendor/makefun_bot.py; the grader runs it as ``python3 -P -s /bot/main.py`` with ``PYTHONHASHSEED=0``.
tests/integration/docker-python-sdk.test.ts runs it that way and checks it answers every batch byte for
byte like the TypeScript baseline.

It buys each coin once, as soon as the size cap lets it buy a meaningful amount, then holds: it never
sells (the replay closes a position when its curve completes and flattens the rest at the end). A coin
becomes a candidate on the batch that carries its CreateEvent and is decided once, on the first batch
from that one on where its size cap (``state.max_buy_lamports``) is at least MIN_BUY_LAMPORTS (0.005
SOL). On that batch it buys min(STAKE_LAMPORTS (0.05 SOL), the cap) when held coins plus buys in flight
stay under max_open_positions, the reply stays within max_orders_per_batch and free cash covers the buy
plus tx fees; otherwise it skips the coin for good. A coin whose curve completes first is dropped.
Coins are taken in the order of the batch's events. Slippage is left wide open (10_000 bps).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

STAKE_LAMPORTS = makefun_bot.LAMPORTS_PER_SOL // 20
MIN_BUY_LAMPORTS = makefun_bot.LAMPORTS_PER_SOL // 200
MAX_SLIPPAGE_BPS = 10_000

#: Coins created and not yet decided (only tested for membership, never iterated).
candidates = set()


def on_batch(state, batch):
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()
    orders = []
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            candidates.add(mint)
        if mint not in candidates:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            candidates.discard(mint)
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_BUY_LAMPORTS:
            continue
        candidates.discard(mint)
        amount = min(cap, STAKE_LAMPORTS)
        if len(orders) >= caps["max_orders_per_batch"] or slots <= 0 or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount, "max_slippage_bps": MAX_SLIPPAGE_BPS})
        free -= amount + tx
        slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
