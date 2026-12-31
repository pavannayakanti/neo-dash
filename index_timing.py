"""Once a month: hold NIFTYBEES or sit in cash?

The rule was fixed before looking at any result: on the last trading day of a month, compare the close with the
average of the last 10 month-end closes. Above it, hold for the next month; otherwise stay in cash. Orders happen at
the next day's fund value. Other averages are shown only to check the result doesn't hang on the number 10.
Income tax isn't included.

Prices are the fund's official daily value (NAV) from AMFI, by way of the free mirror mfapi.in, because Kotak only
gives five years. Real trades happen at the market price, which is normally very close to it.
"""
import json
import math
import os
from datetime import date, datetime
from pathlib import Path

import clock
from swing_compare import _drawdown, has_jump, hold

MONTHS = 10
CHECKS = (6, 8, 12)
WARMUP_MONTHS = 12          # the same start date for every version
MIN_MONTHS = 24
CASH_RATE = 5.0             # % a year, for the "idle cash earns interest" line only


def adjust_splits(bars):
    """Rescale prices before a split so the series is continuous. Returns (bars, [split dates])."""
    out, factor, found = [dict(b) for b in bars], 1.0, []
    for i in range(len(out) - 1, 0, -1):
        ratio = bars[i - 1]["close"] / bars[i]["open"] if bars[i]["open"] else 1
        whole = round(ratio)
        if whole >= 2 and abs(ratio / whole - 1) < .12:
            factor /= whole
            found.append(bars[i]["date"])
        for k in ("open", "high", "low", "close"):
            out[i - 1][k] = bars[i - 1][k] * factor
    return out, found[::-1]


def month_ends(bars):
    """Positions of each finished month's last bar. The newest month counts only once the next one has begun."""
    return [i for i in range(len(bars) - 1) if bars[i]["date"][:7] != bars[i + 1]["date"][:7]]


def wants_index(closes, months):
    return closes[-1] > sum(closes[-months:]) / months


def run(bars, start, months, costs, capital, slippage, cash_rate=0.0):
    """start: position of the first bar traded, the day after a month end."""
    ends = month_ends(bars)
    decide = {e + 1: [bars[x]["close"] for x in ends[:n + 1]] for n, e in enumerate(ends)}
    fee = lambda side, value: costs.leg("cash", "CNC", side, value, "delivery")["total"]
    cash, qty, switches, days_in, curve, paid = capital, 0, 0, 0, [], 0.0

    def sell(price):
        nonlocal cash, qty, paid
        value = price * (1 - slippage) * qty
        cost = fee("S", value)
        cash, qty, paid = cash + value - cost, 0, paid + cost

    for i in range(start, len(bars)):
        b = bars[i]
        if i > start and cash_rate:
            gap = (date.fromisoformat(b["date"]) - date.fromisoformat(bars[i - 1]["date"])).days
            cash *= 1 + cash_rate / 100 * gap / 365
        if i in decide:
            want = wants_index(decide[i], months)
            if want and not qty:
                price = b["open"] * (1 + slippage)
                n = math.floor(cash / price)
                while n and price * n + fee("B", price * n) > cash:
                    n -= 1
                cost = fee("B", price * n)
                cash, qty, paid, switches = cash - price * n - cost, n, paid + cost, switches + 1
            elif not want and qty:
                sell(b["open"])
                switches += 1
        days_in += qty > 0
        curve.append(cash + qty * b["close"])
    if qty:
        sell(bars[-1]["close"])
        curve[-1] = cash
    return {"final": curve[-1], "curve": curve, "switches": switches, "invested": days_in / len(curve) * 100, "charges": paid}


