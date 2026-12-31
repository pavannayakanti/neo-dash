"""Deterministic support/resistance, formation, and alert engine."""
import hashlib
import json
import math
import os
import tempfile
import time as time_module
from datetime import datetime, time, timedelta
from pathlib import Path

import clock

PATTERN_RULES = {
    "double_top": "Two confirmed swing highs within tolerance; neckline is the lowest intervening swing low.",
    "double_bottom": "Two confirmed swing lows within tolerance; neckline is the highest intervening swing high.",
    "ascending_triangle": "At least two flat confirmed highs and rising confirmed lows.",
    "descending_triangle": "At least two flat confirmed lows and falling confirmed highs.",
    "symmetrical_triangle": "Confirmed highs descend while confirmed lows rise.",
    "bull_flag": "A rising impulse followed by a contained, downward-sloping consolidation.",
    "bear_flag": "A falling impulse followed by a contained, upward-sloping consolidation.",
    "range": "At least two confirmed highs and lows cluster at horizontal boundaries.",
    "head_and_shoulders": "Three confirmed highs with the middle highest and shoulders within tolerance.",
    "inverse_head_and_shoulders": "Three confirmed lows with the middle lowest and shoulders within tolerance.",
}


def confirmed_swings(bars, side):
    """Return swing points only after three later bars exist."""
    out = []
    key = "high" if side == "high" else "low"
    for i in range(3, len(bars) - 3):
        value = bars[i][key]
        neighbors = [b[key] for b in bars[i - 3:i]] + [b[key] for b in bars[i + 1:i + 4]]
        if (side == "high" and all(value > x for x in neighbors)) or \
                (side == "low" and all(value < x for x in neighbors)):
            out.append({"index": i, "price": value, "time": bars[i].get("time", bars[i].get("date")),
                        "volume": bars[i].get("volume", 0), "side": side})
    return out


def atr(bars, period=14):
    if len(bars) < period + 1:
        return None
    ranges = []
    for i in range(len(bars) - period, len(bars)):
        prev_close = bars[i - 1]["close"]
        ranges.append(max(bars[i]["high"] - bars[i]["low"],
                          abs(bars[i]["high"] - prev_close), abs(bars[i]["low"] - prev_close)))
    return sum(ranges) / period


def _level_id(timeframe, side, swings):
    anchor = min(str(s["time"]) for s in swings)
    return hashlib.sha1(f"{timeframe}|{side}|{anchor}".encode()).hexdigest()[:14]


def build_zones(bars, timeframe, price, other_timeframe_zones=None, limit=True):
    """Cluster confirmed swing points within half ATR and score stable zones."""
    volatility = atr(bars)
    if not volatility:
        return []
    points = confirmed_swings(bars, "high") + confirmed_swings(bars, "low")
    points.sort(key=lambda s: s["price"])
    clusters = []
    for point in points:
        cluster = next((c for c in clusters if abs(point["price"] - c["mean"]) <= 0.5 * volatility
                        and c["side"] == point["side"]), None)
        if cluster is None:
            clusters.append({"side": point["side"], "points": [point], "mean": point["price"]})
        else:
            cluster["points"].append(point)
            cluster["mean"] = sum(x["price"] for x in cluster["points"]) / len(cluster["points"])
    newest = len(bars) - 1
    zones = []
    for cluster in clusters:
        members = cluster["points"]
        if len(members) < 2:
            continue
        prices = [p["price"] for p in members]
        touches = len(members)
        recency = max(0, 1 - min(newest - p["index"] for p in members) / max(1, len(bars))) * 30
        touch_score = min(40, touches * 10)
        vol_avg = sum(max(0, p["volume"]) for p in members) / touches
        total_avg = sum(max(0, b.get("volume", 0)) for b in bars[-20:]) / max(1, min(20, len(bars)))
        volume_score = min(20, 10 * vol_avg / total_avg) if total_avg else 0
        bottom, top = min(prices) - 0.1 * volatility, max(prices) + 0.1 * volatility
        agrees = any(z["bottom"] <= top and z["top"] >= bottom for z in (other_timeframe_zones or []))
        agree_score = 10 if agrees else 0
        score = min(100, round(touch_score + recency + volume_score + agree_score))
        zones.append({"id": _level_id(timeframe, cluster["side"], members), "timeframe": timeframe,
                      "role": "resistance" if cluster["side"] == "high" else "support",
                      "bottom": round(bottom, 2), "top": round(top, 2), "touches": touches,
                      "score": score, "score_parts": {"touches": round(touch_score),
                      "recency": round(recency), "volume": round(volume_score), "timeframe_agreement": agree_score},
                      "last_touch": max(str(p["time"]) for p in members), "broken": False,
                      "manual": False, "pinned": False, "hidden": False})
    zones.sort(key=lambda z: (-z["score"], z["id"]))
    if not limit:
        return zones
    above = [z for z in zones if z["bottom"] > price][:3]
    below = [z for z in zones if z["top"] < price][:3]
    return above + below


