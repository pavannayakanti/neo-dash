"""Do the five swing rules beat simply holding NIFTYBEES? Same money, same dates, charges included.

Unlike the per-rule replay, this runs one real-sized account: limited cash, one trade per stock, and the strongest
stock when several match. A signal at one day's close is bought at the next day's open. Within a day the low is
tested before the high. Nothing here uses prices from after the day being decided.
"""
import json
import math
import os
from bisect import bisect_right
from pathlib import Path

import clock

HOLD = "NIFTYBEES"
WARMUP = 51                 # the longest look-back of any swing rule
MIN_SESSIONS = 20
JUMP = .25                  # an overnight move this large is almost always a split or bonus, not a real gain or loss


def merge_bars(*sources):
    """One list of daily bars in date order. Later sources win."""
    by_date = {b["date"]: b for bars in sources for b in bars}
    return [by_date[d] for d in sorted(by_date)]


def has_jump(bars):
    return any(abs(b["open"] / a["close"] - 1) > JUMP for a, b in zip(bars, bars[1:]) if a["close"])


def _drawdown(values):
    peak, worst = values[0], 0.0
    for v in values:
        peak = max(peak, v)
        worst = min(worst, v / peak - 1)
    return round(worst * 100, 1)


def run_rules(daily, dates, signal, costs, capital, trade_value, slippage, stop_pct=5, target_pct=10, max_sessions=15,
              rules=("R1", "R2", "R3", "R4", "R5")):
    """dates: the sessions to trade on. daily must also hold the bars before them."""
    index = {s: [b["date"] for b in bars] for s, bars in daily.items()}
    cash, open_trades, done, waiting, curve, invested = capital, [], [], [], [], []
    fee = lambda side, value: costs.leg("cash", "CNC", side, value, "delivery")["total"]

    def close(t, price, day, reason):
        nonlocal cash
        price *= 1 - slippage
        out = fee("S", price * t["qty"])
        gross = (price - t["entry"]) * t["qty"]
        cash += price * t["qty"] - out
        t.update(exit_date=day, exit=price, reason=reason, gross=gross, charges=t["fee"] + out, net=gross - t["fee"] - out)
        done.append(t)

    for day in dates:
        today = {}
        for s, bars in daily.items():
            i = bisect_right(index[s], day) - 1
            if i >= 0 and index[s][i] == day:
                today[s] = i
        for rule, s in waiting:
            if s not in today or any(t["symbol"] == s for t in open_trades):
                continue
            entry = daily[s][today[s]]["open"] * (1 + slippage)
            qty = math.floor(min(trade_value, cash) / entry)
            cost = fee("B", entry * qty) if qty else 0
            if qty and entry * qty + cost > cash:
                qty -= 1
                cost = fee("B", entry * qty) if qty else 0
            if qty < 1:
                continue
            cash -= entry * qty + cost
            open_trades.append({"finger": rule, "symbol": s, "entry_date": day, "entry": entry, "qty": qty, "fee": cost,
                                "stop": entry * (1 - stop_pct / 100), "target": entry * (1 + target_pct / 100), "age": 0})
        waiting = []
        still = []
        for t in open_trades:
            if t["symbol"] not in today:
                still.append(t)
                continue
            b = daily[t["symbol"]][today[t["symbol"]]]
            if b["open"] <= t["stop"]:
                close(t, b["open"], day, "stop")
            elif b["low"] <= t["stop"]:
                close(t, t["stop"], day, "stop")
            elif b["open"] >= t["target"]:
                close(t, b["open"], day, "target")
            elif b["high"] >= t["target"]:
                close(t, t["target"], day, "target")
            elif t["age"] >= max_sessions:
                close(t, b["close"], day, "time limit")
            else:
                t["age"] += 1
                still.append(t)
        open_trades = still
        price = lambda s: daily[s][bisect_right(index[s], day) - 1]["close"]
        held = sum(price(t["symbol"]) * t["qty"] for t in open_trades)
        curve.append(cash + held)
        invested.append(held / (cash + held))
        if day != dates[-1]:
            busy = {t["symbol"] for t in open_trades}
            found = {r: [] for r in rules}
            for s, i in today.items():
                if s in busy or i < WARMUP - 1 or daily[s][i]["close"] > trade_value:
                    continue
                history = daily[s][max(0, i - 79):i + 1]
                for r in rules:
                    if signal(r, history):
                        found[r].append((history[-1]["close"] / history[-2]["close"], s))
            taken = set()
            for r in rules:
                best = next((s for _, s in sorted(found[r], reverse=True) if s not in taken), None)
                if best:
                    taken.add(best)
                    waiting.append((r, best))
    for t in open_trades:                       # sell what's left, so both sides pay to get out
        close(t, daily[t["symbol"]][bisect_right(index[t["symbol"]], dates[-1]) - 1]["close"], dates[-1], "end of test")
    curve[-1] = cash
    return {"final": cash, "curve": curve, "trades": done, "invested": sum(invested) / len(invested) * 100}


