"""Could the intraday rules earn 1,000 rupees a day on 1 lakh? A test with pretend money and a pass mark fixed first.

It follows the paper desk's own intraday trades at twice their size: the desk uses 50,000 rupees and 5,000 a trade, so
this is 1 lakh and 10,000. Charges are worked out again at the bigger size. Each trade counts on the day it was bought.

Pass mark, set before the first day and not changeable on the page. After 60 full market days:
  1. a profit after charges,
  2. more than holding NIFTYBEES over the same days, and
  3. never more than 5% below its own highest point at a day's end. Going past that ends the test at once.
A day counts towards the 60 only if the app had live prices for 90% of it. Money made or lost counts on every day.
"""
import json
from datetime import timedelta
from pathlib import Path

from plan import save_json

CAPITAL, TARGET, DAYS, MAX_FALL = 100000, 1000, 60, 5.0
OPEN, CLOSE = 9 * 60 + 15, 15 * 60 + 30
FULL_DAY = round((CLOSE - OPEN) * .9)
HOLD = "NIFTYBEES"


def next_weekday(day):
    day += timedelta(days=1)
    while day.weekday() > 4:
        day += timedelta(days=1)
    return day


class DailyGoal:
    def __init__(self, base: Path, today, name="daily_goal.json", start_now=False):
        self.path = Path(base) / "data" / name
        self._nets = {}
        try:
            saved = json.loads(self.path.read_text())
            self.start, self.base, self.days = saved["start"], saved["base"], saved["days"]
        except FileNotFoundError:
            self.start = (today if start_now else next_weekday(today)).isoformat()
            self.base, self.days = None, {}
            self._save()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"Unable to read the daily test from {self.path}") from exc

    def _save(self):
        save_json(self.path, {"start": self.start, "base": self.base, "days": self.days})

    def watch(self, desk, now):
        """Called every second. Notes each minute that had live prices, and NIFTYBEES's price."""
        day, minute = now.date().isoformat(), now.hour * 60 + now.minute
        if day < self.start or now.weekday() > 4 or not OPEN <= minute < CLOSE:
            return
        fresh = sum(bool(q.get("fresh")) for q in desk.prices.values())
        if fresh * 2 < len(desk.universe):
            return
        row = self.days.setdefault(day, {"minutes": 0, "last": None, "hold": None, "rules": None})
        if row["last"] == minute:
            return
        row["minutes"], row["last"] = row["minutes"] + 1, minute
        hold = desk.prices.get(HOLD)
        if hold and hold.get("fresh"):
            row["hold"] = hold["price"]
            self.base = self.base or hold["price"]
        rules = ["intraday " + ("on" if desk.intraday_enabled else "off"), "filter " + ("on" if desk.filter_enabled else "off"),
                 "buys " + ("paused" if desk.paused else "on"), *(f"{k} {'on' if v else 'off'}" for k, v in sorted(desk.algos.items()))]
        row["rules"] = ", ".join(rules)
        self._save()

    def _net(self, desk, trade):
        """The trade at this test's size, after charges. None if an open trade has no price at all."""
        done = trade["status"] == "CLOSED"
        if done and trade["id"] in self._nets:
            return self._nets[trade["id"]]
        quote = desk.prices.get(trade["symbol"])
        if done:
            out = trade["exit_price"]
        elif quote:
            out = quote["bid"] * (1 - desk.slippage)
        else:
            return None
        qty = trade["qty"] * CAPITAL / desk.initial_capital
        fee = lambda side, price: desk.costs.leg("cash", "MIS", side, price * qty, "intraday")["total"]
        net = (out - trade["entry_price"]) * qty - fee("B", trade["entry_price"]) - fee("S", out)
        if done:
            self._nets[trade["id"]] = net
        return net

    def _holding(self, desk, price):
        """1 lakh in NIFTYBEES from the first day, sold at `price`, charges taken off."""
        if not self.base or not price:
            return None
        fee = lambda side, value: desk.costs.leg("cash", "CNC", side, value, "delivery")["total"]
        qty = int(CAPITAL / (self.base * (1 + desk.slippage)))
        cost, back = qty * self.base * (1 + desk.slippage), qty * price * (1 - desk.slippage)
        return back - cost - fee("B", cost) - fee("S", back)

    def summary(self, desk, now):
        today, over = now.date().isoformat(), now.hour * 60 + now.minute >= CLOSE
        by_day = {d: [] for d in self.days}
        for t in desk.trades:
            if t["product"] == "MIS" and t["opened"][:10] >= self.start:
                by_day.setdefault(t["opened"][:10], []).append(t)
        rows, total, top, worst, full, hold, result = [], 0.0, 0.0, 0.0, 0, None, None
        for day in sorted(by_day):
            nets = [n for n in (self._net(desk, t) for t in by_day[day]) if n is not None]
            seen = self.days.get(day, {})
            finished = day < today or over
            complete = finished and seen.get("minutes", 0) >= FULL_DAY
            total, full, hold = total + sum(nets), full + complete, seen.get("hold") or hold
            rows.append({"date": day, "net": round(sum(nets), 2), "trades": len(by_day[day]), "won": sum(n > 0 for n in nets),
                         "total": round(total, 2), "full": complete, "live": not finished, "rules": seen.get("rules")})
            if finished:
                top = max(top, total)
                worst = max(worst, (top - total) / (CAPITAL + top) * 100)
                if worst > MAX_FALL:
                    result = "failed"
                elif full >= DAYS:
                    kept = self._holding(desk, hold)
                    result = "passed" if total > 0 and kept is not None and total > kept else "failed"
                if result:
                    break                       # the result stands; later days can't change it
        kept = self._holding(desk, hold)
        ended = [r for r in rows if not r["live"]]
        average = sum(r["net"] for r in ended) / len(ended) if ended else None
        used = {r["rules"] for r in rows if r["rules"]}
        return {"start": self.start, "capital": CAPITAL, "target": TARGET, "need_days": DAYS, "max_fall": MAX_FALL,
                "trade_value": desk.trade_value * CAPITAL / desk.initial_capital,
                "best_day": round(5 * desk.max_trades_per_rule * desk.trade_value * CAPITAL / desk.initial_capital * desk.intraday_target_pct / 100),
                "status": result or ("running" if rows else "waiting"), "full_days": full, "days": rows, "total": round(total, 2),
                "average": None if average is None else round(average, 2), "hit": sum(r["net"] >= TARGET for r in ended),
                "lost": sum(r["net"] < 0 for r in ended), "ended": len(ended), "worst": round(worst, 2),
                "hold": None if kept is None else round(kept, 2), "changed": len(used) > 1}
