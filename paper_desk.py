"""Isolated, long-only paper account for the ten Paper Desk rules."""
import json
import math
import os
import tempfile
import uuid
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

import clock
from charges import ChargeModel
import smart_algos as smart
import swing_compare
import index_timing

FINGERS = {
    "L1": ("Intraday", "5-minute close above the first 15-minute high"),
    "L2": ("Intraday", "Three closes above VWAP, then a VWAP touch and close above"),
    "L3": ("Intraday", "New day high on 1.5x recent volume"),
    "L4": ("Intraday", "9-bar average crosses above the 21-bar average"),
    "L5": ("Intraday", "14-bar RSI crosses back above 30"),
    "R1": ("Swing", "Price breaks the previous 20-day high"),
    "R2": ("Swing", "20-day uptrend pullback and recovery above yesterday's high"),
    "R3": ("Swing", "Above the 50-day average with 2-day RSI below 10"),
    "R4": ("Swing", "10-day average crosses above the 30-day average"),
    "R5": ("Swing", "Yesterday had the smallest 7-day range; price breaks its high"),
}


def _number(name, default):
    return float(os.getenv(name, default))


def _date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None


def _time(value):
    if isinstance(value, datetime):
        return value.timetz().replace(tzinfo=None)
    if isinstance(value, dtime):
        return value.replace(tzinfo=None)
    if value:
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).time().replace(tzinfo=None)
        except ValueError:
            try:
                return dtime.fromisoformat(str(value)[:8])
            except ValueError:
                pass
    return clock.now().time().replace(tzinfo=None)


def _age(stamp, now):
    """Seconds from an ISO timestamp to now."""
    try:
        then = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    if then.tzinfo is None:
        then = then.replace(tzinfo=clock.IST)
    return (now - then).total_seconds()


def _sma(values, length):
    return sum(values[-length:]) / length if len(values) >= length else None


def _rsi(values, length):
    if len(values) < length + 1:
        return None
    changes = [values[i] - values[i - 1] for i in range(len(values) - length, len(values))]
    up = sum(max(x, 0) for x in changes) / length
    down = sum(max(-x, 0) for x in changes) / length
    return 100.0 if down == 0 else 100 - 100 / (1 + up / down)


def _trading_sessions(start, end):
    count = 0
    while start < end:
        start += timedelta(days=1)
        if start.weekday() < 5:
            count += 1
    return count


def _bar_signal(finger, bars):
    """Return whether the newest, finished bar triggers this rule."""
    if not bars:
        return False
    b = bars[-1]
    closes = [x["close"] for x in bars]
    if finger == "L1":
        opening = [x for x in bars if x["date"] == b["date"] and
                   dtime(9, 15) <= _time(x["time"]) < dtime(9, 30)]
        return bool(opening and dtime(9, 30) <= _time(b["time"]) < dtime(11, 30)
                    and b["close"] > max(x["high"] for x in opening))
    if finger == "L2":
        today = [x for x in bars if x["date"] == b["date"]]
        if len(today) < 4:
            return False
        typical = [(x["high"] + x["low"] + x["close"]) / 3 for x in today]
        vol = [max(0, x.get("volume", 0)) for x in today]
        pv = sum(p * v for p, v in zip(typical, vol))
        vwap = pv / sum(vol) if sum(vol) else typical[-1]
        return (all(x["close"] > vwap for x in today[-4:-1])
                and b["low"] <= vwap <= b["close"])
    if finger == "L3":
        recent = bars[-21:-1]
        if len(recent) < 20:
            return False
        prior_day_high = max((x["high"] for x in bars[:-1] if x["date"] == b["date"]), default=0)
        return b["high"] > prior_day_high and b["volume"] > 1.5 * (sum(x["volume"] for x in recent) / 20)
    if finger == "L4":
        if len(closes) < 22:
            return False
        return _sma(closes[:-1], 9) <= _sma(closes[:-1], 21) and _sma(closes, 9) > _sma(closes, 21)
    if finger == "L5":
        if len(closes) < 16:
            return False
        before, now = _rsi(closes[:-1], 14), _rsi(closes, 14)
        return before is not None and now is not None and before <= 30 < now
    return False


def _daily_signals(finger, bars):
    if len(bars) < 2:
        return False
    closes = [b["close"] for b in bars]
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    today, yesterday = bars[-1], bars[-2]
    if finger == "R1":
        return len(bars) >= 21 and today["close"] > max(highs[-21:-1])
    if finger == "R2":
        if len(bars) < 51:
            return False
        ma20, ma50 = _sma(closes, 20), _sma(closes, 50)
        dipped = any(b["low"] <= _sma(closes[:i + 1], 20) * 1.01
                     for i, b in enumerate(bars[-4:-1], start=len(bars) - 4))
        return bool(ma20 > ma50 and dipped and today["close"] > ma20 and today["close"] > yesterday["high"])
    if finger == "R3":
        rsi2 = _rsi(closes, 2)
        return len(bars) >= 51 and today["close"] > _sma(closes, 50) and rsi2 is not None and rsi2 < 10
    if finger == "R4":
        if len(bars) < 31:
            return False
        return _sma(closes[:-1], 10) <= _sma(closes[:-1], 30) and _sma(closes, 10) > _sma(closes, 30)
    if finger == "R5":
        if len(bars) < 8:
            return False
        ranges = [b["high"] - b["low"] for b in bars[-8:-1]]
        return ranges[-1] == min(ranges) and today["close"] > yesterday["high"]
    return False