def replay_alert_outcomes(symbol, bars, timeframe):
    """Replay qualifying level alerts causally; each prefix contains no later bars."""
    events, last_fire = [], {}
    source = bars[-30:] if timeframe == "D" else bars
    for i in range(15, len(source) - 10):
        prefix = source[:i + 1]
        volatility = atr(prefix)
        if not volatility:
            continue
        current = prefix[-1]["close"]
        for zone in build_zones(prefix, timeframe, current):
            if zone["score"] < 60:
                continue
            distance = min(abs(current - zone["bottom"]), abs(current - zone["top"]))
            kind = "touched" if zone["bottom"] <= current <= zone["top"] else \
                "approaching" if distance <= .3 * volatility else None
            direction = -1 if zone["role"] == "resistance" else 1
            broken = zone["role"] == "resistance" and current > zone["top"] + .25 * volatility
            broken = broken or zone["role"] == "support" and current < zone["bottom"] - .25 * volatility
            if broken:
                kind = "broken"
                direction = 1 if zone["role"] == "resistance" else -1
            if not kind:
                continue
            key = f'{zone["id"]}|{kind}'
            if key in last_fire and abs(current - last_fire[key]) < volatility:
                continue
            last_fire[key] = current
            target, adverse = current + direction * volatility, current - direction * volatility
            result = None
            for future_bar in source[i + 1:i + 11]:
                good = future_bar["high"] >= target if direction > 0 else future_bar["low"] <= target
                bad = future_bar["low"] <= adverse if direction > 0 else future_bar["high"] >= adverse
                if good and bad:
                    result = "loss"
                    break
                if bad:
                    result = "loss"
                    break
                if good:
                    result = "hit"
                    break
            if result:
                events.append({"symbol": symbol, "type": kind, "timeframe": timeframe,
                               "time": prefix[-1].get("time", prefix[-1].get("date")),
                               "price": current, "result": result, "source": "replay"})
        for pattern in detect_formations(prefix):
            if pattern["state"] not in ("forming", "confirmed"):
                continue
            kind = "formation_" + pattern["state"]
            bullish = pattern["type"] in ("double_bottom", "ascending_triangle", "bull_flag",
                                          "inverse_head_and_shoulders")
            direction = 1 if bullish else -1
            result = None
            target, adverse = current + direction * volatility, current - direction * volatility
            for future_bar in source[i + 1:i + 11]:
                good = future_bar["high"] >= target if direction > 0 else future_bar["low"] <= target
                bad = future_bar["low"] <= adverse if direction > 0 else future_bar["high"] >= adverse
                if good and bad or bad:
                    result = "loss"
                    break
                if good:
                    result = "hit"
                    break
            if result:
                events.append({"symbol": symbol, "type": kind, "timeframe": timeframe,
                               "time": prefix[-1].get("time", prefix[-1].get("date")),
                               "price": current, "result": result, "source": "replay"})
    return events


