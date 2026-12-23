"""Leader Rotation: cross-sectional momentum with breadth-scaled exposure.

Every 12 bars rank the universe by 24h return, hold the top 3 that are also
above their EMA12, and scale each position by market breadth (share of the
universe above EMA12): full size in a broad uptrend, half in a narrow one,
cash when breadth collapses. A trailing stop per position cuts leaders that
roll over between rebalances. Long only, deterministic, stdlib only.
Speaks agent-fun/bars-replay/v1 directly.
"""
import json
import sys

TOP_N = 3
REBALANCE_EVERY = 12
LOOKBACK = 24
TRAIL_STOP_BPS = 220


def ema(values, span):
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.warmup = hello.get("warmup_bars", 0)
        self.closes = {s: [] for s in self.symbols}
        self.peak = {}          # symbol -> highest close since entry
        self.entering = None    # buys queued for the bar after sells fill
        self.next_rebalance = max(LOOKBACK, self.warmup)
        self.trades = 0
        self.cid = 0

    def order(self, side, symbol, amount):
        self.cid += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {"side": side, "client_id": f"o{self.cid}", "symbol": symbol,
                key: str(int(amount)), "max_slippage_bps": 300}

    def breadth(self):
        votes = total = 0
        for s in self.symbols:
            c = self.closes[s]
            if len(c) >= 8:
                total += 1
                if c[-1] > ema(c[-12:], 12):
                    votes += 1
        return votes, total

    def leaders(self):
        ranked = []
        for s in self.symbols:
            c = self.closes[s]
            if len(c) > LOOKBACK and c[-1] > ema(c[-12:], 12):
                ranked.append((c[-1] / c[-1 - LOOKBACK], s))
        ranked.sort(reverse=True)
        # Only leaders with a genuinely positive 24h drift (>100 bps, clears
        # fees with room); in a flat tape the bot holds cash instead of churn.
        return [s for r, s in ranked if r > 1.01][:TOP_N]

    def buys(self, want, positions, cash, equity):
        votes, total = self.breadth()
        if total == 0 or votes * 2 < total:
            return []  # breadth collapsed: stay in cash
        exposure_bps = 7200 if votes * 3 >= total * 2 else 4200
        per = equity * exposure_bps // 10000 // TOP_N
        orders = []
        for s in want:
            if s in positions:
                continue
            spend = min(cash, per, equity * 2400 // 10000)
            if spend < 1000000:
                continue
            orders.append(self.order("buy", s, spend))
            cash -= spend
            self.peak[s] = self.closes[s][-1]
        return orders

    def on_batch(self, seq, batch):
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: p for p in account["positions"]}
        for bar in batch["bars"]:
            if bar["symbol"] in self.closes:
                self.closes[bar["symbol"]].append(int(bar["c"]))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.trades += 1
        if seq < self.warmup:
            return []

        # Trailing stops run every bar, rebalance or not.
        stops = []
        for s, pos in sorted(positions.items()):
            c = self.closes[s]
            if not c:
                continue
            self.peak[s] = max(self.peak.get(s, c[-1]), c[-1])
            if (self.peak[s] - c[-1]) * 10000 // self.peak[s] >= TRAIL_STOP_BPS:
                stops.append(self.order("sell", s, int(pos["qty"])))
                self.peak.pop(s, None)
        if stops:
            return stops

        if self.entering is not None:
            want, self.entering = self.entering, None
            return self.buys(want, positions, cash, equity)

        if seq < self.next_rebalance:
            # Late guardrail: if rotation never traded, buy the leaders small.
            if seq >= 60 and self.trades < 8 and not positions:
                return self.buys(self.leaders() or self.symbols[:3], positions, cash, equity)
            return []
        self.next_rebalance = seq + REBALANCE_EVERY
        want = self.leaders()
        sells = [self.order("sell", s, int(p["qty"]))
                 for s, p in sorted(positions.items()) if s not in want]
        for s in list(self.peak):
            if s not in want and s not in positions:
                self.peak.pop(s, None)
        if sells:
            self.entering = want  # sell proceeds fund buys next bar
            return sells
        return self.buys(want, positions, cash, equity)


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        if msg.get("type") == "hello":
            bot = Bot(msg)
        elif msg.get("type") == "batch":
            orders = bot.on_batch(msg["seq"], msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif msg.get("type") == "done":
            return


if __name__ == "__main__":
    main()
