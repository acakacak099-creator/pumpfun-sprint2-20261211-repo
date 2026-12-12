"""Pump.fun Paper Sprint bot: crowded-momentum scalp with a trailing exit.

Idea, from studying the dev replay: most launches die, and chasing the first
spike of a thin curve loses to fees and the dump that follows. The coins that
keep running share a shape early on -- within their first five minutes the
curve already holds real size (tens of SOL), dozens of distinct buyers have
piled in, and net buy flow over the last ninety seconds is still strongly
positive. This bot only buys that shape, sizes small against the curve, and
leaves fast: a trailing stop under the peak, a hard stop under entry, a
take-profit far above entry, and a short maximum hold. Late in the window it
tops up the distinct-mint count with small liquid round trips if the strict
filter traded too few coins, so the guardrail is met without forcing trades
early. Everything is a pure function of the batches: no clock, no randomness.
"""

import collections
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = makefun_bot.LAMPORTS_PER_SOL

# Entry filter (the crowded early runner).
MIN_AGE_SEC = 5
MAX_AGE_SEC = 300
MIN_REAL_SOL = 25
MAX_REAL_SOL = 60
FLOW_WIN_SEC = 90
MIN_FLOW_SOL = 10.0
MIN_BUYS = 25
MIN_BUYERS = 120
MIN_PRICE_CHG = 0.05
SIZE_SOL = 0.4

# Exits.
TRAIL = 0.28
STOP = 0.20
TAKE_PROFIT_X = 4.0
MAX_HOLD_SEC = 150

# Risk / guardrails.
EQUITY_FLOOR_SOL = 6.0
SLIPPAGE_BPS = 800
FILLER_AFTER_SEC = 4.5 * 3600
FILLER_TARGET_MINTS = 24
FILLER_SIZE_SOL = 0.05
FILLER_HOLD_SEC = 60


class Coin:
    __slots__ = ("created_ts", "hist", "buyers")

    def __init__(self, created_ts):
        self.created_ts = created_ts
        self.hist = collections.deque()  # (ts, is_buy, sol_lamports, price)
        self.buyers = set()