def detect_formations(bars, tolerance_pct=1.0, volume_multiple=1.5):
    """Recognize simple price formations from already-confirmed pivots only."""
    highs, lows = confirmed_swings(bars, "high"), confirmed_swings(bars, "low")
    pivots = sorted(highs + lows, key=lambda p: p["index"])
    if len(pivots) < 4:
        return []
    out = []
    scale = max(bars[-1]["close"] * tolerance_pct / 100, 0.01)

    def add(name, trigger, invalid, target, start, bullish=None):
        avg = sum(b.get("volume", 0) for b in bars[max(0, len(bars) - 20):-1]) / max(1, min(20, len(bars) - 1))
        last = bars[-1]
        if bullish is None:
            bullish = name in ("double_bottom", "ascending_triangle", "bull_flag", "inverse_head_and_shoulders")
        broken = last["close"] < invalid if bullish else last["close"] > invalid
        confirmed = ((last["close"] > trigger) if bullish else (last["close"] < trigger)) and \
            last.get("volume", 0) > avg * volume_multiple
        age = next((len(bars) - 1 - i for i, b in enumerate(bars) if b.get("time", b.get("date")) == start),
                   len(bars))
        state = "failed" if broken else "confirmed" if confirmed else "expired" if age > 50 else "forming"
        out.append({"id": hashlib.sha1(f"{name}|{start}".encode()).hexdigest()[:14],
                    "type": name, "state": state, "score": 60,
                    "trigger": round(trigger, 2), "invalid": round(invalid, 2),
                    "target": round(target, 2), "start": start,
                    "rule": PATTERN_RULES[name]})

    recent = pivots[-7:]
    hs = [p for p in recent if p["side"] == "high"]
    ls = [p for p in recent if p["side"] == "low"]
    if len(hs) >= 2 and abs(hs[-1]["price"] - hs[-2]["price"]) <= scale:
        neckline = min((p["price"] for p in ls if hs[-2]["index"] < p["index"] < hs[-1]["index"]),
                       default=min(hs[-1]["price"], hs[-2]["price"]) - scale)
        h = (hs[-1]["price"] + hs[-2]["price"]) / 2
        add("double_top", neckline, h + scale, neckline - (h - neckline), hs[-2]["time"])
    if len(ls) >= 2 and abs(ls[-1]["price"] - ls[-2]["price"]) <= scale:
        neckline = max((p["price"] for p in hs if ls[-2]["index"] < p["index"] < ls[-1]["index"]),
                       default=max(ls[-1]["price"], ls[-2]["price"]) + scale)
        h = (ls[-1]["price"] + ls[-2]["price"]) / 2
        add("double_bottom", neckline, h - scale, neckline + (neckline - h), ls[-2]["time"])
    if len(hs) >= 2 and len(ls) >= 2:
        h0, h1 = hs[-2:]
        l0, l1 = ls[-2:]
        if abs(h1["price"] - h0["price"]) <= scale and l1["price"] > l0["price"]:
            add("ascending_triangle", (h0["price"] + h1["price"]) / 2, l1["price"],
                h1["price"] + (h1["price"] - l0["price"]), h0["time"])
        if abs(l1["price"] - l0["price"]) <= scale and h1["price"] < h0["price"]:
            add("descending_triangle", (l0["price"] + l1["price"]) / 2, h1["price"],
                l1["price"] - (h0["price"] - l0["price"]), l0["time"])
        if h1["price"] < h0["price"] and l1["price"] > l0["price"]:
            add("symmetrical_triangle", h1["price"], l1["price"],
                h1["price"] + (h0["price"] - l0["price"]), h0["time"])
    if len(hs) >= 3:
        a, head, c = hs[-3:]
        if head["price"] > max(a["price"], c["price"]) and abs(a["price"] - c["price"]) <= scale:
            neckline = min((p["price"] for p in ls if a["index"] < p["index"] < c["index"]),
                           default=min(a["price"], c["price"]) - scale)
            add("head_and_shoulders", neckline, head["price"] + scale,
                neckline - (head["price"] - neckline), a["time"])
    if len(ls) >= 3:
        a, head, c = ls[-3:]
        if head["price"] < min(a["price"], c["price"]) and abs(a["price"] - c["price"]) <= scale:
            neckline = max((p["price"] for p in hs if a["index"] < p["index"] < c["index"]),
                           default=max(a["price"], c["price"]) + scale)
            add("inverse_head_and_shoulders", neckline, head["price"] - scale,
                neckline + (neckline - head["price"]), a["time"])
    if len(hs) >= 2 and len(ls) >= 2:
        top, bottom = max(p["price"] for p in hs[-3:]), min(p["price"] for p in ls[-3:])
        if max(p["price"] for p in hs[-3:]) - min(p["price"] for p in hs[-3:]) <= scale * 2 and \
                max(p["price"] for p in ls[-3:]) - min(p["price"] for p in ls[-3:]) <= scale * 2:
            add("range", top if bars[-1]["close"] > (top + bottom) / 2 else bottom,
                bottom if bars[-1]["close"] > (top + bottom) / 2 else top,
                top + (top - bottom) if bars[-1]["close"] > top else bottom - (top - bottom),
                min(hs[-1]["time"], ls[-1]["time"]), bullish=bars[-1]["close"] > (top + bottom) / 2)
    if len(bars) >= 8:
        impulse = bars[-8:-4]
        flag = bars[-4:]
        if impulse[-1]["close"] > impulse[0]["open"] * 1.03 and \
                flag[-1]["high"] < max(b["high"] for b in impulse) and flag[-1]["low"] > impulse[0]["open"]:
            add("bull_flag", max(b["high"] for b in flag), min(b["low"] for b in flag),
                max(b["high"] for b in flag) + (impulse[-1]["close"] - impulse[0]["open"]), impulse[0].get("time"))
        if impulse[-1]["close"] < impulse[0]["open"] * 0.97 and \
                flag[-1]["low"] > min(b["low"] for b in impulse) and flag[-1]["high"] < impulse[0]["open"]:
            add("bear_flag", min(b["low"] for b in flag), max(b["high"] for b in flag),
                min(b["low"] for b in flag) - (impulse[0]["open"] - impulse[-1]["close"]), impulse[0].get("time"))
    return out


