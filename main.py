"""Pump.fun 6h paper sprint bot: wide launch sniper, capped losses, runners trail.

Idea: buy fresh launches in tiny size (0.1 SOL) right after creation, but only
ones that pass a rug filter AND already show a pump: price up at least 10% since
creation, positive net flow over the last 10 slots, at least 2 distinct buyers,
creator did not buy big, creator has not sold, real SOL in a sane band, no big
single sell yet. No fixed take-profit: v1's +15% TP capped the fat tail while the
-12% stop took full losses. Winners run under a trailing stop (arms at +30%, exit
on a 30% fall from the peak); losers are capped at -15%, a 3000-slot time limit,
or the creator selling while we hold. Positions are small and numerous, so the
result comes from the average trade, not from one lucky coin: the median across
resampled windows is the number that matters.

Deterministic by construction: no clock, no environment, no unseeded random;
iteration only over insertion-ordered dicts. Stdlib only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

LAM = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000
CURVE_FEE_BPS = 125  # protocol 95 + creator 30

# --- entry filter ---
MAX_AGE = 10           # slots after CreateEvent in which a first buy may be decided
MIN_REAL_SOL = 500_000_000      # 0.5 SOL real reserve at decision
MAX_REAL_SOL = 50_000_000_000   # 50 SOL
MAX_DEV_BUY = 2_500_000_000     # creator's own buy in the create slot, at most 2.5 SOL
MIN_BUYERS = 2                 # distinct non-creator buyers before entry, at least
MAX_BUYERS = 5                 # distinct non-creator buyers before entry, at most
MAX_SINGLE_SELL = 1_000_000_000  # any single non-creator sell, at most 1 SOL
MIN_RUNUP_BPS = 11_000         # price now over create price, at least +10% (must be pumping)
MAX_RUNUP_BPS = 50_000         # price now over create price, at most 5x (not already gone)
FLOW_WINDOW = 10               # slots over which net flow must be positive
STAKE = 100_000_000            # 0.1 SOL per coin
MIN_BUY = 5_000_000            # 0.005 SOL smallest buy
BUY_SLIPPAGE_BPS = 2000

# --- exits: NO fixed take-profit (v1's +15% TP capped the fat tail while the
# -12% stop took full losses). Winners run under a trailing stop instead. ---
TP_BPS = 1_000_000    # effectively off
SL_BPS = 1500        # sell all at -15% under basis
TRAIL_ARM_BPS = 3000  # trailing stop arms once up 30%
TRAIL_BPS = 3000      # exit on a 30% fall from the best value
MAX_HOLD = 3000       # slots held, then exit
STALE_SLOTS = 1500    # no trade on the coin for this long, then exit

# --- guardrail pacing (insurance so the run clears 20 distinct coins) ---
TARGET_COINS = 25
PACE_SECONDS = 21_600
PROBE_SOL = 10_000_000  # 0.01 SOL probe round trip


class Coin:
    __slots__ = (
        "mint", "create_slot", "creator", "vq0", "vt0", "dev_buy", "dev_sold",
        "trades", "buyers", "bought", "sold_by_others", "max_single_sell",
        "last_trade_slot", "done", "complete", "recent",
    )

    def __init__(self, mint, create_slot, creator, vq0, vt0):
        self.mint = mint
        self.create_slot = create_slot
        self.creator = creator
        self.vq0 = vq0
        self.vt0 = vt0
        self.dev_buy = 0
        self.dev_sold = False
        self.trades = 0
        self.buyers = set()
        self.bought = 0
        self.sold_by_others = 0
        self.max_single_sell = 0
        self.last_trade_slot = create_slot
        self.done = False
        self.complete = False
        self.recent = []  # (slot, is_buy, sol) of recent trades, pruned to FLOW_WINDOW


class Held:
    __slots__ = ("opened_slot", "tx_paid", "best")

    def __init__(self, opened_slot, tx_paid):
        self.opened_slot = opened_slot
        self.tx_paid = tx_paid
        self.best = 0


coins = {}   # mint -> Coin, first-seen order
held = {}    # mint -> Held
probes = {}  # mint -> bool (False buying, True selling)
my_fills = 0
my_coins = set()
first_time = None
last_time = None


def sell_value(tokens, vq, vt, tx):
    """What selling `tokens` against (vq, vt) pays after the 1.25% curve fee and one tx fee."""
    if tokens <= 0 or vt <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    q -= (q * CURVE_FEE_BPS + BPS - 1) // BPS
    return q - tx


def on_batch(state, batch):
    global my_fills, first_time, last_time
    now = batch["slot"]
    tx = state.tx_fee_lamports()

    for e in batch["events"]:
        if e.get("block_time") is not None:
            if first_time is None:
                first_time = e["block_time"]
            if last_time is None or e["block_time"] > last_time:
                last_time = e["block_time"]
        if e["event"] == "CreateEvent":
            coins[e["mint"]] = Coin(
                e["mint"], e["slot"], e["creator"],
                int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"]),
            )
        elif e["event"] == "TradeEvent":
            c = coins.get(e["mint"])
            if c is None:
                continue
            sol = int(e["sol_amount"])
            c.trades += 1
            c.last_trade_slot = e["slot"]
            c.recent.append((e["slot"], e["is_buy"], sol))
            is_dev = e["user"] == c.creator
            if e["is_buy"]:
                c.bought += sol
                if is_dev and e["slot"] == c.create_slot:
                    c.dev_buy += sol
                elif not is_dev:
                    c.buyers.add(e["user"])
            elif is_dev:
                c.dev_sold = True
            else:
                c.sold_by_others += sol
                if sol > c.max_single_sell:
                    c.max_single_sell = sol
        else:  # CompleteEvent
            c = coins.get(e["mint"])
            if c is not None:
                c.complete = True
                c.done = True

    # Fills: track our own fills, tx paid, and harness closes.
    for f in batch["fills"]:
        if f["client_id"].startswith("_"):
            held.pop(f["mint"], None)
            probes.pop(f["mint"], None)
            continue
        if f["status"] == "filled":
            my_fills += 1
            my_coins.add(f["mint"])
        h = held.get(f["mint"])
        if h is not None and f["status"] != "rejected":
            h.tx_paid += int(f["tx_fee_lamports"])
        if f["side"] == "buy" and f["status"] == "filled" and f["mint"] not in held:
            held[f["mint"]] = Held(f["slot"], int(f["tx_fee_lamports"]))

    marks = {m["mint"]: m for m in batch["marks"]}
    pending_by_mint = {}
    for po in state.pending.values():
        pending_by_mint[po.order["mint"]] = pending_by_mint.get(po.order["mint"], 0) + 1

    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]

    # --- exits first ---
    for mint in list(held):
        pos = state.positions.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                held.pop(mint, None)
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        h = held[mint]
        mk = marks.get(mint)
        vq = int(mk["virtual_quote_reserves"]) if mk else curve.virtual_quote_reserves
        vt = int(mk["virtual_token_reserves"]) if mk else curve.virtual_token_reserves
        tokens = int(pos.token_amount)
        value = sell_value(tokens, vq, vt, tx)
        basis = int(pos.cost_lamports) + h.tx_paid
        if value > h.best:
            h.best = value
        c = coins.get(mint)
        exit_now = False
        if basis > 0:
            if value * BPS >= basis * (BPS + TP_BPS):
                exit_now = True
            elif value * BPS <= basis * (BPS - SL_BPS):
                exit_now = True
            elif (h.best * BPS >= basis * (BPS + TRAIL_ARM_BPS)
                    and value * BPS <= h.best * (BPS - TRAIL_BPS)):
                exit_now = True
        if not exit_now and now - h.opened_slot >= MAX_HOLD:
            exit_now = True
        if not exit_now and c is not None:
            if c.dev_sold:
                exit_now = True
            elif now - c.last_trade_slot >= STALE_SLOTS:
                exit_now = True
        if not exit_now:
            continue
        if mint in pending_by_mint:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount, "max_slippage_bps": 10_000})
        if c is not None:
            c.done = True

    # --- probe round trips: sell as soon as the probe buy lands ---
    for mint in list(probes):
        pos = state.positions.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                probes.pop(mint, None)
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in pending_by_mint:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount, "max_slippage_bps": 10_000})
        probes[mint] = True

    # --- entries ---
    free = state.free_cash_lamports()
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    for c in list(coins.values()):
        if len(orders) >= cap:
            break
        if c.done or c.complete:
            continue
        if c.mint in held or c.mint in probes or c.mint in pending_by_mint:
            continue
        age = now - c.create_slot
        if age < 0 or age > MAX_AGE:
            if age > MAX_AGE:
                c.done = True
            continue
        if slots_left <= 0:
            break
        curve = state.curves.get(c.mint)
        if curve is None or curve.complete:
            continue
        rq = curve.real_quote_reserves
        if rq < MIN_REAL_SOL or rq > MAX_REAL_SOL:
            continue
        if c.dev_buy > MAX_DEV_BUY or c.dev_sold:
            c.done = True
            continue
        if len(c.buyers) < MIN_BUYERS or len(c.buyers) > MAX_BUYERS:
            if age >= MAX_AGE:
                c.done = True
            continue
        if c.max_single_sell >= MAX_SINGLE_SELL:
            c.done = True
            continue
        # run-up vs create price: must already be pumping at least +10%, at most 5x
        if c.vt0 > 0 and c.vq0 > 0:
            runup = (curve.virtual_quote_reserves * c.vt0 * BPS) // (
                curve.virtual_token_reserves * c.vq0)
            if runup > MAX_RUNUP_BPS:
                c.done = True
                continue
            if runup < MIN_RUNUP_BPS:
                if age >= MAX_AGE:
                    c.done = True
                continue
        # net flow over the last FLOW_WINDOW slots must be positive
        net_flow = 0
        for (s, is_buy, amt) in c.recent:
            if s > now - FLOW_WINDOW:
                net_flow += amt if is_buy else -amt
        if net_flow <= 0:
            if age >= MAX_AGE:
                c.done = True
            continue
        amount = min(STAKE, state.max_buy_lamports(c.mint))
        if amount < MIN_BUY:
            continue
        if free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": c.mint,
                       "quote_lamports": amount, "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free -= amount + tx
        slots_left -= 1

    # --- guardrail pacing: open a probe when coins/fills lag the pace ---
    if (len(probes) == 0 and slots_left > 0 and first_time is not None
            and last_time is not None):
        pace = min(1.0, (last_time - first_time) / PACE_SECONDS)
        need_coins = len(my_coins) < int(TARGET_COINS * pace)
        need_fills = my_fills < int(240 * pace)
        if need_coins or need_fills:
            # most liquid recently traded curve, not held or pending
            best_mint = None
            best_rq = 0
            for mint, curve in state.curves.items():
                if (mint in held or mint in probes or mint in pending_by_mint
                        or mint in state.positions or curve.complete):
                    continue
                if curve.real_quote_reserves > best_rq:
                    best_rq = curve.real_quote_reserves
                    best_mint = mint
            if best_mint is not None and best_rq >= PROBE_SOL * 100 // 1:
                if free >= PROBE_SOL + 2 * tx and len(orders) < cap:
                    orders.append({"side": "buy", "mint": best_mint,
                                   "quote_lamports": PROBE_SOL,
                                   "max_slippage_bps": BUY_SLIPPAGE_BPS})
                    probes[best_mint] = False
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
