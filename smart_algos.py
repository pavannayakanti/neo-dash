"""Smart layer for the Paper Desk: decides when the ten rules may buy, how much, and how to exit.

  mood   Market mood. Counts how many watched stocks are up on the day and lets only suitable rules buy.
  stops  Adaptive stop. Sets stop and target from how much the stock normally moves, and sizes the trade to match.
  trail  Trailing stop. Once a trade has gained what it risked, the stop moves up to cover costs, then follows the price.
  bench  Rule bench. Stops a rule from buying while its 30-day replay loses money after charges.

Every threshold here is a starting assumption, not something fitted to results. No broker code in this file.
"""
from collections import defaultdict

ALGOS = {
    "mood": ("Market mood", True),
    "stops": ("Adaptive stop and size", True),
    "trail": ("Trailing stop", True),
    "bench": ("Rule bench", False),
}
SHORT = {"L1": "Range break", "L2": "VWAP dip", "L3": "New high", "L4": "Avg cross", "L5": "Bounce",
         "R1": "20-day high", "R2": "Trend dip", "R3": "Oversold", "R4": "Day cross", "R5": "Quiet break"}
RISING, MIXED, FALLING, UNKNOWN = "Rising", "Mixed", "Falling", "Unknown"
ALLOWED = {
    RISING: set(SHORT),
    MIXED: {"L2", "L5", "R2", "R3"},            # dip-buying only: breakouts often fail in a sideways market
    FALLING: {"R3"},                            # only the rule built to buy a pullback in a longer uptrend
    UNKNOWN: set(SHORT),
}
MIN_STOCKS = 20                                 # fewer than this can't describe a market
BENCH_MIN_TRADES = 30
# product: (typical moves in a stop, smallest stop %, largest stop %)
STOP_RANGE = {"MIS": (2.0, 0.5, 1.5), "CNC": (2.0, 3.0, 8.0)}
REWARD = 2                                      # target distance / stop distance


def market_mood(changes):
    """Mood from each stock's % change since the previous close."""
    n, up = len(changes), sum(c > 0 for c in changes)
    if n < MIN_STOCKS:
        return {"mood": UNKNOWN, "up": up, "total": n}
    share = up / n
    return {"mood": RISING if share >= .6 else FALLING if share <= .35 else MIXED, "up": up, "total": n}


def typical_move_pct(bars, length=14):
    """Average true range of the last finished bars, as % of price. None if there isn't enough history."""
    recent = bars[-length - 1:]
    if len(recent) < length + 1 or not recent[-1]["close"]:
        return None
    total = sum(max(b["high"], a["close"]) - min(b["low"], a["close"]) for a, b in zip(recent, recent[1:]))
    return total / length / recent[-1]["close"] * 100


def adaptive_levels(product, bars):
    """(stop %, target %, typical move %) or None to use the fixed settings."""
    move = typical_move_pct(bars)
    if not move:
        return None
    times, low, high = STOP_RANGE[product]
    stop = min(high, max(low, times * move))
    return stop, stop * REWARD, move


def trailed_stop(entry, first_stop, stop, best, cost_per_share):
    """New stop after the price has reached `best`. It never moves down."""
    risk = entry - first_stop
    if risk <= 0 or best < entry + risk:
        return stop
    new = entry + min(cost_per_share, risk * .9)            # covers charges, but stays below the price
    if best >= entry + 1.5 * risk:
        new = max(new, best - risk)
    return max(stop, new)


def benched(stats):
    return stats.get("total", 0) >= BENCH_MIN_TRADES and stats.get("net", 0) < 0


def replay_moods(bars_by_symbol):
    """Mood at each bar's close, using only prices known by then. Keys are (date, HH:MM) or (date, '')."""
    changes = defaultdict(list)
    for bars in bars_by_symbol.values():
        previous = last = day = None
        for b in bars:
            if b["date"] != day:
                previous, day = last, b["date"]
            last = b["close"]
            if previous:
                changes[bar_key(b)].append((last / previous - 1) * 100)
    return {k: market_mood(v)["mood"] for k, v in changes.items()}


def bar_key(bar):
    stamp = str(bar.get("time", ""))
    return bar["date"], stamp[11:16] if len(stamp) > 10 else ""