class PaperDesk:
    """A self-contained account; it has no Kotak client and cannot submit orders."""

    def __init__(self, universe, base: Path, state=None, checks=None):
        self.universe = {i.symbol: i for i in universe}
        self.path = Path(base) / "data" / "paper_desk.json"
        self.initial_capital = _number("PAPER_CAPITAL", 50000)
        self.trade_value = _number("PAPER_TRADE_VALUE", 5000)
        self.slippage = _number("PAPER_SLIPPAGE_PCT", 0.03) / 100
        self.daily_loss_limit = _number("PAPER_DAILY_LOSS_LIMIT", 500)
        self.monthly_loss_limit = _number("PAPER_MONTHLY_LOSS_LIMIT", 5000)
        self.intraday_stop_pct = _number("PAPER_INTRADAY_STOP_PCT", 0.7)
        self.intraday_target_pct = _number("PAPER_INTRADAY_TARGET_PCT", 1.4)
        self.swing_stop_pct = _number("PAPER_SWING_STOP_PCT", 5)
        self.swing_target_pct = _number("PAPER_SWING_TARGET_PCT", 10)
        self.max_trades_per_rule = int(_number("PAPER_MAX_TRADES_PER_RULE", 2))
        self.filter_enabled = os.getenv("PAPER_RESISTANCE_FILTER", "0") == "1"
        self.state = state
        self.algos = {name: on for name, (_, on) in smart.ALGOS.items()}
        self.checks = checks                    # buy_checks.BuyChecks, or None to buy without checks
        self.intraday_enabled = True
        self.old_bars = {}                      # older daily bars, used only by the NIFTYBEES comparison
        self.index_bars = []                    # long NIFTYBEES history for the monthly test
        self.index_problem = None
        self._timing = {"ready": False, "why": "NIFTYBEES history hasn't loaded yet."}
        self._compare = {"ready": False, "why": "Price history hasn't loaded yet."}
        self.costs = ChargeModel({
            "brk_delivery_pct": _number("PAPER_BROKERAGE_DELIVERY_PCT", 0.20),
            "brk_intraday_flat": _number("PAPER_BROKERAGE_INTRADAY_FLAT", 10),
            "brk_intraday_pct": _number("PAPER_BROKERAGE_INTRADAY_PCT", 0.05),
            "dp_charge": _number("PAPER_DP_CHARGE", 30),
            "sebi_per_cr": _number("PAPER_SEBI_PER_CRORE", 10),
            "gst": _number("PAPER_GST", 0.18),
            "stt": {"delivery": (0.1, 0.1), "intraday": (0.0, 0.025), "futures": (0.0, 0.05)},
            "txn": {"delivery": _number("PAPER_NSE_PCT", 0.00307),
                    "intraday": _number("PAPER_NSE_PCT", 0.00307),
                    "futures": 0.00183},
            "stamp": {"delivery": _number("PAPER_DELIVERY_STAMP_PCT", 0.015),
                      "intraday": _number("PAPER_INTRADAY_STAMP_PCT", 0.003),
                      "futures": 0.002},
        })
        self.cash = self.initial_capital
        self.trades = []
        self.skipped = []
        self.paused = False
        self.prices = {}
        self.bars = {s: [] for s in self.universe}
        self.daily_bars = {s: [] for s in self.universe}
        self._building = {}
        self._volume = {}
        self._last_signal = {}
        self._swing_checked = set()
        self.resistance_zones = {}
        self._replay_cache = replay_summary(self.bars, self.daily_bars)
        self._replay_compare = None
        self._load()

    def _load(self):
        if not self.path.exists():
            return
        try:
            saved = json.loads(self.path.read_text())
            self.cash = float(saved["cash"])
            self.trades = saved["trades"]
            self.skipped = saved.get("skipped", [])
            self.paused = bool(saved.get("paused", False))
            self.filter_enabled = bool(saved.get("filter_enabled", self.filter_enabled))
            self._swing_checked = set(saved.get("swing_checked", []))
            self.algos.update({k: bool(v) for k, v in saved.get("algos", {}).items() if k in self.algos})
            if "intraday_enabled" in saved:
                self.intraday_enabled = bool(saved["intraday_enabled"])
            else:
                # Accounts from before 31 Dec 2026 move once to swing-only with the smart layer off,
                # because both lost money on past prices. The page's switches turn them back on.
                self.intraday_enabled = False
                self.algos = dict.fromkeys(self.algos, False)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"Unable to restore Paper Desk account from {self.path}") from exc

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"cash": self.cash, "trades": self.trades, "skipped": self.skipped,
                   "paused": self.paused, "filter_enabled": self.filter_enabled,
                   "swing_checked": sorted(self._swing_checked), "algos": self.algos,
                   "intraday_enabled": self.intraday_enabled}
        fd, tmp = tempfile.mkstemp(prefix=".paper-desk-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(payload, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def set_history(self, symbol, interval, bars, refresh=True):
        target = self.daily_bars if interval == "D" else self.bars
        target[symbol] = [dict(b) for b in bars]
        if refresh:
            self.refresh_replay()

    def refresh_replay(self):
        """Slow with full history, so the app runs it in a thread. Works on copies."""
        bars = {s: list(b) for s, b in self.bars.items()}
        daily = {s: list(b) for s, b in self.daily_bars.items()}
        plain, clever = replay_rules(bars, daily), replay_rules(bars, daily, clever=True)
        self._replay_cache = _by_finger(plain)
        self._replay_compare = {label: {name: _trade_stats([{**t, "status": "CLOSED"} for t in rows if t["finger"][0] == side])
                                        for name, rows in (("plain", plain), ("smart", clever))}
                                for label, side in (("Intraday", "L"), ("Swing", "R"))}

    def refresh_compare(self):
        """Swing rules against holding NIFTYBEES. Slow, so the app runs it in a thread."""
        daily = {s: swing_compare.merge_bars(self.old_bars.get(s, []), list(b)) for s, b in self.daily_bars.items()}
        low = ChargeModel({**vars(self.costs), "brk_delivery_pct": 0, "dp_charge": 13.5})
        etfs = {s for s, i in self.universe.items() if "ETF" in (i.sector or "")}
        self._compare = swing_compare.compare(
            daily, _daily_signals, self.costs, low, self.initial_capital, self.trade_value, self.slippage, skip=etfs,
            stop_pct=self.swing_stop_pct, target_pct=self.swing_target_pct)

    def refresh_timing(self):
        """Hold NIFTYBEES or cash, decided monthly. For information only; the desk never trades it."""
        hold = swing_compare.HOLD
        prices = swing_compare.merge_bars(self.old_bars.get(hold, []), list(self.daily_bars.get(hold, [])))
        if not self.index_bars:
            self._timing = {"ready": False, "why": self.index_problem or "Loading NIFTYBEES's long history."}
        elif not index_timing.agrees(self.index_bars, prices):
            self._timing = {"ready": False, "why": "The fund values couldn't be checked against Kotak's NIFTYBEES prices, so the test wasn't run."}
        else:
            self._timing = index_timing.study(self.index_bars, self.costs, self.initial_capital, self.slippage)

    def set_algo(self, name, enabled):
        if name == "intraday":
            self.intraday_enabled = bool(enabled)
            self._save()
            return
        if name not in self.algos:
            raise ValueError("Unknown algorithm")
        self.algos[name] = bool(enabled)
        self._save()

    def mood(self):
        """Market mood from live prices. ETFs are left out because they repeat the stocks inside them."""
        return smart.market_mood([q["pct"] for s, q in self.prices.items()
                                  if q.get("fresh") and "ETF" not in (self.universe[s].sector or "")])

    def _held_back(self, finger):
        """Why this rule can't buy now: (kind, text) or None."""
        if finger[0] == "L" and not self.intraday_enabled:
            return "intraday", "intraday buying is switched off"
        if self.algos["mood"]:
            m = self.mood()
            if finger not in smart.ALLOWED[m["mood"]]:
                return "mood", f'market {m["mood"].lower()}, {m["up"]} of {m["total"]} stocks up'
        if self.algos["bench"] and smart.benched(self._replay_cache.get(finger, {})):
            r = self._replay_cache[finger]
            return "bench", f'rule lost ₹{-r["net"]:,.0f} over {r["total"]} replay trades'
        return None

    def set_resistance_zones(self, zones):
        self.resistance_zones = zones

    def mark_stale(self, older_than=None):
        """Mark prices stale: all of them, or only those we last received over `older_than` seconds ago."""
        now = clock.now()
        for quote in self.prices.values():
            if older_than is None or _age(quote["timestamp"], now) > older_than:
                quote["fresh"] = False

    def finish_session(self, session_date, replay=True):
        for symbol, bar in list(self._building.items()):
            if bar["date"] == session_date:
                self._finish_bar(symbol, bar)
                self._building.pop(symbol, None)
        for symbol in self.universe:
            self._finish_daily(symbol, session_date)
        if replay:
            self.refresh_replay()

    def _finish_daily(self, symbol, session_date):
        bars = [b for b in self.bars[symbol] if b["date"] == session_date]
        if not bars:
            return
        daily = {"date": session_date, "open": bars[0]["open"],
                 "high": max(b["high"] for b in bars), "low": min(b["low"] for b in bars),
                 "close": bars[-1]["close"], "volume": sum(b["volume"] for b in bars)}
        history = self.daily_bars[symbol]
        if history and history[-1]["date"] == session_date:
            history[-1] = daily
        else:
            history.append(daily)

    def on_tick(self, tick):
        symbol = tick.get("symbol")
        price = tick.get("ltp")
        if tick.get("kind", "cash") != "cash" or symbol not in self.universe:
            return
        if not price or not tick.get("fresh", True):
            if symbol in self.prices:
                self.prices[symbol]["fresh"] = False
            return
        now = tick.get("timestamp") or clock.now().isoformat()
        d = _date(now) or clock.now().date()
        tm = _time(tick.get("last_trade_time") or now)
        if _date(tick.get("last_trade_time") or now) != d:
            return
        # A quiet stock's last trade can be minutes old. Its price is still current, but it must not
        # build an old candle, and exits must follow the actual time.
        received = datetime.fromisoformat(str(now).replace("Z", "+00:00"))
        recent = _age(tick.get("last_trade_time") or now, received if received.tzinfo else received.replace(tzinfo=clock.IST)) <= 60
        if not recent:
            tm = _time(now)
        quote = {"symbol": symbol, "price": float(price), "bid": float(tick.get("bid") or price),
                 "ask": float(tick.get("ask") or price), "time": tm.isoformat(),
                 "date": d.isoformat(), "timestamp": str(now), "fresh": True,
                 "pct": self._day_change(symbol, float(price), tick)}
        self.prices[symbol] = quote
        if recent:
            self._make_bar(symbol, quote, tick.get("volume"))
        self._manage_open(quote)
        self._check_swing(d, tm)

    def _day_change(self, symbol, price, tick):
        """Percent change from the previous close. The feeds send prev_close, not a ready-made percentage."""
        if tick.get("pct") is not None:
            return float(tick["pct"])
        previous = tick.get("prev_close") or self.universe[symbol].prev_close
        return (price / float(previous) - 1) * 100 if previous else 0.0

    def _strongest(self, options, finger=None, product=None):
        """The biggest riser today that isn't held, fits one trade's budget and passes the buy checks."""
        held = {t["symbol"] for t in self.trades if t["status"] == "OPEN"}
        blocked = None
        chosen = None
        hold = self._held_back(finger) if finger else None
        for _, symbol, quote in sorted(options, key=lambda x: x[0], reverse=True):
            if symbol in held or quote["ask"] * (1 + self.slippage) > self.trade_value:
                continue
            if product and self._levels(symbol, quote, product)["qty"] < 1:
                continue                        # one share would risk more than a trade is allowed to lose
            why = self.checks.reasons(symbol, product, _date(quote["date"]), self.daily_bars[symbol]) \
                if self.checks and finger else []
            if hold and not why:                # follow what the rule would have bought, then stop
                self._note_blocked(finger, product, symbol, quote, [hold[1]], hold[0])
                break
            if not why:
                chosen = symbol, quote
                break
            blocked = blocked or (symbol, quote, why)
        if blocked and not hold:                       # the one we would have bought: follow it to see if the check helped
            self._note_blocked(finger, product, *blocked)
        return chosen

    def _can_enter(self, finger, product, day):
        if self.paused or self._is_loss_blocked(day):
            return False
        count = sum(t["finger"] == finger and t["opened"][:10] == day for t in self.trades)
        return product != "MIS" or count < self.max_trades_per_rule

    def _note_blocked(self, finger, product, symbol, quote, why, kind="check"):
        day = quote["date"]
        seen = any(t["finger"] == finger and t["symbol"] == symbol and t["opened"][:10] == day for t in self.skipped)
        if not seen and self._can_enter(finger, product, day):
            self._skip(finger, symbol, quote, product, self._levels(symbol, quote, product), "; ".join(why), kind)

    def _levels(self, symbol, quote, product):
        """Entry, stop, target and quantity, and how they were set."""
        entry = round(quote["ask"] * (1 + self.slippage), 4)
        stop_pct, target_pct = ((self.intraday_stop_pct, self.intraday_target_pct)
                                if product == "MIS" else (self.swing_stop_pct, self.swing_target_pct))
        budget, move = self.trade_value, None
        if self.algos["stops"]:
            bars = self.bars if product == "MIS" else self.daily_bars
            found = smart.adaptive_levels(product, bars.get(symbol, []))
            if found:
                allowed_loss = self.trade_value * stop_pct / 100       # never risk more than the fixed settings did
                stop_pct, target_pct, move = found
                budget = min(self.trade_value, allowed_loss / (stop_pct / 100))
        return {"entry": entry, "stop": entry * (1 - stop_pct / 100), "target": entry * (1 + target_pct / 100),
                "qty": math.floor(budget / entry), "stop_pct": round(stop_pct, 2), "target_pct": round(target_pct, 2),
                "move": None if move is None else round(move, 2)}

    def _skip(self, finger, symbol, quote, product, plan, reason, kind):
        """Follow a trade we didn't make, with the same exits and charges."""
        entry, stop, target, qty = plan["entry"], plan["stop"], plan["target"], plan["qty"]
        if qty < 1:
            return
        product_kind = "intraday" if product == "MIS" else "delivery"
        entry_fees = self.costs.leg("cash", product, "B", entry * qty, product_kind)["total"]
        self.skipped.append({"finger": finger, "symbol": symbol, "product": product,
                             "opened": quote["timestamp"], "entry": entry, "entry_price": entry,
                             "stop": round(stop, 4), "target": round(target, 4), "qty": qty,
                             "entry_fees": entry_fees, "charges": entry_fees, "status": "OPEN",
                             "first_stop": round(stop, 4), "trail": self.algos["trail"], "reason": reason, "kind": kind})
        self._save()

    def _why(self, finger, plan, product):
        """The decision in plain words, saved with the trade so the page can show which algorithms acted."""
        m, steps = self.mood(), [["rule", f"{FINGERS[finger][1]}."]]
        if self.algos["mood"]:
            steps.append(["mood", f'{m["mood"]}: {m["up"]} of {m["total"]} stocks up, so this rule may buy.' if m["mood"] != smart.UNKNOWN
                          else f'Not judged: only {m["total"]} stocks had live prices, so all rules could buy.'])
        if self.algos["stops"]:
            bar = "5 minutes" if product == "MIS" else "day"
            steps.append(["stops", f'It usually moves {plan["move"]}% every {bar}, so the stop is {plan["stop_pct"]}% away and the target {plan["target_pct"]}%.'
                          if plan["move"] else f'Not enough history, so the usual {plan["stop_pct"]}% stop and {plan["target_pct"]}% target apply.'])
        if self.checks:
            steps.append(["checks", "Passed every buy check that was on."])
        return steps

    def _trail(self, trade, quote):
        """Move the stop up as the trade gains. Used for real paper trades and the ones we only follow."""
        if not trade.get("trail") or quote["bid"] <= trade.get("best", trade["entry_price"]):
            return
        trade["best"] = quote["bid"]
        first = trade["first_stop"]
        kind = "intraday" if trade["product"] == "MIS" else "delivery"
        fees = trade["entry_fees"] + self.costs.leg("cash", trade["product"], "S", trade["entry_price"] * trade["qty"], kind)["total"]
        new = round(smart.trailed_stop(trade["entry_price"], first, trade["stop"], quote["bid"], fees / trade["qty"]), 4)
        # small steps are skipped so the account file isn't rewritten on every tick
        if new - trade["stop"] < (trade["entry_price"] - first) * .1:
            return
        trade["stop"] = new
        if "why" in trade:
            trade["moves"] = trade.get("moves", 0) + 1
            trade["moved_at"] = quote["timestamp"]
        self._save()

    def _make_bar(self, symbol, q, cumulative_volume):
        minute = q["time"][:5]
        hour, mins = map(int, minute.split(":"))
        bucket_min = (mins // 5) * 5
        key = f'{q["date"]}T{hour:02d}:{bucket_min:02d}'
        prev_vol = self._volume.get(symbol)
        cumulative = float(cumulative_volume or 0)
        vol = max(0, cumulative - prev_vol) if prev_vol is not None and cumulative >= prev_vol else 0
        self._volume[symbol] = cumulative
        b = self._building.get(symbol)
        if b and b["time"] != key:
            self._finish_bar(symbol, b)
            if b["date"] != q["date"]:
                self._finish_daily(symbol, b["date"])
            b = None
        if b is None:
            b = {"time": key, "date": q["date"], "open": q["price"], "high": q["price"],
                 "low": q["price"], "close": q["price"], "volume": vol}
            self._building[symbol] = b
        else:
            b["high"] = max(b["high"], q["price"])
            b["low"] = min(b["low"], q["price"])
            b["close"] = q["price"]
            b["volume"] += vol
        if not self.bars[symbol] or self.bars[symbol][-1]["date"] != q["date"]:
            pass

    def _finish_bar(self, symbol, bar):
        history = self.bars[symbol]
        if not history or history[-1]["time"] != bar["time"]:
            history.append(dict(bar))
            del history[:-2500]
        self._evaluate_intraday(bar["date"], bar["time"])

    def _is_loss_blocked(self, date_key):
        day_net = self._realised(date_key=date_key) + self._open_net(date_key=date_key)
        month_net = self._realised(month_key=date_key[:7]) + self._open_net(month_key=date_key[:7])
        return day_net <= -self.daily_loss_limit or month_net <= -self.monthly_loss_limit

    def _open_net(self, date_key=None, month_key=None):
        total = 0.0
        for t in self.trades:
            if t["status"] != "OPEN":
                continue
            if date_key and t["opened"][:10] != date_key:
                continue
            if month_key and t["opened"][:7] != month_key:
                continue
            q = self.prices.get(t["symbol"])
            if q and q.get("fresh"):
                exit_price = q["bid"] * (1 - self.slippage)
                fee = self.costs.leg("cash", t["product"], "S", exit_price * t["qty"])["total"]
                total += (exit_price - t["entry_price"]) * t["qty"] - t["entry_fees"] - fee
        return total

    def _realised(self, date_key=None, month_key=None):
        return sum(t.get("net", 0) for t in self.trades if t["status"] == "CLOSED"
                   and (not date_key or t["closed"][:10] == date_key)
                   and (not month_key or t["closed"][:7] == month_key))

    def _manage_open(self, q):
        for t in list(self.trades):
            if t["status"] != "OPEN" or t["symbol"] != q["symbol"]:
                continue
            opened = _date(t["opened"])
            today = date.fromisoformat(q["date"])
            tm = _time(q["time"])
            if t["product"] == "MIS" and today > opened:
                self._close(t, q, "NEXT-SESSION")
                continue
            if t["product"] == "MIS" and tm >= dtime(15, 0):
                self._close(t, q, "15:00-EXIT")
                continue
            bid = q["bid"]
            if bid <= t["stop"]:
                self._close(t, q, "TRAILING-STOP" if t["stop"] > t.get("first_stop", t["stop"]) else "STOP")
            elif bid >= t["target"]:
                self._close(t, q, "TARGET")
            elif t["product"] == "CNC" and _trading_sessions(opened, today) >= 15:
                self._close(t, q, "15-SESSION-EXIT")
            else:
                self._trail(t, q)
        for t in self.skipped:
            if t["status"] != "OPEN" or t["symbol"] != q["symbol"]:
                continue
            opened = _date(t["opened"])
            today = date.fromisoformat(q["date"])
            tm = _time(q["time"])
            if t["product"] == "MIS" and today > opened:
                self._close_skipped(t, q, "NEXT-SESSION")
            elif t["product"] == "MIS" and tm >= dtime(15, 0):
                self._close_skipped(t, q, "15:00-EXIT")
            elif q["bid"] <= t["stop"]:
                self._close_skipped(t, q, "STOP")
            elif q["bid"] >= t["target"]:
                self._close_skipped(t, q, "TARGET")
            elif t["product"] == "CNC" and _trading_sessions(opened, today) >= 15:
                self._close_skipped(t, q, "15-SESSION-EXIT")
            else:
                self._trail(t, q)

    def _close(self, trade, quote, reason):
        exit_price = round(float(quote["bid"]) * (1 - self.slippage), 4)
        kind = "intraday" if trade["product"] == "MIS" else "delivery"
        exit_fees = self.costs.leg("cash", trade["product"], "S", exit_price * trade["qty"], kind)["total"]
        gross = (exit_price - trade["entry_price"]) * trade["qty"]
        fees = trade["entry_fees"] + exit_fees
        net = round(gross - fees, 2)
        trade.update({"status": "CLOSED", "closed": quote["timestamp"], "exit_price": exit_price,
                      "exit_fees": exit_fees, "charges": round(fees, 2), "gross": round(gross, 2),
                      "net": net, "exit_reason": reason})
        self.cash += exit_price * trade["qty"] - exit_fees
        self._save()

    def _close_skipped(self, trade, quote, reason):
        exit_price = round(float(quote["bid"]) * (1 - self.slippage), 4)
        kind = "intraday" if trade["product"] == "MIS" else "delivery"
        exit_fees = self.costs.leg("cash", trade["product"], "S", exit_price * trade["qty"], kind)["total"]
        gross = (exit_price - trade["entry_price"]) * trade["qty"]
        fees = trade["entry_fees"] + exit_fees
        trade.update({"status": "CLOSED", "closed": quote["timestamp"], "exit_price": exit_price,
                      "exit_fees": exit_fees, "charges": round(fees, 2), "gross": round(gross, 2),
                      "net": round(gross - fees, 2), "exit_reason": reason})
        self._save()

    def _evaluate_intraday(self, day, bar_time):
        completed_time = _time(bar_time)
        if completed_time < dtime(9, 30) or completed_time >= dtime(14, 15) or self.paused \
                or not self.intraday_enabled:
            return
        quote_by_sym = self.prices
        candidates = {}
        for symbol, history in self.bars.items():
            if not history or history[-1]["date"] != day:
                continue
            for finger in ("L1", "L2", "L3", "L4", "L5"):
                signal_key = (finger, day, symbol)
                if self._last_signal.get(signal_key) == history[-1]["time"]:
                    continue
                if _bar_signal(finger, history):
                    q = quote_by_sym.get(symbol)
                    if q and q.get("fresh"):
                        candidates.setdefault(finger, []).append((q["pct"], symbol, q))
        for finger, options in candidates.items():
            best = self._strongest(options, finger, "MIS")
            if best is None:
                continue
            symbol, quote = best
            if quote["date"] != day:
                continue
            key = (finger, day, symbol)
            self._last_signal[key] = self.bars[symbol][-1]["time"]
            self._enter(finger, symbol, quote, "MIS")

    def _check_swing(self, day, tm):
        if tm < dtime(14, 45) or self.paused or day.isoformat() in self._swing_checked:
            return
        self._swing_checked.add(day.isoformat())
        candidates = {finger: [] for finger in ("R1", "R2", "R3", "R4", "R5")}
        for symbol, q in self.prices.items():
            if not q.get("fresh"):
                continue
            hist = [b for b in self.daily_bars.get(symbol, []) if b["date"] < day.isoformat()]
            intraday = [b for b in self.bars.get(symbol, []) if b["date"] == day.isoformat()]
            today_bar = {"date": day.isoformat(),
                         "open": intraday[0]["open"] if intraday else q["price"],
                         "high": max([q["price"]] + [b["high"] for b in intraday]),
                         "low": min([q["price"]] + [b["low"] for b in intraday]),
                         "close": q["price"], "volume": sum(b["volume"] for b in intraday)}
            current = hist + [today_bar]
            for finger in candidates:
                if _daily_signals(finger, current):
                    candidates[finger].append((q["pct"], symbol, q))
        for finger, options in candidates.items():
            best = self._strongest(options, finger, "CNC")
            if best:
                self._enter(finger, *best, "CNC")

    def _enter(self, finger, symbol, quote, product):
        day = quote["date"]
        if self.paused or self._is_loss_blocked(day):
            return
        if any(t["status"] == "OPEN" and t["symbol"] == symbol for t in self.trades):
            return
        count = sum(t["finger"] == finger and t["opened"][:10] == day for t in self.trades)
        if product == "MIS" and count >= self.max_trades_per_rule:
            return
        plan = self._levels(symbol, quote, product)
        entry, stop, target = plan["entry"], plan["stop"], plan["target"]
        if self.filter_enabled and self._blocked_by_resistance(symbol, entry, target):
            self._skip(finger, symbol, quote, product, plan, "resistance-zone filter", "resistance")
            return
        qty = min(plan["qty"], math.floor(self.cash / entry))
        if qty < 1:
            return
        entry_fee = self.costs.leg("cash", product, "B", entry * qty,
                                   "intraday" if product == "MIS" else "delivery")["total"]
        while qty > 0 and entry * qty + entry_fee > self.cash:
            qty -= 1
            entry_fee = self.costs.leg("cash", product, "B", entry * qty,
                                       "intraday" if product == "MIS" else "delivery")["total"]
        if qty < 1:
            return
        self.cash -= entry * qty + entry_fee
        self.trades.append({"id": uuid.uuid4().hex[:12], "finger": finger, "symbol": symbol,
                            "product": product, "qty": qty, "opened": quote["timestamp"],
                            "entry_price": entry, "stop": round(stop, 4), "target": round(target, 4),
                            "entry_fees": entry_fee, "charges": entry_fee, "status": "OPEN",
                            "first_stop": round(stop, 4), "trail": self.algos["trail"],
                            "algos": [k for k, on in self.algos.items() if on],
                            "why": self._why(finger, plan, product)})
        self._save()

    def _blocked_by_resistance(self, symbol, price, target):
        return any(z.get("score", 0) >= 60 and price < z["bottom"] <= target
                   for z in self.resistance_zones.get(symbol, []))

    def toggle_pause(self, paused):
        self.paused = bool(paused)
        self._save()

    def close_all(self):
        for trade in list(self.trades):
            if trade["status"] == "OPEN":
                quote = self.prices.get(trade["symbol"])
                if quote and quote.get("fresh"):
                    self._close(trade, quote, "MANUAL-CLOSE")
        return self.summary()

    def _watched(self, finger):
        """The newest buy this rule was stopped from making: one still being followed, or else one from today."""
        today = clock.now().date().isoformat()
        rows = [t for t in self.skipped if t["finger"] == finger and (t["status"] == "OPEN" or t["opened"][:10] == today)]
        if not rows:
            return None
        t = next((t for t in reversed(rows) if t["status"] == "OPEN"), rows[-1])
        done = t["status"] == "CLOSED"
        last = t["exit_price"] if done else self.prices.get(t["symbol"], {}).get("price", t["entry_price"])
        net = t.get("net")
        if not done:
            exit_price = self.prices.get(t["symbol"], {}).get("bid", last) * (1 - self.slippage)
            kind = "intraday" if t["product"] == "MIS" else "delivery"
            fee = self.costs.leg("cash", t["product"], "S", exit_price * t["qty"], kind)["total"]
            net = round((exit_price - t["entry_price"]) * t["qty"] - t["entry_fees"] - fee, 2)
        start, end = t["opened"][:16], (t.get("closed") or "9999")[:16]
        path = [b["close"] for b in self.bars.get(t["symbol"], []) if start <= str(b["time"])[:16] <= end][-60:]
        return {"sym": t["symbol"], "qty": t["qty"], "opened": t["opened"], "entry": t["entry_price"], "last": last,
                "stop": t["stop"], "target": t["target"], "net": net, "path": [t["entry_price"]] + path,
                "done": done, "reason": t["reason"]}

    def finger_views(self):
        """The ten fingers in the shape static/paper-hands.js draws, newest open trade first."""
        views = []
        any_live = any(q.get("fresh") for q in self.prices.values())
        for finger, (_, rule) in FINGERS.items():
            held = [t for t in self.trades if t["finger"] == finger and t["status"] == "OPEN"]
            pos, note = None, "waiting"
            if held:
                t = held[-1]
                q = self.prices.get(t["symbol"], {})
                last = q.get("price", t["entry_price"])
                due = self.checks.next_results(t["symbol"], clock.now().date()) if self.checks else None
                exit_price = q.get("bid", last) * (1 - self.slippage)
                kind = "intraday" if t["product"] == "MIS" else "delivery"
                fee = self.costs.leg("cash", t["product"], "S", exit_price * t["qty"], kind)["total"]
                since = t["opened"][:16]
                path = [b["close"] for b in self.bars.get(t["symbol"], []) if str(b["time"])[:16] >= since][-60:]
                pos = {"id": t["id"], "sym": t["symbol"], "qty": t["qty"], "opened": t["opened"],
                       "entry": t["entry_price"], "last": last, "stop": t["stop"], "target": t["target"],
                       "net": round((exit_price - t["entry_price"]) * t["qty"] - t["entry_fees"] - fee, 2),
                       "path": [t["entry_price"]] + path, "fresh": bool(q.get("fresh")),
                       "why": t.get("why"), "algos": t.get("algos", []), "first_stop": t.get("first_stop", t["stop"]),
                       "trail": bool(t.get("trail")), "moves": t.get("moves", 0), "moved_at": t.get("moved_at"),
                       "results": due.isoformat() if due and (due - clock.now().date()).days <= 21 else None}
            elif self.paused:
                note = "paused"
            elif not any_live:
                note = "no prices"
            hold = self._held_back(finger) if any_live or finger[0] == "L" else None
            if hold and hold[0] == "intraday" and not pos:
                note = "off"
            if hold and note == "waiting":
                note = "held back"
            views.append({"id": finger, "rule": rule, "short": smart.SHORT[finger], "hold": hold and hold[1],
                          "watch": None if pos else self._watched(finger), "note": note, "pos": pos,
                          "also": [t["symbol"] for t in held[:-1]]})
        return views

    def balance_history(self):
        """Account value after each closed trade."""
        total, out = self.initial_capital, []
        for t in sorted((t for t in self.trades if t["status"] == "CLOSED"), key=lambda t: t["closed"]):
            total += t["net"]
            out.append([t["closed"][:16], round(total, 2)])
        return out[-300:]

    def summary(self):
        today = clock.now().date().isoformat()
        month = today[:7]
        open_trades = [t for t in self.trades if t["status"] == "OPEN"]
        open_value = sum(self.prices.get(t["symbol"], {}).get("price", t["entry_price"]) * t["qty"]
                         for t in open_trades)
        open_net = self._open_net()
        closed_net = self._realised()
        charges = sum(t.get("charges", 0) for t in self.trades)
        daily = round(self._realised(date_key=today) + self._open_net(date_key=today), 2)
        monthly = round(self._realised(month_key=month) + self._open_net(month_key=month), 2)
        stats = {}
        for finger in FINGERS:
            done = [t for t in self.trades if t["finger"] == finger and t["status"] == "CLOSED"]
            stats[finger] = {"won": sum(t["net"] > 0 for t in done), "total": len(done),
                             "gross": round(sum(t.get("gross", 0) for t in done), 2),
                             "charges": round(sum(t.get("charges", 0) for t in done), 2),
                             "net": round(sum(t.get("net", 0) for t in done), 2)}
        filter_comparison = {}
        for finger in FINGERS:
            with_filter = [t for t in self.trades if t["finger"] == finger]
            without_filter = with_filter + [t for t in self.skipped if t["finger"] == finger and t.get("kind", "resistance") == "resistance"]
            filter_comparison[finger] = {
                "with_filter": _trade_stats(with_filter),
                "without_filter": _trade_stats(without_filter),
            }
        helped = {}
        for kind in ("mood", "bench", "check"):
            rows = [t for t in self.skipped if t.get("kind") == kind]
            done = [t for t in rows if t["status"] == "CLOSED"]
            helped[kind] = {"count": len(rows), "done": len(done), "net": round(sum(t["net"] for t in done), 2)}
        return {"intraday_enabled": self.intraday_enabled, "compare": self._compare, "timing": self._timing,
                "smart": {"algos": [{"id": k, "name": name, "on": self.algos[k]} for k, (name, _) in smart.ALGOS.items()],
                          "mood": self.mood(), "helped": helped, "compare": self._replay_compare,
                          "benched": [f for f in FINGERS if smart.benched(self._replay_cache.get(f, {}))]},
                "checks": self.checks.summary(self.daily_bars) if self.checks else None,
                "label": "Paper trades", "capital": self.initial_capital, "cash": round(self.cash, 2),
                "balance": round(self.cash + open_value, 2), "net_liquidation": round(self.cash + open_value, 2),
                "today": daily, "month": monthly, "total_charges": round(charges, 2),
                "loss_limit_hit": daily <= -self.daily_loss_limit or monthly <= -self.monthly_loss_limit,
                "paused": self.paused, "filter_enabled": self.filter_enabled, "open": open_trades,
                "trades": self.trades[-100:], "skipped": self.skipped[-100:],
                "fingers": self.finger_views(), "balance_history": self.balance_history(),
                "rules": stats, "filter_comparison": filter_comparison, "replay": self._replay_cache,
                "price_history": {t["symbol"]: self.bars.get(t["symbol"], [])[-120:]
                                  for t in open_trades}}


def _trade_stats(rows):
    closed = [t for t in rows if t["status"] == "CLOSED"]
    return {"won": sum(t.get("net", 0) > 0 for t in closed), "total": len(closed),
            "gross": round(sum(t.get("gross", 0) for t in closed), 2),
            "charges": round(sum(t.get("charges", 0) for t in closed), 2),
            "net": round(sum(t.get("net", 0) for t in closed), 2)}


def replay_rules(bars_by_symbol, daily_bars=None, initial_capital=50000,
                 trade_value=5000, slippage_pct=0.03, clever=False):
    """Causal bar replay: signals use the close; fills begin no earlier than the next bar.

    clever=True adds the smart layer: market mood, adaptive stop and size, and trailing stop.

    If stop and target occur in one candle, stop wins because its low is tested first.
    """
    slippage = slippage_pct / 100
    trades = []
    costs = ChargeModel({
        "brk_delivery_pct": 0.20, "brk_intraday_flat": 10, "brk_intraday_pct": 0.05, "dp_charge": 30,
        "stt": {"delivery": (0.1, 0.1), "intraday": (0.0, 0.025), "futures": (0.0, 0.05)},
        "txn": {"delivery": 0.00307, "intraday": 0.00307, "futures": 0.00183},
        "stamp": {"delivery": 0.015, "intraday": 0.003, "futures": 0.002},
        "sebi_per_cr": 10, "gst": 0.18,
    })
    in_order = lambda rows: sorted((dict(b) for b in rows), key=lambda x: (x["date"], x.get("time", "")))
    bars_by_symbol = {s: in_order(b) for s, b in bars_by_symbol.items()}
    daily_bars = {s: in_order(b) for s, b in (daily_bars or {}).items()}
    moods = (smart.replay_moods(bars_by_symbol), smart.replay_moods(daily_bars)) if clever else ({}, {})

    def allowed(finger, bar, which):
        return finger in smart.ALLOWED[moods[which].get(smart.bar_key(bar), smart.UNKNOWN)]

    def plan(entry, product, history, stop_pct, target_pct):
        budget = trade_value
        found = smart.adaptive_levels(product, history) if clever else None
        if found:
            allowed_loss = trade_value * stop_pct / 100
            stop_pct, target_pct, _ = found
            budget = min(trade_value, allowed_loss / (stop_pct / 100))
        return math.floor(budget / entry), entry * (1 - stop_pct / 100), entry * (1 + target_pct / 100)

    def trail(trade, bar, product):
        """After the bar: its high can only raise the stop for later bars."""
        if clever and bar["high"] > trade.get("best", trade["entry"]):
            trade["best"] = bar["high"]
            value = trade["entry"] * trade["qty"]
            fees = costs.leg("cash", product, "B", value)["total"] + costs.leg("cash", product, "S", value)["total"]
            trade["stop"] = smart.trailed_stop(trade["entry"], trade["first_stop"], trade["stop"], bar["high"], fees / trade["qty"])

    for symbol, bars in bars_by_symbol.items():
        opened, history, daily_count = None, [], {}
        for i, bar in enumerate(bars):
            if opened:
                reason, raw_exit = None, None
                if bar["date"] != opened["date"]:
                    reason, raw_exit = "NEXT-SESSION", bar["open"]
                else:
                    if bar["open"] <= opened["stop"]:
                        reason, raw_exit = "STOP", bar["open"]
                    elif bar["low"] <= opened["stop"]:
                        reason, raw_exit = "STOP", opened["stop"]
                    elif bar["open"] >= opened["target"]:
                        reason, raw_exit = "TARGET", bar["open"]
                    elif bar["high"] >= opened["target"]:
                        reason, raw_exit = "TARGET", opened["target"]
                    elif _time(bar.get("time")) >= dtime(14, 55):
                        reason, raw_exit = "15:00-EXIT", bar["close"]
                if reason:
                    entry = opened["entry"]
                    exit_price = raw_exit * (1 - slippage)
                    entry_fee = costs.leg("cash", "MIS", "B", entry * opened["qty"])["total"]
                    exit_fee = costs.leg("cash", "MIS", "S", exit_price * opened["qty"])["total"]
                    gross = (exit_price - entry) * opened["qty"]
                    opened.update({"exit": exit_price, "exit_time": bar.get("time", bar["date"]),
                                   "reason": reason, "gross": round(gross, 2),
                                   "charges": round(entry_fee + exit_fee, 2),
                                   "net": round(gross - entry_fee - exit_fee, 2)})
                    trades.append(opened)
                    opened = None
                else:
                    trail(opened, bar, "MIS")
            history.append(bar)
            del history[:-160]                  # two sessions: more than any intraday rule looks back
            if opened or i + 1 >= len(bars) or _time(bar.get("time")) >= dtime(14, 15):
                continue
            signals = [finger for finger in ("L1", "L2", "L3", "L4", "L5")
                       if (not clever or allowed(finger, bar, 0)) and _bar_signal(finger, history)]
            finger = next((f for f in signals if daily_count.get((f, bar["date"]), 0) < 2), None)
            if not finger:
                continue
            fill_bar = bars[i + 1]
            entry = fill_bar["open"] * (1 + slippage)
            qty, stop, target = plan(entry, "MIS", history, 0.7, 1.4)
            if qty < 1:
                continue
            opened = {"finger": finger, "symbol": symbol, "date": fill_bar["date"],
                      "entry_time": fill_bar.get("time", fill_bar["date"]), "entry": entry, "qty": qty,
                      "stop": stop, "first_stop": stop, "target": target}
            daily_count[(finger, bar["date"])] = daily_count.get((finger, bar["date"]), 0) + 1
    for symbol, bars in daily_bars.items():
        opened, history = None, []
        for i, bar in enumerate(bars):
            if opened:
                reason, raw_exit = None, None
                if bar["open"] <= opened["stop"]:
                    reason, raw_exit = "STOP", bar["open"]
                elif bar["low"] <= opened["stop"]:
                    reason, raw_exit = "STOP", opened["stop"]
                elif bar["open"] >= opened["target"]:
                    reason, raw_exit = "TARGET", bar["open"]
                elif bar["high"] >= opened["target"]:
                    reason, raw_exit = "TARGET", opened["target"]
                elif i - opened["entry_index"] >= 15:
                    reason, raw_exit = "15-SESSION-EXIT", bar["close"]
                if reason:
                    exit_price = raw_exit * (1 - slippage)
                    entry_fee = costs.leg("cash", "CNC", "B", opened["entry"] * opened["qty"])["total"]
                    exit_fee = costs.leg("cash", "CNC", "S", exit_price * opened["qty"])["total"]
                    gross = (exit_price - opened["entry"]) * opened["qty"]
                    opened.update({"exit": exit_price, "exit_time": bar["date"], "reason": reason,
                                   "gross": round(gross, 2), "charges": round(entry_fee + exit_fee, 2),
                                   "net": round(gross - entry_fee - exit_fee, 2)})
                    trades.append(opened)
                    opened = None
                else:
                    trail(opened, bar, "CNC")
            history.append(bar)
            if opened or i + 1 >= len(bars):
                continue
            signals = [finger for finger in ("R1", "R2", "R3", "R4", "R5")
                       if (not clever or allowed(finger, bar, 1)) and _daily_signals(finger, history)]
            finger = signals[0] if signals else None
            if not finger:
                continue
            fill = bars[i + 1]
            entry = fill["open"] * (1 + slippage)
            qty, stop, target = plan(entry, "CNC", history, 5, 10)
            if qty < 1:
                continue
            opened = {"finger": finger, "symbol": symbol, "date": fill["date"],
                      "entry_time": fill.get("time", fill["date"]), "entry": entry, "qty": qty,
                      "stop": stop, "first_stop": stop, "target": target, "entry_index": i + 1}
    return trades


def replay_summary(bars_by_symbol, daily_bars=None):
    return _by_finger(replay_rules(bars_by_symbol, daily_bars))


def _by_finger(trades):
    output = {}
    for finger in FINGERS:
        rows = [t for t in trades if t["finger"] == finger]
        output[finger] = {"won": sum(t["net"] > 0 for t in rows), "total": len(rows),
                          "gross": round(sum(t["gross"] for t in rows), 2),
                          "charges": round(sum(t.get("charges", 0) for t in rows), 2),
                          "net": round(sum(t["net"] for t in rows), 2)}
    return output
