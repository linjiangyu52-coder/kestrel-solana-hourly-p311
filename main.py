"""Solana hourly bars bot: signal-scaled momentum rotation plus a dip-buy sleeve.

Two sleeves share one book (long only, 7 symbols, hourly bars, 72h scored window):

1. Momentum sleeve (checked every 6 bars): rank symbols by a blend of 6/12/24h
   returns and distance above a 24-bar EMA, penalised by realised volatility.
   Position size is not binary: each of the top names gets a target weight that
   grows sigmoidally with its score and with market breadth (share of symbols
   with positive 12h return). Strong, broad uptrends therefore end up near the
   25% per-name cap in four names; weak or falling markets stay mostly in cash,
   which is how the bot tries to beat an equal-weight buy-and-hold baseline in
   both directions instead of only in rallies.

2. Dip sleeve (checked every 2 bars): a symbol down hard over 12h with a low
   RSI that has stopped falling gets a small starter position, exited on a
   modest take-profit, a stop, or a time limit. This harvests hourly bounce
   behaviour that pure momentum misses in choppy tape.

Risk exits run every bar: a hard stop from average entry, and a trailing stop
once a position is comfortably in profit. Late in the window new buys stop and
the book is wound down so the forced flatten at the end is not a surprise.
A minimum-activity guard makes small probe rotations if too few orders have
been sent by the second half, so the entry clears the minimum-trades bar even
in a dead market.

Deterministic: no clock, no randomness, no network, no environment reads.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- tunables -------------------------------------------------------------
REBALANCE_EVERY = 12        # bars between momentum re-ranks
DIP_CHECK_EVERY = 3        # bars between dip scans
TOP_K = 5                  # momentum names held at most
CAP_WEIGHT = 0.24          # per-name target cap (harness cap is 0.25)
SCORE_MID = 0.018          # score at which a name gets half its cap weight
SCORE_SCALE = 0.012        # sigmoid steepness around SCORE_MID
PROBE_WEIGHT = 0.045       # minimum weight for the single best name
STOP_LOSS = 0.040          # hard stop from average entry
TRAIL_ARM = 0.015          # gain needed before the trailing stop arms
TRAIL_DROP = 0.022         # drop from peak that triggers the trailing exit
EXIT_SCORE = -0.032        # score below which a held name is dropped at once
HOLD_SCORE = -0.004         # held name outside top-K is sold below this score
COOLDOWN = 8               # bars a stopped-out name cannot be re-bought
DIP_DROP_12H = -0.028      # 12h fall that qualifies as a dip
DIP_RSI_MAX = 34.0
DIP_SIZE = 0.055           # starter weight for a dip position (small: bounces fail often)
DIP_TAKE_PROFIT = 0.019
DIP_STOP = 0.024
DIP_MAX_HOLD = 12          # bars
DIP_MAX_POSITIONS = 3
WINDOW_BARS = 72           # scored bars in this competition
LATE_NO_BUY = 64           # elapsed bars after which no new buys
MIN_ORDERS_BY = 44         # elapsed bar by which activity is checked
MIN_ORDERS = 8
MAX_SLIPPAGE_BPS = 180     # generous enough for impact, tight vs gaps


class Bot:
    def __init__(self):
        self.history = {}      # symbol -> list of closes (floats, scaled)
        self.entry_px = {}     # symbol -> average entry close-equivalent
        self.peak_px = {}      # symbol -> highest close since entry
        self.dip_since = {}    # symbol -> seq the dip position opened
        self.cooldown_until = {}
        self.orders_sent = 0
        self.opened_seq = {}
        self.first_seq = None

    # -- indicators --------------------------------------------------------
    def closes(self, symbol):
        return self.history.get(symbol, [])

    def ret(self, symbol, hours):
        c = self.closes(symbol)
        h = min(hours, len(c) - 1)
        if h <= 0 or c[-1 - h] <= 0:
            return 0.0
        return c[-1] / c[-1 - h] - 1.0

    def ema_gap(self, symbol, span=24):
        c = self.closes(symbol)
        if len(c) < 8:
            return 0.0
        k = 2.0 / (span + 1)
        ema = c[max(0, len(c) - 48)]
        for px in c[max(0, len(c) - 48) + 1:]:
            ema = px * k + ema * (1.0 - k)
        return c[-1] / ema - 1.0 if ema > 0 else 0.0

    def volatility(self, symbol, hours=24):
        c = self.closes(symbol)[-(hours + 1):]
        if len(c) < 6:
            return 0.01
        rets = [math.log(c[i] / c[i - 1]) for i in range(1, len(c)) if c[i - 1] > 0]
        if len(rets) < 4:
            return 0.01
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return math.sqrt(var)

    def rsi(self, symbol, hours=14):
        c = self.closes(symbol)
        hours = min(hours, len(c) - 1)
        if hours < 4:
            return 50.0
        gains = losses = 0.0
        for i in range(len(c) - hours, len(c)):
            d = c[i] - c[i - 1]
            gains += max(d, 0.0)
            losses += max(-d, 0.0)
        if losses == 0:
            return 100.0
        return 100.0 - 100.0 / (1.0 + gains / losses)

    def score(self, symbol):
        s = (0.45 * self.ret(symbol, 6)
             + 0.85 * self.ret(symbol, 12)
             + 0.65 * self.ret(symbol, 24)
             + 0.90 * self.ema_gap(symbol)
             - 0.40 * self.volatility(symbol))
        # Parabolic names are trimmed: a 24h move already beyond +6% has
        # usually spent its hourly momentum and mean-reverts harder.
        s -= 0.50 * max(0.0, self.ret(symbol, 24) - 0.06)
        # Oversold-and-stabilising names get a small bounce credit so the
        # momentum sleeve does not fight the dip sleeve.
        if self.rsi(symbol) < 35.0 and self.ret(symbol, 2) > 0:
            s += 0.006
        return s

    # -- order helpers -----------------------------------------------------
    def buy_order(self, state, symbol, target_weight):
        equity = state.equity
        held = state.positions.get(symbol)
        current = state.value(symbol, held.qty) if held else 0
        target = int(target_weight * equity)
        diff = target - current
        room = state.weight_room(symbol)
        spend = min(diff, room, state.cash)
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        if spend < max(min_notional, equity // 100):
            return None
        return {"side": "buy", "symbol": symbol,
                "notional_quote_units": spend, "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell_order(self, state, symbol, fraction=1.0):
        held = state.positions.get(symbol)
        if not held or held.qty <= 0:
            return None
        qty = int(held.qty * fraction)
        if qty <= 0:
            return None
        return {"side": "sell", "symbol": symbol, "qty": qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # -- main callback -----------------------------------------------------
    def on_batch(self, state, batch):
        symbols = [s["symbol"] for s in state.hello["symbols"]]
        for symbol in symbols:
            close = state.close(symbol)
            if close is not None:
                scale = state.symbols[symbol]["price_scale"]
                self.history.setdefault(symbol, []).append(close / (10 ** scale))
        if state.warming_up:
            return []
        if self.first_seq is None:
            self.first_seq = state.seq
        elapsed = state.seq - self.first_seq
        equity = state.equity
        if equity <= 0:
            return []

        # Track entry/peak reference prices from the live book.
        for symbol, held in state.positions.items():
            px = self.closes(symbol)[-1] if self.closes(symbol) else None
            if px is None:
                continue
            if symbol not in self.entry_px:
                self.opened_seq.setdefault(symbol, state.seq)
                # cost includes fees; convert to a per-unit reference close.
                value = state.value(symbol, held.qty)
                self.entry_px[symbol] = px * (held.cost / value) if value > 0 else px
                self.peak_px[symbol] = px
            self.peak_px[symbol] = max(self.peak_px.get(symbol, px), px)
        for symbol in list(self.entry_px):
            if symbol not in state.positions:
                self.entry_px.pop(symbol, None)
                self.peak_px.pop(symbol, None)
                self.dip_since.pop(symbol, None)
                self.opened_seq.pop(symbol, None)

        scores = {s: self.score(s) for s in symbols if len(self.closes(s)) >= 7}
        if not scores:
            return []

        ranked = sorted(scores, key=lambda s: (-scores[s], s))
        breadth = sum(1 for s in scores if self.ret(s, 12) > 0) / len(scores)
        orders = []
        sold = set()

        # 1) Risk exits, every bar.
        for symbol in list(state.positions):
            c = self.closes(symbol)
            if not c or symbol not in self.entry_px:
                continue
            gain = c[-1] / self.entry_px[symbol] - 1.0
            peak = self.peak_px.get(symbol, c[-1])
            is_dip = symbol in self.dip_since
            reason = None
            if gain <= -STOP_LOSS or (is_dip and gain <= -DIP_STOP):
                reason = "stop"
            elif gain >= TRAIL_ARM and c[-1] <= peak * (1.0 - TRAIL_DROP):
                reason = "trail"
            elif is_dip and gain >= DIP_TAKE_PROFIT:
                reason = "dip-tp"
            elif is_dip and state.seq - self.dip_since[symbol] >= DIP_MAX_HOLD:
                reason = "dip-time"
            elif (not is_dip and state.seq - self.opened_seq.get(symbol, state.seq) >= 30
                    and gain < 0.008):
                reason = "stale"
            elif (not is_dip and scores.get(symbol, 0.0) <= EXIT_SCORE and gain < 0.01
                    and state.seq - self.opened_seq.get(symbol, state.seq) >= 4):
                reason = "score"
            if reason:
                o = self.sell_order(state, symbol)
                if o:
                    orders.append(o)
                    sold.add(symbol)
                    self.cooldown_until[symbol] = state.seq + COOLDOWN
                    self.dip_since.pop(symbol, None)

        late = elapsed >= LATE_NO_BUY

        # 2) Momentum sleeve rebalance.
        if elapsed % REBALANCE_EVERY == 0 and not late:
            want = ranked[:TOP_K]
            for symbol in list(state.positions):
                if symbol in sold or symbol in want:
                    continue
                if scores.get(symbol, 0.0) < HOLD_SCORE and symbol not in self.dip_since:
                    o = self.sell_order(state, symbol)
                    if o:
                        orders.append(o)
                        sold.add(symbol)
            cash_left = state.cash
            for rank, symbol in enumerate(want):
                if symbol in sold or self.cooldown_until.get(symbol, -1) > state.seq:
                    continue
                cap = CAP_WEIGHT if (elapsed >= 24 and breadth >= 0.4) or breadth >= 0.7 else 0.12
                weight = cap / (1.0 + math.exp(-(scores[symbol] - SCORE_MID) / SCORE_SCALE))
                weight *= 0.45 + 0.70 * breadth
                if rank == 0 and scores[symbol] > -0.01:
                    weight = max(weight, PROBE_WEIGHT)
                if scores[symbol] <= 0 and rank > 0:
                    weight = 0.0
                weight = min(cap, weight)
                held = state.positions.get(symbol)
                current = state.value(symbol, held.qty) if held else 0
                diff = int(weight * equity) - current
                if diff > max(equity // 100, 70_000_000):
                    o = self.buy_order(state, symbol, weight)
                    if o and o["notional_quote_units"] <= cash_left:
                        orders.append(o)
                        cash_left -= o["notional_quote_units"]
                elif diff < -max(equity // 40, 150_000_000) and held:
                    frac = min(1.0, -diff / current) if current > 0 else 1.0
                    o = self.sell_order(state, symbol, frac)
                    if o:
                        orders.append(o)
                        sold.add(symbol)

        # 3) Dip sleeve.
        if elapsed % DIP_CHECK_EVERY == 0 and not late:
            dip_held = len([s for s in self.dip_since if s in state.positions])
            cands = []
            for symbol in symbols:
                if symbol in sold or symbol in state.positions:
                    continue
                if self.cooldown_until.get(symbol, -1) > state.seq:
                    continue
                if len(self.closes(symbol)) < 13:
                    continue
                if (self.ret(symbol, 12) <= DIP_DROP_12H
                        and self.rsi(symbol) <= DIP_RSI_MAX
                        and self.ret(symbol, 3) > 0.0
                        and self.ret(symbol, 24) > -0.065):
                    cands.append((self.ret(symbol, 12), symbol))
            cands.sort()
            for _, symbol in cands[:max(0, DIP_MAX_POSITIONS - dip_held)]:
                o = self.buy_order(state, symbol, DIP_SIZE)
                if o:
                    orders.append(o)
                    self.dip_since[symbol] = state.seq

        # 4) Minimum-activity guard: small probe rotation if the market has
        # been too quiet to clear the minimum-trades bar.
        if elapsed >= MIN_ORDERS_BY and self.orders_sent + len(orders) < MIN_ORDERS and not late:
            best = ranked[0]
            if (best not in state.positions and best not in sold
                    and self.cooldown_until.get(best, -1) <= state.seq):
                o = self.buy_order(state, best, 0.05)
                if o:
                    orders.append(o)
            elif state.positions:
                worst = min(state.positions, key=lambda s: scores.get(s, 0.0))
                if worst not in sold:
                    o = self.sell_order(state, worst)
                    if o:
                        orders.append(o)
                        self.cooldown_until[worst] = state.seq + 2

        # 5) Wind down into the close of the window.
        if elapsed >= WINDOW_BARS - 2:
            for symbol in list(state.positions):
                if symbol not in sold:
                    o = self.sell_order(state, symbol)
                    if o:
                        orders.append(o)
                        sold.add(symbol)

        cap = state.hello["caps"]["max_orders_per_bar"]
        orders = orders[:cap]
        self.orders_sent += len(orders)
        return orders


if __name__ == "__main__":
    _bot = Bot()
    makefun_bars.run(_bot.on_batch)
