"""Update instrument codes in data/universe.csv: cash_token, fut_token, fut_symbol and lot_size.

  python tools/fill_tokens.py                                       downloads Kotak's lists itself
  python tools/fill_tokens.py --cm nse_cm.csv --fo nse_fo.csv       uses files you already have

Downloading needs only NEO_CONSUMER_KEY from .env, not a login. Run it on or after each monthly
expiry, then restart the app. It picks the <SYMBOL>-EQ share and the nearest stock future that
expires AFTER today, so on expiry day it moves to the next month. The previous universe.csv is
kept as universe.csv.bak.

If Kotak renames a column, edit COLS.
"""
import argparse
import csv
import io
import os
import re
import shutil
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
IST = timezone(timedelta(hours=5, minutes=30))
FIELDS = ["symbol", "sector", "cash_token", "fut_token", "fut_symbol", "lot_size"]
MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
COLS = {
    "token": ["pSymbol", "pToken", "token"],
    "trd": ["pTrdSymbol", "tradingSymbol"],
    "name": ["pSymbolName", "symbolName", "name"],
    "inst": ["pInstType", "instrumentType"],
    "expiry": ["pExpiryDate", "lExpiryDate", "expiry"],
    "lot": ["lLotSize", "iLotSize", "pLotSize", "lotSize"],
}


def col(header, key):
    hs = {h.strip(): h for h in header}
    for c in COLS[key]:
        if c in hs:
            return hs[c]
    raise SystemExit(f"Could not find a {key} column in {header[:12]}... -- edit COLS")


def expiry_date(symbol, raw):
    """Expiry of e.g. RELIANCE27JANFUT. The month comes from the name, the day from the file if it agrees."""
    m = re.search(r"(\d\d)([A-Z]{3})FUT$", symbol)
    if not m or m[2] not in MONTHS:
        return None
    year, month = 2000 + int(m[1]), MONTHS.index(m[2]) + 1
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        seconds = 0
    for base in (0, 315532800):          # Kotak has counted from both 1970 and 1980
        d = datetime.fromtimestamp(seconds + base, IST).date() if seconds > 0 else None
        if d and (d.year, d.month) == (year, month):
            return d
    d = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
    while d.weekday() != 1:              # NSE monthly contracts expire on the last Tuesday
        d -= timedelta(days=1)
    return d


def read_cash(stream, want):
    rd = csv.DictReader(stream)
    tk, trd = col(rd.fieldnames, "token"), col(rd.fieldnames, "trd")
    return {r[trd].strip()[:-3]: r[tk].strip() for r in rd
            if (r[trd] or "").strip().endswith("-EQ") and r[trd].strip()[:-3] in want}


def read_futures(stream, want, today):
    rd = csv.DictReader(stream)
    tk, nm, inst, exp, trd, lot = (col(rd.fieldnames, k) for k in ("token", "name", "inst", "expiry", "trd", "lot"))
    best = {}
    for r in rd:
        s = (r[nm] or "").strip()
        if s not in want or (r[inst] or "").strip() != "FUTSTK":
            continue
        e = expiry_date(r[trd].strip(), r[exp])
        if e and e > today and (s not in best or e < best[s][0]):
            best[s] = (e, r[tk].strip(), r[trd].strip(), r[lot].strip())
    return best


def download():
    """Fetch both lists with Kotak's own package. Never prints the key or Kotak's reply."""
    from dotenv import dotenv_values
    key = os.getenv("NEO_CONSUMER_KEY") or dotenv_values(BASE / ".env").get("NEO_CONSUMER_KEY")
    if not key:
        raise SystemExit("NEO_CONSUMER_KEY is missing from .env")
    import httpx
    from neo_api_client import NeoAPI
    client, out = NeoAPI(consumer_key=key.strip(), environment="prod"), []
    for segment in ("nse_cm", "nse_fo"):
        print(f"Downloading {segment}...", flush=True)
        url = client.scrip_master(exchange_segment=segment)
        if not isinstance(url, str) or not url.startswith("https://"):
            raise SystemExit(f"Kotak didn't return the {segment} list. Check NEO_CONSUMER_KEY in .env, or try again later.")
        try:
            reply = httpx.get(url, timeout=120, follow_redirects=True)
            reply.raise_for_status()
        except httpx.HTTPError as exc:
            raise SystemExit(f"Couldn't download the {segment} list ({type(exc).__name__}). Try again in a minute.")
        out.append(io.StringIO(reply.content.decode("utf-8-sig", errors="replace")))
    return out


def update(universe, cm, fo, today):
    universe = Path(universe)
    with open(universe, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    want = {r["symbol"] for r in rows}
    cash, fut = read_cash(cm, want), read_futures(fo, want, today)
    had = sum(bool(r.get("fut_token")) for r in rows)
    if len(cash) < len(rows) * .5 or len(fut) < had * .5:
        raise SystemExit(f"Only found {len(cash)} shares and {len(fut)} futures for {len(rows)} symbols, "
                         "so universe.csv was left unchanged. The files may be incomplete.")
    for r in rows:
        s = r["symbol"]
        r["cash_token"] = cash.get(s, r.get("cash_token") or "")
        # No current contract: leave these blank rather than keep an expired one.
        _, r["fut_token"], r["fut_symbol"], r["lot_size"] = fut.get(s, (None, "", "", ""))
    shutil.copy2(universe, f"{universe}.bak")
    tmp = Path(f"{universe}.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        w.writerows({k: r.get(k) or "" for k in FIELDS} for r in rows)
    os.replace(tmp, universe)

    print(f"Shares found: {len(cash)} of {len(rows)}. Futures found: {len(fut)}.")
    for d in sorted({f[0] for f in fut.values()}):
        print(f"  {sum(f[0] == d for f in fut.values())} futures expire on {d:%d %b %Y}")
    lost = [r["symbol"] for r in rows if r["symbol"] not in cash]
    if lost:
        print("Not in Kotak's share list (renamed or delisted?), old code kept:", ", ".join(lost))
    none = [r["symbol"] for r in rows if r["symbol"] not in fut]
    if none:
        print("No futures (normal for ETFs):", ", ".join(none))
    print("Restart the app to use the new codes.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cm")
    ap.add_argument("--fo")
    ap.add_argument("--universe", default=BASE / "data/universe.csv")
    a = ap.parse_args()
    if bool(a.cm) != bool(a.fo):
        raise SystemExit("Give both --cm and --fo, or neither to download them.")
    today = datetime.now(IST).date()
    if a.cm:
        for p in (a.cm, a.fo):
            if not Path(p).exists():
                raise SystemExit(f"Can't find {p}. Run this without --cm and --fo to download the lists automatically.")
        with open(a.cm, newline="", encoding="utf-8-sig") as cm, open(a.fo, newline="", encoding="utf-8-sig") as fo:
            update(a.universe, cm, fo, today)
    else:
        update(a.universe, *download(), today)


if __name__ == "__main__":
    main()
