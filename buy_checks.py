"""Checks a stock must pass before the Paper Desk buys it.

1. Results: no intraday buy on a results day, and no swing buy with results due within a few trading days.
2. Surveillance: not on NSE's GSM, ASM or ESM lists, in insolvency or default, suspended, or outside series EQ.
3. Turnover: average daily trading value over 20 days is above a minimum.

Sources are NSE's event calendar and its daily surveillance file (REG1_IND). Both are public pages that NSE can
change, so a failed download never passes silently: the page shows that check as off. Set
PAPER_CHECKS_STRICT=1 to stop all new paper buys while a check is off. No broker code here.
"""
import csv
import html
import io
import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import clock

CALENDAR_URL = "https://www.nseindia.com/api/event-calendar"
CALENDAR_PAGE = "https://www.nseindia.com/companies-listing/corporate-filings-event-calendar"
SURVEILLANCE_URL = "https://nsearchives.nseindia.com/content/cm/REG1_IND{d}.csv"
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36",
           "Accept": "application/json, text/plain, */*", "Accept-Language": "en-IN,en;q=0.9"}
# Column name starts with -> plain name. 100 (or blank) means "not on this list".
LISTS = {"gsm": "GSM", "longtermadditional": "long-term ASM", "shorttermadditional": "short-term ASM", "esm": "ESM",
         "insolvency": "insolvency process", "default": "debt default"}
CRORE = 1e7


class SourceError(Exception):
    """The source answered with something we can't use. The message is safe to show."""


def parse_calendar(rows, symbols):
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
        raise SourceError("NSE sent no calendar")
    out, dated = {}, 0
    for r in rows:
        try:
            day = datetime.strptime(str(r.get("date", "")).strip(), "%d-%b-%Y").date()
        except ValueError:
            continue
        dated += 1
        symbol = html.unescape(str(r.get("symbol", ""))).strip().upper()
        text = f'{r.get("purpose", "")} {r.get("bm_desc", "")}'.lower()
        if symbol in symbols and re.search(r"financial result|audited", text):
            out.setdefault(symbol, set()).add(day.isoformat())
    if not dated:
        raise SourceError("NSE's calendar format changed")
    return {s: sorted(d) for s, d in out.items()}


def parse_surveillance(text, symbols):
    rd = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    header = [re.sub(r"[^a-z]", "", h.lower()) for h in next(rd, [])]
    try:
        sym, status, series = (header.index(k) for k in ("symbol", "status", "series"))
        cols = {name: next(i for i, h in enumerate(header) if h.startswith(key)) for key, name in LISTS.items()}
    except (ValueError, StopIteration):
        raise SourceError("NSE's surveillance file format changed") from None
    rows = {}
    for r in rd:
        if len(r) >= len(header) - 1 and r[sym].strip().upper() in symbols:
            s = r[sym].strip().upper()
            if s not in rows or r[series].strip() == "EQ":
                rows[s] = r
    if len(rows) < len(symbols) * .5:
        raise SourceError("NSE's surveillance file is incomplete")
    out = {}
    for s, r in rows.items():
        flags = [name for name, i in cols.items() if r[i].strip() not in ("", "100")]
        if r[status].strip().upper() != "A":
            flags.append("suspended or inactive")
        if r[series].strip() != "EQ":
            flags.append(f"series {r[series].strip()}")
        if flags:
            out[s] = flags
    return out


def download_calendar(client):
    # NSE sends us on to nseindia.in at the moment; redirects are followed.
    r = client.get(CALENDAR_URL, params={"index": "equities"})
    if r.status_code in (401, 403):
        client.get(CALENDAR_PAGE)              # sets the cookies NSE sometimes asks for
        r = client.get(CALENDAR_URL, params={"index": "equities"}, headers={"Referer": CALENDAR_PAGE})
    if r.status_code != 200:
        raise SourceError(f"NSE answered {r.status_code}")
    try:
        return r.json()
    except ValueError:
        raise SourceError("NSE sent a web page instead of the calendar") from None


def download_surveillance(client, today):
    """The newest daily file from the last week, and its date."""
    code = 404
    for back in range(8):
        d = today - timedelta(days=back)
        if d.weekday() > 4:
            continue
        r = client.get(SURVEILLANCE_URL.format(d=d.strftime("%d%m%y")))
        code = r.status_code
        if code == 200 and "symbol" in r.text[:300].lower():
            return r.text, d
        if code in (401, 403, 429):
            break
    raise SourceError(f"NSE answered {code}")


