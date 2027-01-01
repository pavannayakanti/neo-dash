"""The long-term plan: one first amount, then a monthly one, split between NIFTYBEES and safe savings.

It only keeps a record. Nothing here can place an order or move money.

The yearly growth and money-needed figures come from tests on NIFTYBEES's official daily values, June 2007 to
December 2026: rebalanced once a year, savings assumed to earn 5%, before tax and charges. "Money needed" is the
smallest pot that could have paid the income for that whole period without running out.
"""
import json
import os
import tempfile
from datetime import date
from functools import lru_cache
from pathlib import Path

SAVINGS_RATE = 5.0          # % a year, assumed
PRICE_RISE = 5.0            # % a year, for "income that keeps up with prices"
MIXES = {                   # NIFTYBEES share -> yearly growth, worst fall, pot for 25,000 a month rising 5% a year
    30: {"growth": 7.3, "fall": 15.7, "need": 62e5},
    50: {"growth": 8.5, "fall": 29.1, "need": 53.3e5},
}
STEPS = (0, 5, 10)
DEFAULTS = {"mix": 30, "first": 100000, "monthly": 15000, "step": 0}
YEARS = 40


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.stem}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def months_between(a, b):
    return (b.year - a.year) * 12 + b.month - a.month


@lru_cache(maxsize=256)
def forecast(growth, value, paid, monthly, step, done):
    """Month by month from today. done: months since the plan began, so yearly raises land on time."""
    rate = (1 + growth / 100) ** (1 / 12) - 1
    values, put = [value], [paid]
    for k in range(1, YEARS * 12 + 1):
        add = monthly * (1 + step / 100) ** ((done + k - 1) // 12)
        value, paid = value * (1 + rate) + add, paid + add
        values.append(value)
        put.append(paid)
    return tuple(values), tuple(put)


def first_month(values, need, rising=False):
    for k, v in enumerate(values):
        if v >= need * ((1 + PRICE_RISE / 100) ** (k / 12) if rising else 1):
            return k
    return None


class Plan:
    def __init__(self, base: Path, name="plan.json"):
        self.path = Path(base) / "data" / name
        self.settings, self.entries = dict(DEFAULTS), []
        if self.path.exists():
            try:
                saved = json.loads(self.path.read_text())
                self.settings.update({k: saved["settings"][k] for k in DEFAULTS if k in saved["settings"]})
                self.entries = list(saved["entries"])
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise RuntimeError(f"Unable to read your plan from {self.path}") from exc

    def _save(self):
        save_json(self.path, {"settings": self.settings, "entries": self.entries})

    def configure(self, values):
        new = dict(self.settings)
        for key in DEFAULTS:
            if key in values:
                try:
                    number = float(values[key])
                    new[key] = int(number)
                    if number != new[key]:
                        raise ValueError
                except (TypeError, ValueError, OverflowError):
                    raise ValueError("Use whole numbers.") from None
        if new["mix"] not in MIXES:
            raise ValueError("Choose the 30% or the 50% mix.")
        if new["step"] not in STEPS:
            raise ValueError("Choose a yearly raise of 0%, 5% or 10%.")
        if not 1000 <= new["first"] <= 1e8 or not 500 <= new["monthly"] <= 1e7:
            raise ValueError("The first amount must be at least ₹1,000 and the monthly amount at least ₹500.")
        self.settings = new
        self._save()

    def holdings(self, today):
        units = sum(e["units"] for e in self.entries)
        savings = sum(e["savings"] * (1 + SAVINGS_RATE / 100) ** (max(0, (today - date.fromisoformat(e["date"])).days) / 365)
                      for e in self.entries)
        return units, savings

    def due(self, today, price):
        """What the plan asks for this month, or None if it's already recorded."""
        added = [e for e in self.entries if e["kind"] == "add"]
        if any(e["date"][:7] == today.isoformat()[:7] for e in added):
            return None
        amount = self.settings["first"] if not added else self._monthly(added, today)
        return {"amount": amount, "first": not added, **self._split(amount, price)}

    def _monthly(self, added, day):
        years = months_between(date.fromisoformat(added[0]["date"]), day) // 12
        return round(self.settings["monthly"] * (1 + self.settings["step"] / 100) ** years)

    def _split(self, amount, price):
        want = amount * self.settings["mix"] / 100
        if not price:
            return {"units": None, "nifty": round(want), "savings": round(amount - want)}
        units = min(round(want / price), int(amount // price))
        return {"units": units, "nifty": round(units * price, 2), "savings": round(amount - units * price, 2)}

    def add(self, amount, today, price):
        try:
            amount = round(float(amount), 2)
        except (TypeError, ValueError):
            raise ValueError("Enter an amount.") from None
        if not 500 <= amount <= 1e8:
            raise ValueError("Enter at least ₹500.")
        if not price:
            raise ValueError("There's no NIFTYBEES price yet, so the units can't be worked out. Try again once prices load.")
        if self.due(today, price) is None:
            raise ValueError("This month is already recorded.")
        part = self._split(amount, price)
        self.entries.append({"kind": "add", "date": today.isoformat(), "amount": amount, "price": price,
                             "units": part["units"], "savings": part["savings"], "mix": self.settings["mix"]})
        self._save()

    def rebalance(self, today, price):
        """The yearly move back to the mix. Positive units: buy NIFTYBEES from savings."""
        if not self.entries or not price:
            return None
        last = [e for e in self.entries if e["kind"] == "move"] or self.entries
        before = date.fromisoformat((last[-1] if last is not self.entries else last[0])["date"])
        changed = self.entries[-1]["mix"] != self.settings["mix"]
        if months_between(before, today) < 12 and not changed:
            return None
        units, savings = self.holdings(today)
        move = round((units * price + savings) * self.settings["mix"] / 100 / price) - units
        return {"units": move, "amount": round(abs(move) * price, 2)}

    def move(self, today, price):
        todo = self.rebalance(today, price)
        if not todo:
            raise ValueError("There's nothing to move now.")
        self.entries.append({"kind": "move", "date": today.isoformat(), "amount": 0, "price": price, "units": todo["units"],
                             "savings": round(-todo["units"] * price, 2), "mix": self.settings["mix"]})
        self._save()

    def undo(self):
        if not self.entries:
            raise ValueError("Nothing is recorded yet.")
        self.entries.pop()
        self._save()

    def summary(self, today, price, price_day=None):
        s, mix = self.settings, MIXES[self.settings["mix"]]
        added = [e for e in self.entries if e["kind"] == "add"]
        units, savings = self.holdings(today)
        paid = sum(e["amount"] for e in added)
        value = units * price + savings if price else None
        if added:
            start = value if price else paid
            months = months_between(date.fromisoformat(added[0]["date"]), today)
            base = (round(start, -2), round(paid, -2), months)
        else:
            base = (s["first"], s["first"], 0)
        values, put = forecast(mix["growth"], base[0], base[1], s["monthly"], s["step"], base[2])

        def when(k):
            return None if k is None else {"months": k, "year": today.year + (today.month - 1 + k) // 12}
        goals = [{"income": income, "need": mix["need"] * income / 25000,
                  "when": when(first_month(values, mix["need"] * income / 25000)),
                  "today": when(first_month(values, mix["need"] * income / 25000, True))} for income in (25000, 50000)]
        upcoming = date(today.year + today.month // 12, today.month % 12 + 1, 1)
        return {"settings": s, "growth": mix["growth"], "fall": mix["fall"], "savings_rate": SAVINGS_RATE,
                "price": price, "price_day": price_day, "started": bool(added), "units": units,
                "nifty": round(units * price, 2) if price else None, "savings": round(savings, 2),
                "paid": round(paid, 2), "value": None if value is None else round(value, 2),
                "due": self.due(today, price), "rebalance": self.rebalance(today, price),
                "next": {"date": upcoming.isoformat(), "amount": self._monthly(added, upcoming)} if added else None,
                "goals": goals, "entries": self.entries[-24:],
                "curve": [[y, round(values[y * 12]), round(put[y * 12])] for y in range(26)]}