def study(bars, costs, capital=50000, slippage=.0003):
    bars, splits = adjust_splits(bars)
    if has_jump(bars):
        return {"ready": False, "why": "NIFTYBEES prices have an overnight jump of more than 25% that isn't a split, so the test would be wrong."}
    ends = month_ends(bars)
    if len(ends) < WARMUP_MONTHS + MIN_MONTHS:
        return {"ready": False, "why": f"This needs at least {WARMUP_MONTHS + MIN_MONTHS} finished months of NIFTYBEES prices; {len(ends)} loaded."}
    start = ends[WARMUP_MONTHS - 1] + 1
    dates = [b["date"] for b in bars[start:]]
    years = (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days / 365.25
    half = len(dates) // 2

    def row(name, r):
        c = [capital] + r["curve"]
        return {"name": name, "final": round(r["final"], 2), "yearly": round(((r["final"] / capital) ** (1 / years) - 1) * 100, 1), "drawdown": _drawdown(c),
                "first": round((c[half] / capital - 1) * 100, 1), "second": round((c[-1] / c[half] - 1) * 100, 1),
                "switches": r.get("switches"), "invested": None if "invested" not in r else round(r["invested"])}

    kept = hold(bars, dates, costs, capital, slippage)
    main = run(bars, start, MONTHS, costs, capital, slippage)
    closes = [bars[i]["close"] for i in ends]
    step = max(1, len(dates) // 200)
    keep = sorted({*range(0, len(dates), step), len(dates) - 1})
    return {"ready": True, "start": dates[0], "end": dates[-1], "half": dates[half], "years": round(years, 1), "capital": capital, "splits": splits, "charges": round(main["charges"]),
            "hold": row("Hold NIFTYBEES throughout", kept), "rule": row(f"{MONTHS}-month rule", main),
            "interest": row(f"{MONTHS}-month rule, idle cash earning {CASH_RATE:g}% a year", run(bars, start, MONTHS, costs, capital, slippage, CASH_RATE)),
            "checks": [row(f"{m}-month rule", run(bars, start, m, costs, capital, slippage)) for m in CHECKS],
            "now": {"month": bars[ends[-1]]["date"], "holding": wants_index(closes, MONTHS)},
            "curve": [[dates[i], round(main["curve"][i]), round(kept["curve"][i])] for i in keep]}


NAV_URL = "https://api.mfapi.in/mf/{code}"
# The same fund under its three owners, oldest first: Benchmark, Goldman Sachs, Reliance/Nippon.
NAV_CODES = (101325, 115728, 140084)


class SourceError(Exception):
    """The message is safe to show."""


def parse_nav(reply):
    """Daily bars from one fund's NAV list. A fund has one value a day, so open, high, low and close are equal."""
    out = {}
    for row in reply.get("data", []) if isinstance(reply, dict) else []:
        try:
            day, nav = datetime.strptime(row["date"], "%d-%m-%Y").date().isoformat(), float(row["nav"])
        except (KeyError, TypeError, ValueError):
            continue
        if nav > 0:
            out[day] = {"date": day, "open": nav, "high": nav, "low": nav, "close": nav, "volume": 0}
    return [out[d] for d in sorted(out)]


def join_navs(parts):
    """One series from the fund's successive codes. Refuses gaps and empty parts instead of hiding them."""
    if not all(parts):
        raise SourceError("The fund-value source left out part of NIFTYBEES's history.")
    joined = parts[-1]
    for older in reversed(parts[:-1]):
        joined = [b for b in older if b["date"] < joined[0]["date"]] + joined
    gap = max((date.fromisoformat(b["date"]) - date.fromisoformat(a["date"])).days for a, b in zip(joined, joined[1:]))
    if gap > 20:
        raise SourceError(f"NIFTYBEES's history has a gap of {gap} days.")
    return joined


def agrees(navs, prices):
    """True if fund values match real market prices where both exist (typical difference under 1%)."""
    by_date = {b["date"]: b["close"] for b in navs}
    diffs = sorted(abs(b["close"] / by_date[b["date"]] - 1) for b in prices if b["date"] in by_date)
    return len(diffs) >= 20 and diffs[len(diffs) // 2] < .01


class IndexHistory:
    """NIFTYBEES's official daily fund value (NAV) as far back as it is published, kept on disk."""

    def __init__(self, base: Path):
        self.path = Path(base) / "data" / "index_history.json"
        self.bars, self.fetched, self.error = [], None, None
        try:
            saved = json.loads(self.path.read_text())
            self.bars, self.fetched = saved["bars"], saved["fetched"]
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def due(self):
        return not self.bars or not self.fetched or (clock.now().date() - date.fromisoformat(self.fetched)).days >= 7

    def refresh(self):
        """Download and save. Keeps the last good copy if anything is wrong."""
        import httpx
        try:
            with httpx.Client(timeout=60, follow_redirects=True) as client:
                parts = []
                for code in NAV_CODES:
                    r = client.get(NAV_URL.format(code=code))
                    if r.status_code != 200:
                        raise SourceError(f"The fund-value source answered {r.status_code}.")
                    parts.append(parse_nav(r.json()))
            bars = join_navs(parts)
        except SourceError as exc:
            self.error = str(exc)
        except (httpx.HTTPError, ValueError) as exc:
            self.error = f"The fund-value source couldn't be read ({type(exc).__name__})."
        else:
            self.bars, self.fetched, self.error = bars, clock.now().date().isoformat(), None
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"fetched": self.fetched, "bars": self.bars}, separators=(",", ":")))
            os.replace(tmp, self.path)
        return not self.error


def main():
    """python index_timing.py  -- download if needed, check, and print the result. Saves for the app too."""
    from charges import ChargeModel
    from swing_compare import HOLD, LongHistory
    base = Path(__file__).parent
    history = IndexHistory(base)
    if history.due():
        print("Downloading NIFTYBEES's official daily values since 2006...")
        if not history.refresh():
            raise SystemExit(history.error)
    if not agrees(history.bars, LongHistory(base).bars.get(HOLD, [])):
        raise SystemExit("The fund values couldn't be checked against Kotak's prices. Start the app once so those load, then try again.")
    r = study(history.bars, ChargeModel({"brk_delivery_pct": .20, "dp_charge": 30}))
    if not r["ready"]:
        raise SystemExit(r["why"])
    print(f"\nRs 50,000 in each, {r['start']} to {r['end']} ({r['years']} years), charges off, income tax not included.\n")
    print(f"{'':<46}{'End value':>12}{'A year':>9}{'Worst fall':>12}{'1st half':>10}{'2nd half':>10}{'Switches':>10}")
    for x in (r["hold"], r["rule"], r["interest"], *r["checks"]):
        print(f"{x['name']:<46}{x['final']:>12,.0f}{x['yearly']:>8}%{x['drawdown']:>11}%{x['first']:>9}%{x['second']:>9}%{x['switches'] if x['switches'] is not None else '-':>10}")
    print(f"\nHalves split at {r['half']}. The 10-month rule was in the index {r['rule']['invested']}% of the time.")


if __name__ == "__main__":
    main()