def trading_days_until(start, end):
    """Weekdays from start to end; 0 when they are the same day. Exchange holidays aren't removed."""
    return sum((start + timedelta(days=i)).weekday() < 5 for i in range(1, (end - start).days + 1))


class BuyChecks:
    def __init__(self, symbols, base: Path, live=True):
        self.symbols, self.live = set(symbols), live
        self.path = Path(base) / "data" / "buy_checks.json"
        self.swing_days = int(os.getenv("PAPER_RESULTS_DAYS", "3"))
        self.min_turnover = float(os.getenv("PAPER_MIN_TURNOVER_CRORE", "5")) * CRORE
        self.strict = os.getenv("PAPER_CHECKS_STRICT", "0") == "1"
        self.data = {"results": {}, "results_at": None, "flags": {}, "flags_at": None, "flags_file": None}
        self.errors = {}
        if live and self.path.exists():
            try:
                saved = json.loads(self.path.read_text())
                self.data.update({k: saved[k] for k in self.data if k in saved})
            except (OSError, ValueError):
                pass                            # it's only a cache; the next download replaces it

    def refresh(self):
        """Download both sources. Returns True if both worked. Keeps the last good copy of one that fails."""
        if not self.live:
            return True
        import httpx
        now = clock.now()
        with httpx.Client(headers=HEADERS, timeout=25, follow_redirects=True) as client:
            def results():
                self.data["results"] = parse_calendar(download_calendar(client), self.symbols)
                self.data["results_at"] = now.isoformat()

            def flags():
                text, day = download_surveillance(client, now.date())
                self.data["flags"] = parse_surveillance(text, self.symbols)
                self.data["flags_at"], self.data["flags_file"] = now.isoformat(), day.isoformat()

            for name, job in (("results", results), ("flags", flags)):
                try:
                    job()
                    self.errors.pop(name, None)
                except SourceError as exc:
                    self.errors[name] = str(exc)
                except httpx.HTTPError as exc:
                    self.errors[name] = f"NSE couldn't be reached ({type(exc).__name__})"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data))
        os.replace(tmp, self.path)
        return not self.errors

    def _current(self, name):
        """Results dates are good for 2 days and the surveillance file for 6, which covers long weekends."""
        stamp = self.data["results_at"] if name == "results" else self.data["flags_file"]
        if not stamp:
            return False
        return (clock.now().date() - date.fromisoformat(stamp[:10])).days <= (2 if name == "results" else 6)

    def next_results(self, symbol, day):
        return next((date.fromisoformat(d) for d in self.data["results"].get(symbol, []) if d >= day.isoformat()), None)

    def reasons(self, symbol, product, day, daily_bars):
        """Why this stock must not be bought now. An empty list means it passed every check that is on."""
        out = []
        if self.live:
            due = self.next_results(symbol, day)
            if due and trading_days_until(day, due) <= (0 if product == "MIS" else self.swing_days):
                out.append("results today" if due == day else f"results due {due.day} {due:%b}")
            if self.data["flags"].get(symbol):
                out.append("on NSE watch: " + ", ".join(self.data["flags"][symbol]))
            if self.strict:
                out += [f"{label} unavailable" for name, label in (("results", "results dates"), ("flags", "surveillance list"))
                        if not self._current(name)]
        turnover = self.turnover(daily_bars, day)
        if turnover is not None and turnover < self.min_turnover:
            out.append(f"thinly traded, ₹{turnover / CRORE:.1f} crore a day")
        return out

    @staticmethod
    def turnover(daily_bars, day):
        bars = [b for b in daily_bars if b["date"] < day.isoformat()][-20:]
        return sum(b["close"] * b["volume"] for b in bars) / len(bars) if len(bars) >= 10 else None

    def summary(self, daily_bars):
        day = clock.now().date()
        upcoming = sorted((d.isoformat(), s) for s in self.symbols if (d := self.next_results(s, day)) and (d - day).days <= 30)
        measured = sum(self.turnover(b, day) is not None for b in daily_bars.values())
        return {"live": self.live, "strict": self.strict, "swing_days": self.swing_days,
                "min_turnover_crore": self.min_turnover / CRORE,
                "results": {"on": self.live and self._current("results"), "at": self.data["results_at"], "error": self.errors.get("results")},
                "flags": {"on": self.live and self._current("flags"), "file": self.data["flags_file"], "error": self.errors.get("flags")},
                "turnover": {"on": measured > 0, "measured": measured, "total": len(daily_bars)},
                "upcoming": upcoming, "flagged": dict(sorted(self.data["flags"].items()))}