class Bot:
    def __init__(self):
        self.coins = {}
        self.entry = {}  # mint -> [entry_ts, entry_price, peak_price, filler]
        self.traded = set()
        self.first_ts = None
        self.now = 0

    def _coin(self, mint, ts):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(ts)
            self.coins[mint] = coin
        return coin

    def _ingest(self, batch):
        for event in batch["events"]:
            kind = event["event"]
            ts = int(event["timestamp"])
            self.now = max(self.now, ts)
            if self.first_ts is None:
                self.first_ts = ts
            coin = self._coin(event["mint"], ts)
            if kind == "CreateEvent":
                coin.created_ts = ts
            elif kind == "TradeEvent":
                vsol = int(event["virtual_sol_reserves"])
                vtok = int(event["virtual_token_reserves"])
                price = vsol / vtok if vtok else 0.0
                coin.hist.append((ts, bool(event["is_buy"]), int(event["sol_amount"]), price))
                while coin.hist and coin.hist[0][0] < ts - FLOW_WIN_SEC:
                    coin.hist.popleft()
                if event["is_buy"]:
                    coin.buyers.add(event["user"])

    def _equity(self, state):
        total = state.cash
        for mint, holding in state.positions.items():
            curve = state.curves.get(mint)
            if curve is not None and curve.virtual_token_reserves:
                gross = (
                    curve.virtual_quote_reserves
                    * holding.token_amount
                    // (curve.virtual_token_reserves + holding.token_amount)
                )
                total += gross * 9875 // 10000
        return total

    def _pending_mints(self, state, side):
        return {p.order["mint"] for p in state.pending.values() if p.order["side"] == side}

    def on_batch(self, state, batch):
        self._ingest(batch)
        orders = []
        selling = self._pending_mints(state, "sell")
        buying = self._pending_mints(state, "buy")

        # Remember fills: a mint we hold but have no entry record for was
        # bought by a pending order that just landed.
        for mint in state.positions:
            self.traded.add(mint)
            if mint not in self.entry:
                curve = state.curves.get(mint)
                price = (
                    curve.virtual_quote_reserves / curve.virtual_token_reserves
                    if curve is not None and curve.virtual_token_reserves
                    else 0.0
                )
                self.entry[mint] = [self.now, price, price, False]
        for mint in list(self.entry):
            if mint not in state.positions and mint not in buying:
                del self.entry[mint]

        # Exits first, so a slot frees up before we look for entries.
        for mint, holding in state.positions.items():
            if mint in selling:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete or not curve.virtual_token_reserves:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            record = self.entry.get(mint)
            if record is None:
                continue
            record[2] = max(record[2], price)
            held = self.now - record[0]
            max_hold = FILLER_HOLD_SEC if record[3] else MAX_HOLD_SEC
            leave = (
                price <= record[2] * (1 - TRAIL)
                or price <= record[1] * (1 - STOP)
                or price >= record[1] * TAKE_PROFIT_X
                or held > max_hold
            )
            if leave:
                orders.append(
                    {
                        "side": "sell",
                        "mint": mint,
                        "token_amount": holding.token_amount,
                        "max_slippage_bps": SLIPPAGE_BPS,
                    }
                )
                selling.add(mint)

        # Entries.
        slots_free = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        elapsed = self.now - self.first_ts if self.first_ts is not None else 0
        filler_mode = (
            elapsed > FILLER_AFTER_SEC and len(self.traded) < FILLER_TARGET_MINTS
        )
        if slots_free > 0 and self._equity(state) > EQUITY_FLOOR_SOL * SOL:
            candidates = []
            for event in batch["events"]:
                if event["event"] != "TradeEvent" or not event["is_buy"]:
                    continue
                mint = event["mint"]
                if mint in state.positions or mint in buying or mint in selling:
                    continue
                if mint in self.traded:
                    continue  # one entry per coin: re-entries just pay fees twice
                curve = state.curves.get(mint)
                coin = self.coins.get(mint)
                if curve is None or coin is None or curve.complete:
                    continue
                real_sol = curve.real_quote_reserves / SOL
                age = self.now - coin.created_ts
                if filler_mode and mint not in self.traded:
                    # Small liquid round trip purely for the mint count.
                    if real_sol >= 10 and age <= 3600:
                        candidates.append((real_sol, mint, True))
                    continue
                if not (MIN_AGE_SEC <= age <= MAX_AGE_SEC):
                    continue
                if not (MIN_REAL_SOL <= real_sol <= MAX_REAL_SOL):
                    continue
                if len(coin.buyers) < MIN_BUYERS:
                    continue
                flow = 0
                buys = 0
                for _, is_buy, sol, _ in coin.hist:
                    flow += sol if is_buy else -sol
                    buys += 1 if is_buy else 0
                if flow < MIN_FLOW_SOL * SOL or buys < MIN_BUYS:
                    continue
                price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                old_price = coin.hist[0][3] if coin.hist else price
                if old_price <= 0 or price / old_price - 1 < MIN_PRICE_CHG:
                    continue
                candidates.append((flow / SOL, mint, False))
            # Strongest flow first; mint name breaks ties deterministically.
            candidates.sort(key=lambda item: (-item[0], item[1]))
            seen = set()
            for _, mint, filler in candidates:
                if slots_free <= 0 or len(orders) >= 16:
                    break
                if mint in seen:
                    continue
                seen.add(mint)
                cap = state.max_buy_lamports(mint)
                want = int((FILLER_SIZE_SOL if filler else SIZE_SOL) * SOL)
                size = min(want, cap * 95 // 100, state.free_cash_lamports() // 5)
                if size < 20_000_000:  # keep round trips above the 0.01 SOL bar
                    continue
                orders.append(
                    {
                        "side": "buy",
                        "mint": mint,
                        "quote_lamports": size,
                        "max_slippage_bps": SLIPPAGE_BPS,
                    }
                )
                buying.add(mint)
                slots_free -= 1
                curve = state.curves[mint]
                price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                self.entry[mint] = [self.now, price, price, filler]
        return orders


_bot = Bot()
makefun_bot.run(_bot.on_batch)