def hold(bars, dates, costs, capital, slippage):
    by_date = {b["date"]: b for b in bars}
    fee = lambda side, value: costs.leg("cash", "CNC", side, value, "delivery")["total"]
    entry = by_date[dates[0]]["open"] * (1 + slippage)
    qty = math.floor(capital / entry)
    while qty and entry * qty + fee("B", entry * qty) > capital:
        qty -= 1
    cash = capital - entry * qty - fee("B", entry * qty)
    curve = [cash + by_date[d]["close"] * qty for d in dates]
    out = by_date[dates[-1]]["close"] * (1 - slippage) * qty
    curve[-1] = cash + out - fee("S", out)
    return {"final": curve[-1], "curve": curve}


def compare(daily, signal, costs, low_costs, capital=50000, trade_value=5000, slippage=.0003, skip=(), **limits):
    """The whole comparison, ready for the page. {"ready": False, "why": ...} if there isn't enough history."""
    base = daily.get(HOLD) or []
    dates = [b["date"] for b in base][WARMUP:]
    if len(dates) < MIN_SESSIONS:
        return {"ready": False, "why": f"{HOLD} needs at least {WARMUP + MIN_SESSIONS} days of price history; {len(base)} loaded."}
    if has_jump(base):
        return {"ready": False, "why": f"{HOLD}'s price history has a jump that looks like a split, so it can't be used."}
    dropped = sorted(s for s, b in daily.items() if s not in skip and s != HOLD and has_jump(b))
    stocks = {s: b for s, b in daily.items() if s not in skip and s != HOLD and s not in dropped and len(b) >= WARMUP}
    args = (capital, trade_value, slippage)
    rules = run_rules(stocks, dates, signal, costs, *args, **limits)
    cheap = run_rules(stocks, dates, signal, low_costs, *args, **limits)
    index = hold(base, dates, costs, capital, slippage)
    by_date = {b["date"]: b for b in base}
    same_days = sum(t["entry"] * t["qty"] * (by_date[t["exit_date"]]["close"] / by_date[t["entry_date"]]["open"] - 1) for t in rules["trades"])
    pct = lambda v: round((v / capital - 1) * 100, 1)
    step = max(1, len(dates) // 150)
    keep = sorted({*range(0, len(dates), step), len(dates) - 1})
    by_rule = {}
    for t in rules["trades"]:
        r = by_rule.setdefault(t["finger"], {"won": 0, "total": 0, "gross": 0, "charges": 0, "net": 0})
        r["total"] += 1
        r["won"] += t["net"] > 0
        for k in ("gross", "charges", "net"):
            r[k] = round(r[k] + t[k], 2)
    total = lambda k: round(sum(t[k] for t in rules["trades"]), 2)
    return {"ready": True, "start": dates[0], "end": dates[-1], "sessions": len(dates), "stocks": len(stocks), "dropped": dropped, "capital": capital,
            "rules": {"final": round(rules["final"], 2), "pct": pct(rules["final"]), "drawdown": _drawdown([capital] + rules["curve"]), "trades": len(rules["trades"]),
                      "won": sum(t["net"] > 0 for t in rules["trades"]), "gross": total("gross"), "charges": total("charges"), "invested": round(rules["invested"])},
            "cheap": {"final": round(cheap["final"], 2), "pct": pct(cheap["final"])},
            "hold": {"final": round(index["final"], 2), "pct": pct(index["final"]), "drawdown": _drawdown([capital] + index["curve"])},
            "same_days": round(same_days, 2), "by_rule": dict(sorted(by_rule.items())),
            "curve": [[dates[i], round(rules["curve"][i]), round(index["curve"][i])] for i in keep]}


class LongHistory:
    """Older daily bars, kept on disk because Kotak gives only 180 days per request."""

    def __init__(self, base: Path, blocks=3, max_age_days=30):
        self.path = Path(base) / "data" / "daily_history.json"
        self.blocks, self.max_age = blocks, max_age_days
        self.bars, self.fetched = {}, {}
        try:
            saved = json.loads(self.path.read_text())
            self.bars, self.fetched = saved["bars"], saved["fetched"]
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def due(self, symbol):
        from datetime import date
        stamp = self.fetched.get(symbol)
        return not stamp or (clock.now().date() - date.fromisoformat(stamp)).days >= self.max_age

    def put(self, symbol, bars):
        self.bars[symbol], self.fetched[symbol] = merge_bars(bars), clock.now().date().isoformat()

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"fetched": self.fetched, "bars": self.bars}, separators=(",", ":")))
        os.replace(tmp, self.path)
