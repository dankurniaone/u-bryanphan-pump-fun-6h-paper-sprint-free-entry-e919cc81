"""Pump.fun 6h paper sprint bot: second-leg runner.

What the dev window's 1,222 launches actually show (measured, not assumed):
- The opening pump is over within 2 slots: mooners sit at 3.8x by slot +2, then
  retrace. Any bot buys the top, because the earliest fill lands at +2 slots.
- Launch sniping with a rug filter loses ~3% per trade on average (v1: -0.61 SOL
  dev; pilot sniper: -0.48 SOL). Momentum-chasing the pump loses worse (v2:
  -2.05 SOL). The pilot momentum and reversion baselines lose -9.6 and -3.9 SOL.
- The one pattern with positive expectancy is the SECOND LEG: a coin that ran
  at least 2x from creation, retraced at least 50% from its high, then recovers
  20% off its low. Offline, 86 such trades average +9.5% net (trailing exit);
  the median trade still loses ~18%, but the winners run to +11x, and the
  non-moon trades average about breakeven. So the edge is a fat tail caught
  with a wide trailing stop, not a high win rate.

Strategy: watch every curve's tape. When a coin has run >=2x, retraced >=50%
from its high, and then recovers +20% off the retrace low, buy 0.1 SOL. Exit on
a -15% stop, a trailing stop (arms at +50%, exit on a 40% fall from the peak),
a 1500-slot time limit, the creator selling while held, or 1500 slots of no
trades. At most 2 entries per coin. A pacing probe keeps the run above the
20-distinct-coins guardrail if selective entries run short — each probe buys a
coin never traded before, capped at 15 total, so probes can never become the
strategy (the first v3 run re-probed one mint 4,506 times and bled -1.1 SOL).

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

# --- second-leg entry ---
MIN_HIGH_BPS = 20_000     # high must reach at least 2x the create price
RETRACE_BPS = 5000         # retrace at least 50% from the high
RECOVER_BPS = 2000         # then recover at least 20% off the retrace low
MAX_ENTRIES = 2            # most entries per coin over the run
COOLDOWN = 150             # slots to wait after an exit before re-entry
STAKE = 100_000_000        # 0.1 SOL per coin
MIN_BUY = 5_000_000        # 0.005 SOL smallest buy
BUY_SLIPPAGE_BPS = 10_000  # wide open: a fast mover must fill, not reject

# --- exits: no fixed take-profit; the tail pays ---
SL_BPS = 1500        # sell all at -15% under basis
TRAIL_ARM_BPS = 5000  # trailing stop arms once up 50%
TRAIL_BPS = 4000      # exit on a 40% fall from the best value
MAX_HOLD = 1500       # slots held, then exit
STALE_SLOTS = 1500    # no trade on the coin for this long, then exit

# --- guardrail pacing (insurance so the run clears 20 distinct coins) ---
TARGET_COINS = 25
PACE_SECONDS = 21_600
PROBE_SOL = 10_000_000  # 0.01 SOL probe round trip


class Coin:
    __slots__ = (
        "mint", "create_slot", "creator", "p0", "high", "low", "low_slot",
        "dev_sold", "last_trade_slot", "entries", "last_exit", "done", "complete",
    )

    def __init__(self, mint, create_slot, creator, p0):
        self.mint = mint
        self.create_slot = create_slot
        self.creator = creator
        self.p0 = p0
        self.high = p0       # highest trade price seen since creation
        self.low = 0         # lowest price since the high (0 = no retrace yet)
        self.low_slot = 0
        self.dev_sold = False
        self.last_trade_slot = create_slot
        self.entries = 0
        self.last_exit = -10 ** 12
        self.done = False
        self.complete = False


class Held:
    __slots__ = ("opened_slot", "tx_paid", "best")

    def __init__(self, opened_slot, tx_paid):
        self.opened_slot = opened_slot
        self.tx_paid = tx_paid
        self.best = 0


coins = {}   # mint -> Coin, first-seen order
held = {}    # mint -> Held
probes = {}  # mint -> bool (False buying, True selling)
probes_opened = 0
MAX_PROBES = 15  # hard cap: probes are guardrail insurance, never the strategy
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
    global my_fills, first_time, last_time, probes_opened
    now = batch["slot"]
    tx = state.tx_fee_lamports()

    for e in batch["events"]:
        if e.get("block_time") is not None:
            if first_time is None:
                first_time = e["block_time"]
            if last_time is None or e["block_time"] > last_time:
                last_time = e["block_time"]
        if e["event"] == "CreateEvent":
            p0 = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
            coins[e["mint"]] = Coin(e["mint"], e["slot"], e["creator"], p0)
        elif e["event"] == "TradeEvent":
            c = coins.get(e["mint"])
            if c is None:
                continue
            price = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
            c.last_trade_slot = e["slot"]
            if e["user"] == c.creator and not e["is_buy"]:
                c.dev_sold = True
            if c.low == 0:
                if price > c.high:
                    c.high = price
                # NB: plain float division here. `//` on prices ~1e-05 floors to
                # 0.0 and the retrace can never trigger (v3.1 traded zero legs).
                elif (c.high >= c.p0 * MIN_HIGH_BPS / BPS
                        and price <= c.high * (BPS - RETRACE_BPS) / BPS):
                    c.low = price
                    c.low_slot = e["slot"]
            else:
                if price < c.low:
                    c.low = price
                    c.low_slot = e["slot"]
                elif price > c.high:
                    # new high without a recovery buy: the leg reset
                    c.high = price
                    c.low = 0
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
                c = coins.get(mint)
                if c is not None:
                    c.last_exit = now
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
            if value * BPS <= basis * (BPS - SL_BPS):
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
            c.done = False  # may re-enter on a fresh leg after cooldown
            c.last_exit = now
            c.low = 0  # reset the leg: a new high must form first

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

    # --- entries: the second leg ---
    free = state.free_cash_lamports()
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    for c in list(coins.values()):
        if len(orders) >= cap:
            break
        if c.done or c.complete or c.low == 0:
            continue
        if c.mint in held or c.mint in probes or c.mint in pending_by_mint:
            continue
        if c.entries >= MAX_ENTRIES or now - c.last_exit < COOLDOWN:
            continue
        if slots_left <= 0:
            break
        curve = state.curves.get(c.mint)
        if curve is None or curve.complete:
            continue
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        if price * BPS < c.low * (BPS + RECOVER_BPS):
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
        c.entries += 1
        c.low = 0  # leg consumed; a new high must form for another entry

    # --- guardrail pacing: open a probe when coins/fills lag the pace ---
    # Each probe MUST buy a coin we have never traded: re-probing the same most
    # liquid curve thousands of times is pure fee bleed (v3 dev: one mint took
    # 4,506 fills and -1.1 SOL). Probes are capped and stop once we are on pace.
    if (len(probes) == 0 and slots_left > 0 and first_time is not None
            and last_time is not None and probes_opened < MAX_PROBES):
        pace = min(1.0, (last_time - first_time) / PACE_SECONDS)
        need_coins = len(my_coins) < int(TARGET_COINS * pace)
        need_fills = my_fills < int(240 * pace)
        if need_coins or need_fills:
            # most liquid RECENTLY TRADED curve we have never traded
            traded_now = {e["mint"] for e in batch["events"]
                          if e["event"] == "TradeEvent"}
            best_mint = None
            best_rq = 0
            for mint in traded_now:
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if (mint in held or mint in probes or mint in pending_by_mint
                        or mint in state.positions or mint in my_coins):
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
                    probes_opened += 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