class PriceSource:
    """Interface boundary for market data providers; Kotak remains the only implementation."""
    def subscribe(self, callback):
        raise NotImplementedError


class ScannerEngine:
    def __init__(self, universe, base: Path):
        self.universe = {i.symbol: i for i in universe}
        self.path = Path(base) / "data" / "scanner_state.json"
        self.prices = {}
        self.bars = {s: {"D": [], "15min": []} for s in self.universe}
        self.levels = {s: [] for s in self.universe}
        self._all_levels = {s: [] for s in self.universe}
        self.formations = {s: [] for s in self.universe}
        self.alerts = []
        self.alert_state = {}
        self.preferences = {}
        self.muted = set()
        self.snoozed = {}
        self.outcomes = []
        self.historical_outcomes = []
        self.broken_roles = {}
        self.previous_prices = {}
        self._partial_15 = {}
        self._partial_daily = {}
        self._seen_5min = {}
        self._feed_missing_since = None
        self._feed_down_alerted = False
        self._phone_minute = None
        self._pending_phone = []
        self._phone_count_by_day = {}
        self.last_scan = None
        self.status = "waiting for price feed"
        self.warnings = []
        self.pattern_tolerance_pct = float(os.getenv("SCANNER_PATTERN_TOLERANCE_PCT", "1.0"))
        self.pattern_volume_multiple = float(os.getenv("SCANNER_PATTERN_VOLUME_MULTIPLE", "1.5"))
        self._alerts_today = {}
        self._load()

    def _load(self):
        if not self.path.exists():
            return
        try:
            saved = json.loads(self.path.read_text())
            self.alerts = saved.get("alerts", [])
            self.alert_state = saved.get("alert_state", {})
            self.preferences = saved.get("preferences", {})
            self.levels.update(saved.get("levels", {}))
            self.muted = set(saved.get("muted", []))
            self.snoozed = saved.get("snoozed", {})
            self.outcomes = saved.get("outcomes", [])
            self.broken_roles = saved.get("broken_roles", {})
            self._phone_count_by_day = saved.get("phone_count_by_day", {})
        except (OSError, ValueError, TypeError) as exc:
            raise RuntimeError(f"Unable to restore Scanner state from {self.path}") from exc

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        state = {"alerts": self.alerts[-5000:], "alert_state": self.alert_state,
                 "preferences": self.preferences, "muted": sorted(self.muted),
                 "snoozed": self.snoozed, "outcomes": self.outcomes[-5000:],
                 "broken_roles": self.broken_roles, "phone_count_by_day": self._phone_count_by_day,
                 "levels": self.levels}
        fd, tmp = tempfile.mkstemp(prefix=".scanner-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(state, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def set_history(self, symbol, timeframe, bars):
        self.bars.setdefault(symbol, {"D": [], "15min": []})[timeframe] = [dict(b) for b in bars]
        self.rebuild(symbol)
        self.historical_outcomes = [o for o in self.historical_outcomes if o["symbol"] != symbol]
        self.historical_outcomes.extend(
            item for tf in ("15min", "D")
            for item in replay_alert_outcomes(symbol, self.bars[symbol][tf], tf)
        )
        self._save()

    def rebuild(self, symbol):
        series = self.bars.get(symbol)
        if not series:
            return
        daily = build_zones(series["D"], "D", 0, limit=False)
        intraday = build_zones(series["15min"], "15min", 0, daily, limit=False)
        daily = build_zones(series["D"], "D", 0, intraday, limit=False)
        merged = {z["id"]: z for z in daily + intraday}
        for level_id, saved in self.preferences.items():
            if saved.get("symbol") == symbol:
                merged[level_id] = dict(saved)
        for z in merged.values():
            z["role"] = self.broken_roles.get(z["id"], z["role"])
            z["broken"] = z["id"] in self.broken_roles or z.get("broken", False)
        self._all_levels[symbol] = list(merged.values())
        self._select_zones(symbol)
        source = series["15min"] or series["D"]
        self.formations[symbol] = detect_formations(
            source, self.pattern_tolerance_pct, self.pattern_volume_multiple
        )

    def _select_zones(self, symbol):
        price = self.prices.get(symbol, {}).get("price", 0)
        zones = self._all_levels.get(symbol, [])
        above = sorted((z for z in zones if z["bottom"] > price),
                       key=lambda z: (-z["score"], z["id"]))[:3]
        below = sorted((z for z in zones if z["top"] < price),
                       key=lambda z: (-z["score"], z["id"]))[:3]
        fixed = [z for z in zones if z.get("manual") or z.get("pinned")]
        selected = {z["id"]: z for z in above + below + fixed}
        self.levels[symbol] = list(selected.values())

    def on_tick(self, tick):
        symbol = tick.get("symbol")
        if tick.get("kind", "cash") != "cash" or symbol not in self.universe:
            return
        if not tick.get("ltp") or not tick.get("fresh", True):
            if symbol in self.prices:
                self.prices[symbol]["fresh"] = False
            return
        self.prices[symbol] = {"price": float(tick["ltp"]), "bid": tick.get("bid"),
                               "ask": tick.get("ask"), "timestamp": tick.get("timestamp") or clock.now().isoformat(),
                               "fresh": True}
        self._select_zones(symbol)
        market = "MCX" if self.universe[symbol].cash_segment == "mcx_fo" else "NSE"
        if self.market_is_open(market):
            self._scan_alerts(symbol)
            self.last_scan = clock.now().isoformat()
            self.status = "live scan active"

    def any_market_open(self):
        markets = {"MCX" if ins.cash_segment == "mcx_fo" else "NSE" for ins in self.universe.values()}
        return any(self.market_is_open(market) for market in markets)

    @staticmethod
    def market_is_open(market="NSE", now=None):
        now = now or clock.now()
        holidays = set(filter(None, os.getenv(f"{market.upper()}_HOLIDAYS", "").split(",")))
        if now.weekday() >= 5 or now.date().isoformat() in holidays:
            return False
        if market.upper() == "MCX":
            start = time.fromisoformat(os.getenv("MCX_OPEN_TIME", "09:00"))
            end = time.fromisoformat(os.getenv("MCX_CLOSE_TIME", "23:30"))
            return start <= now.time() <= end if start <= end else now.time() >= start or now.time() <= end
        return time(9, 15) <= now.time() < time(15, 30)

    def add_bar(self, symbol, timeframe, bar):
        if timeframe not in ("D", "15min"):
            raise ValueError("timeframe must be D or 15min")
        bars = self.bars.setdefault(symbol, {"D": [], "15min": []})[timeframe]
        bars.append(dict(bar))
        del bars[:-3000]
        self.rebuild(symbol)
        self._evaluate_outcomes(symbol, bar)
        self._save()

    def ingest_5min(self, symbol, bar):
        """Build Scanner's 15-minute and daily bars from Paper Desk's finished 5-minute bars."""
        try:
            stamp = datetime.fromisoformat(bar["time"].replace("Z", "+00:00"))
        except (KeyError, ValueError):
            return
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=clock.IST)
        date_key = stamp.date().isoformat()
        group_min = (stamp.minute // 15) * 15
        group_time = stamp.replace(minute=group_min, second=0, microsecond=0).isoformat()
        old15 = self._partial_15.get(symbol)
        if old15 and old15["time"] != group_time:
            self.add_bar(symbol, "15min", old15)
            self._partial_15.pop(symbol, None)
            old15 = None
        if old15 is None:
            self._partial_15[symbol] = {"time": group_time, "date": date_key, "open": bar["open"],
                "high": bar["high"], "low": bar["low"], "close": bar["close"], "volume": bar["volume"]}
        else:
            old15["high"] = max(old15["high"], bar["high"])
            old15["low"] = min(old15["low"], bar["low"])
            old15["close"] = bar["close"]
            old15["volume"] += bar["volume"]
        day = self._partial_daily.get(symbol)
        if day and day["date"] != date_key:
            self.add_bar(symbol, "D", day)
            self._partial_daily.pop(symbol, None)
            day = None
        if day is None:
            self._partial_daily[symbol] = {"time": date_key, "date": date_key, "open": bar["open"],
                "high": bar["high"], "low": bar["low"], "close": bar["close"], "volume": bar["volume"]}
        else:
            day["high"] = max(day["high"], bar["high"])
            day["low"] = min(day["low"], bar["low"])
            day["close"] = bar["close"]
            day["volume"] += bar["volume"]

    def finish_session(self, session_date):
        for symbol, bar in list(self._partial_15.items()):
            if bar["date"] == session_date:
                self.add_bar(symbol, "15min", bar)
                self._partial_15.pop(symbol, None)
        for symbol, bar in list(self._partial_daily.items()):
            if bar["date"] == session_date:
                self.add_bar(symbol, "D", bar)
                self._partial_daily.pop(symbol, None)

    def check_feed(self, last_update, market_open):
        now = clock.now()
        if not market_open:
            self._feed_missing_since = None
            self._feed_down_alerted = False
            self.status = "market closed; levels prepared for next session"
            return
        age = None if last_update is None else time_module.monotonic() - last_update
        stale = age is None or age > 120
        if age is None or age > 60:
            for quote in self.prices.values():
                quote["fresh"] = False
        if not stale:
            if self._feed_down_alerted:
                self.alerts.append({"id": hashlib.sha1(f"feed-returned|{now}".encode()).hexdigest()[:14],
                                    "symbol": "FEED", "type": "feed_returned", "price": None,
                                    "bottom": None, "top": None, "timeframe": "market",
                                    "timestamp": now.isoformat(), "state": "info"})
                self._save()
            self._feed_missing_since = None
            self._feed_down_alerted = False
            return
        if self._feed_missing_since is None:
            self._feed_missing_since = now
        self.status = "feed stale; no new alerts will be sent"
        if not self._feed_down_alerted and (now - self._feed_missing_since).total_seconds() >= 120:
            self.alerts.append({"id": hashlib.sha1(f"feed-down|{now.date()}".encode()).hexdigest()[:14],
                                "symbol": "FEED", "type": "feed_down", "price": None,
                                "bottom": None, "top": None, "timeframe": "market",
                                "timestamp": now.isoformat(), "state": "warning"})
            self._feed_down_alerted = True
            self._save()

    def _scan_alerts(self, symbol):
        q = self.prices[symbol]
        px = q["price"]
        previous_px = self.previous_prices.get(symbol, px)
        for z in self.levels.get(symbol, []):
            bars = self.bars[symbol][z["timeframe"]]
            volatility = atr(bars)
            if not volatility or z["score"] < 60 or z["hidden"]:
                continue
            distance = min(abs(px - z["bottom"]), abs(px - z["top"]))
            types = []
            if distance <= 0.3 * volatility:
                types.append("approaching")
            if bars:
                last = bars[-1]
                original_role = z["role"]
                reversed_back = z.get("broken") and (
                    original_role == "support" and last["close"] < z["bottom"] or
                    original_role == "resistance" and last["close"] > z["top"]
                )
                if reversed_back:
                    self.levels[symbol] = [level for level in self.levels[symbol] if level["id"] != z["id"]]
                    self.broken_roles.pop(z["id"], None)
                    continue
                beyond = not z.get("broken") and (
                    original_role == "resistance" and last["close"] > z["top"] + 0.25 * volatility or
                    original_role == "support" and last["close"] < z["bottom"] - 0.25 * volatility
                )
                if beyond:
                    types.append("broken")
                    z["role"] = "support" if original_role == "resistance" else "resistance"
                    self.broken_roles[z["id"]] = z["role"]
                    z["broken"] = True
            expected = ((1 if original_role == "resistance" else -1) if "broken" in types
                        else (-1 if original_role == "resistance" else 1))
            if z["bottom"] <= px <= z["top"]:
                is_retest = z.get("broken") and previous_px < z["bottom"] if original_role == "support" else \
                    z.get("broken") and previous_px > z["top"]
                types.append("broken_retested" if is_retest else "touched")
            for kind in types:
                self._emit(symbol, kind, z, px, z["timeframe"], expected)
        for pattern in self.formations.get(symbol, []):
            if pattern["state"] in ("forming", "confirmed"):
                expected = 1 if pattern["type"] in ("double_bottom", "ascending_triangle", "bull_flag",
                                                    "inverse_head_and_shoulders") else -1
                self._emit(symbol, "formation_" + pattern["state"], pattern, px, "15min", expected)
        self.previous_prices[symbol] = px

    def _emit(self, symbol, kind, level, price, timeframe, direction):
        key = f'{symbol}|{level["id"]}|{kind}'
        volatility = atr(self.bars[symbol].get(timeframe, [])) or 0
        previous = self.alert_state.get(key)
        if previous and volatility and abs(price - previous["price"]) < volatility:
            return
        now = clock.now()
        day = now.date().isoformat()
        if symbol in self.muted or self.snoozed.get(symbol, "") > now.isoformat():
            return
        alert = {"id": hashlib.sha1(f"{key}|{now.isoformat()}".encode()).hexdigest()[:14],
                 "symbol": symbol, "type": kind, "level_id": level["id"], "price": round(price, 2),
                 "bottom": level.get("bottom", level.get("trigger")), "top": level.get("top", level.get("trigger")),
                 "timeframe": timeframe, "score": level.get("score", 0), "touches": level.get("touches", 0),
                 "timestamp": now.isoformat(), "direction": direction, "state": "pending",
                 "atr": volatility, "bar_index": len(self.bars[symbol].get(timeframe, [])) - 1}
        self.alerts.append(alert)
        self.alert_state[key] = {"price": price, "timestamp": alert["timestamp"]}
        self._alerts_today[day] = self._alerts_today.get(day, 0) + 1
        self._save()
        topic = os.getenv("NTFY_TOPIC", "").strip()
        minute = now.strftime("%Y-%m-%dT%H:%M")
        if topic and os.getenv("NTFY_ENABLED", "0") == "1" and not self._quiet_hours(now):
            if self._phone_minute and minute != self._phone_minute:
                self.flush_phone_alerts()
            self._phone_minute = minute
            self._pending_phone.append(alert)

    @staticmethod
    def _quiet_hours(now):
        quiet = os.getenv("NTFY_QUIET_HOURS", "22:00-07:00")
        try:
            start, end = [time.fromisoformat(x) for x in quiet.split("-", 1)]
        except ValueError:
            return False
        return now.time() >= start or now.time() < end if start > end else start <= now.time() < end

    def _send_ntfy(self, topic, alert):
        import urllib.request
        items = alert if isinstance(alert, list) else [alert]
        text = "\n".join(
            f'{item["symbol"]} price {item["price"]:.2f}; {item["type"]} level '
            f'{item["bottom"]}-{item["top"]} ({item["score"]}, {item["touches"]} touches), '
            f'{item["timeframe"]}.'
            for item in items
        )
        req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=text.encode(),
                                     headers={"Title": "Scanner alert", "Content-Type": "text/plain"})
        with urllib.request.urlopen(req, timeout=4):
            pass

    def flush_phone_alerts(self):
        if not self._pending_phone:
            return
        now = clock.now()
        if self._phone_minute == now.strftime("%Y-%m-%dT%H:%M"):
            return
        topic = os.getenv("NTFY_TOPIC", "").strip()
        day = now.date().isoformat()
        remaining = max(0, 15 - self._phone_count_by_day.get(day, 0))
        batch, self._pending_phone = self._pending_phone[:remaining], []
        self._phone_minute = None
        if batch and topic and not self._quiet_hours(now):
            try:
                self._send_ntfy(topic, batch)
                self._phone_count_by_day[day] = self._phone_count_by_day.get(day, 0) + len(batch)
                self._save()
            except Exception as exc:
                self.status = f"ntfy unavailable ({type(exc).__name__})"

    def _evaluate_outcomes(self, symbol, bar):
        changed = False
        for alert in self.alerts:
            if alert["symbol"] != symbol or alert["state"] != "pending" or alert["timeframe"] not in ("D", "15min"):
                continue
            bars = self.bars[symbol][alert["timeframe"]]
            start = alert.get("bar_index", len(bars) - 1) + 1
            end = min(len(bars), start + 10)
            if len(bars) <= start:
                continue
            volatility = alert.get("atr")
            if not volatility:
                continue
            target = alert["price"] + volatility * alert["direction"]
            adverse = alert["price"] - volatility * alert["direction"]
            result = None
            for future_bar in bars[start:end]:
                good = future_bar["high"] >= target if target > alert["price"] else future_bar["low"] <= target
                bad = future_bar["high"] >= adverse if adverse > alert["price"] else future_bar["low"] <= adverse
                if good and bad:
                    result = "loss"
                    break
                if good:
                    result = "hit"
                    break
                if bad:
                    result = "loss"
                    break
            if result:
                alert["state"] = result
                self.outcomes.append({"alert_id": alert["id"], "symbol": symbol, "type": alert["type"],
                                      "result": result})
                changed = True
            elif len(bars) >= start + 10:
                alert["state"] = "expired"
                changed = True
        if changed:
            self._save()

    def set_preferences(self, symbol, action, value):
        if symbol not in self.universe:
            raise ValueError("unknown symbol")
        if action == "mute":
            (self.muted.add if value else self.muted.discard)(symbol)
        elif action == "snooze":
            duration = timedelta(milliseconds=float(value)) if isinstance(value, (int, float)) else value
            self.snoozed[symbol] = (clock.now() + duration).isoformat()
        elif action == "pin" or action == "hide":
            level = next((z for z in self.levels.get(symbol, []) if z["id"] == value), None)
            if not level:
                raise ValueError("unknown level")
            level["pinned" if action == "pin" else "hidden"] = True
            self.preferences[level["id"]] = dict(level)
        elif action == "add":
            bottom, top = float(value["bottom"]), float(value["top"])
            if bottom <= 0 or top < bottom:
                raise ValueError("manual level requires positive bottom <= top")
            manual_id = "manual-" + hashlib.sha1(f"{symbol}|{bottom}|{top}".encode()).hexdigest()[:12]
            self.preferences[manual_id] = {"id": manual_id, "symbol": symbol, "bottom": bottom, "top": top,
                "timeframe": value.get("timeframe", "D"), "role": value.get("role", "manual"), "score": 100,
                "touches": 0, "manual": True, "pinned": True, "hidden": False}
        else:
            raise ValueError("unsupported preference action")
        self._save()

    def scorecard(self):
        result = {}
        for kind in ("approaching", "touched", "broken", "broken_retested",
                     "formation_forming", "formation_confirmed"):
            rows = [o for o in self.outcomes + self.historical_outcomes if o["type"] == kind]
            random_hits = self._random_hits(kind, len(rows))
            result[kind] = {"sample": len(rows), "hit_rate": round(100 * sum(x["result"] == "hit" for x in rows) / len(rows), 1)
                            if len(rows) >= 30 else None, "label": "too few to judge" if len(rows) < 30 else None,
                            "random_sample": len(random_hits),
                            "random_hit_rate": round(100 * sum(x == "hit" for x in random_hits) / len(random_hits), 1)
                            if len(random_hits) >= 30 else None}
        return result

    def _random_hits(self, kind, sample_size):
        if not sample_size:
            return []
        candidates = []
        for symbol, series in self.bars.items():
            for timeframe, bars in series.items():
                for i in range(15, len(bars) - 10):
                    volatility = atr(bars[:i + 1])
                    if volatility:
                        key = hashlib.sha1(f"{kind}|{symbol}|{timeframe}|{i}".encode()).hexdigest()
                        candidates.append((key, symbol, bars, i, volatility))
        candidates.sort()
        results = []
        for key, symbol, bars, i, volatility in candidates[:sample_size]:
            price = bars[i]["close"]
            direction = 1 if int(key[-1], 16) % 2 else -1
            target, adverse = price + direction * volatility, price - direction * volatility
            for future in bars[i + 1:i + 11]:
                good = future["high"] >= target if direction > 0 else future["low"] <= target
                bad = future["low"] <= adverse if direction > 0 else future["high"] >= adverse
                if good and bad or bad:
                    results.append("loss")
                    break
                if good:
                    results.append("hit")
                    break
        return results

    def snapshot(self):
        rows = []
        references = {}
        for symbol, quote in self.prices.items():
            levels = [z for z in self.levels.get(symbol, []) if not z["hidden"]]
            daily = self.bars.get(symbol, {}).get("D", [])
            references[symbol] = {}
            if len(daily) >= 2:
                previous = daily[-2]
                references[symbol].update({"previous_high": previous["high"], "previous_low": previous["low"],
                                           "previous_close": previous["close"]})
            if len(daily) >= 252:
                references[symbol].update({"52w_high": max(b["high"] for b in daily[-252:]),
                                           "52w_low": min(b["low"] for b in daily[-252:])})
            px = quote["price"]
            nearest = min(levels, key=lambda z: min(abs(px - z["bottom"]), abs(px - z["top"]))) if levels else None
            vol = atr(self.bars[symbol]["15min"]) or atr(self.bars[symbol]["D"])
            dist = min(abs(px - nearest["bottom"]), abs(px - nearest["top"])) if nearest else None
            rows.append({"symbol": symbol, "price": px, "nearest": nearest,
                         "market": "MCX" if self.universe[symbol].cash_segment == "mcx_fo" else "NSE",
                         "distance_pct": round(dist / px * 100, 3) if dist is not None and px else None,
                         "distance_atr": round(dist / vol, 2) if dist is not None and vol else None,
                         "formation": (self.formations.get(symbol) or [{}])[0].get("type"),
                         "fresh": quote["fresh"]})
        rows.sort(key=lambda r: r["distance_atr"] if r["distance_atr"] is not None else math.inf)
        return {"rows": rows, "alerts": self.alerts[-200:], "scorecard": self.scorecard(),
                "last_scan": self.last_scan, "updating": sum(q["fresh"] for q in self.prices.values()),
                "status": self.status, "levels": self.levels, "formations": self.formations,
                "bars": {s: values["15min"][-100:] for s, values in self.bars.items()},
                "warnings": self.warnings, "references": references,
                "muted": sorted(self.muted)}
