"""FastAPI server: runs the feed, keeps market state, pushes snapshots to browsers over a websocket.

    FEED_MODE=mock  uvicorn app:app --port 8000     # demo data, no credentials
    FEED_MODE=kotak uvicorn app:app --port 8000     # live Kotak Neo feed
Orders: TRADING_MODE=paper (default) simulates fills; TRADING_MODE=live sends real orders.
Keep the server on 127.0.0.1 (uvicorn's default) -- never expose order endpoints publicly.
"""
import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import clock
from analytics import MarketState
from feed import KotakFeed, MockFeed
from daily import load_history, synth_history
from signals import SignalEngine
from swing import SwingEngine
from trading import OrderDesk
from universe import Instrument, load_universe
from buy_checks import BuyChecks
from paper_desk import PaperDesk
from plan import Plan
from daily_goal import DailyGoal, HOLD
from scanner import ScannerEngine
from swing_compare import LongHistory
from index_timing import IndexHistory

load_dotenv()
BASE = Path(__file__).parent
MODE = os.getenv("FEED_MODE", "mock").lower()
# mock mode replays a simulated trading day (09:15 -> 15:30) at MOCK_TIME_SCALE x speed
clock.configure(sim=(MODE == "mock" and float(os.getenv("MOCK_TIME_SCALE", "20")) > 0),
                scale=float(os.getenv("MOCK_TIME_SCALE", "20")))
PUSH_INTERVAL = float(os.getenv("PUSH_INTERVAL", "1"))

universe = load_universe(BASE / "data/universe.csv", BASE / "data/prevday.csv")
scanner_universe = list(universe)
scan_watch_warnings = []
for label, variable, symbol in (
    ("Nifty 50", "SCANNER_NIFTY50_TOKEN", "NIFTY50"),
    ("Bank Nifty", "SCANNER_BANKNIFTY_TOKEN", "BANKNIFTY"),
):
    token = os.getenv(variable, "").strip()
    if token:
        scanner_universe.append(Instrument(symbol, "Index", cash_token=token))
    else:
        scan_watch_warnings.append(f"{label} index token is not configured")
if os.getenv("SCANNER_MCX_ENABLED", "0") == "1":
    mcx_symbol = os.getenv("SCANNER_MCX_SYMBOL", "").strip().upper()
    if mcx_symbol:
        scanner_universe.append(Instrument(mcx_symbol, "MCX", cash_segment="mcx_fo"))
    else:
        scan_watch_warnings.append("MCX enabled but SCANNER_MCX_SYMBOL is missing")
state = MarketState(universe)
state.mode = MODE
clients: set[WebSocket] = set()


def _client_provider():
    from neo_session import get_client
    return get_client()


desk = OrderDesk(state, universe, BASE, client_provider=_client_provider)
engine = SignalEngine(desk, BASE)
# Mock prices aren't real, so mock mode doesn't ask NSE about results or surveillance.
buy_checks = BuyChecks([i.symbol for i in universe], BASE, live=MODE == "kotak")
paper = PaperDesk(universe, BASE, state, buy_checks)
# Mock prices are made up, so mock mode keeps its own plan and test files.
plan = Plan(BASE, "plan.json" if MODE == "kotak" else "plan_mock.json")
daily_goal = DailyGoal(BASE, clock.now().date(), "daily_goal.json" if MODE == "kotak" else "daily_goal_mock.json",
                       start_now=MODE != "kotak")
long_history = LongHistory(BASE)
index_history = IndexHistory(BASE)
scanner = ScannerEngine(scanner_universe, BASE)
scanner.warnings = scan_watch_warnings
paper.set_resistance_zones({
    symbol: [z for z in zones if z["role"] == "resistance" and not z["hidden"]]
    for symbol, zones in scanner.levels.items()
})

# daily candles for swing: real files from tools/build_daily.py, or synthetic history in mock mode
mock_feed = MockFeed(universe) if MODE != "kotak" else None
history = load_history(BASE / "data/daily", [i.symbol for i in universe])
if not history and mock_feed:
    today = clock.now().date()
    history = {i.symbol: synth_history(i, today, seed=n) for n, i in enumerate(universe)}
    for i in universe:                       # keep the intraday feed consistent with the synthetic history
        mock_feed.px[i.symbol] = mock_feed.fpx[i.symbol] = i.prev_close
swing = SwingEngine(desk, state, history)
for symbol, bars in history.items():
    paper.set_history(symbol, "D", bars, refresh=False)
    scanner.set_history(symbol, "D", bars)
    scanner.set_history(symbol, "15min", [])
paper.refresh_replay()

history_status = "historical candles not loaded"
HISTORY_SPACING = float(os.getenv("HISTORY_CALL_SPACING_SEC", "1.0"))   # seconds between history requests
history_ready = MODE != "kotak"         # replays wait for this, so they never run on half the stocks
last_market_update = None
scanner_ingested = {s: len(bars) for s, bars in paper.bars.items()}
last_finished_session = None


def index_price():
    """NIFTYBEES's newest price and its date: live, else the last finished candle, else the official fund value."""
    quote = paper.prices.get(HOLD)
    if quote:
        return quote["price"], quote["date"]
    for bars in (paper.bars.get(HOLD), paper.daily_bars.get(HOLD), index_history.bars):
        if bars:
            return bars[-1]["close"], bars[-1]["date"]
    return None, None


def plan_summary():
    return plan.summary(clock.now().date(), *index_price())


def full_snapshot() -> dict:
    snap = state.snapshot()
    snap["trading"] = desk.summary()
    snap["signals"] = engine.evaluate(snap)
    snap["swing"] = swing.evaluate(snap)
    snap["paper_desk"] = paper.summary()
    snap["plan"] = plan_summary()
    snap["daily_goal"] = daily_goal.summary(paper, clock.now())
    snap["scanner"] = scanner.snapshot()
    snap["history_status"] = history_status
    return snap
if desk.lim.mode == "live" and MODE != "kotak":
    raise SystemExit("TRADING_MODE=live requires FEED_MODE=kotak (orders must be priced off the live feed)")


async def run_feed():
    global last_market_update
    backoff = 5
    while True:
        feed = KotakFeed(scanner_universe) if MODE == "kotak" else mock_feed
        try:
            state.status = "connecting"
            seed_count = 0
            async for tick in feed.stream():
                state.status = "live"
                backoff = 5
                state.on_tick(tick)
                if tick.get("seed"):
                    seed_count += 1
                    if seed_count % 100 == 0:
                        await asyncio.sleep(0)
                    continue
                if tick.get("kind") == "cash" and tick.get("fresh"):
                    last_market_update = time.monotonic()
                before = scanner_ingested.get(tick.get("symbol"), 0)
                paper.on_tick(tick)
                scanner.on_tick(tick)
                bars = paper.bars.get(tick.get("symbol"), [])
                for bar in bars[before:]:
                    scanner.ingest_5min(tick["symbol"], bar)
                scanner_ingested[tick["symbol"]] = len(bars)
                paper.set_resistance_zones({
                    symbol: [z for z in zones if z["role"] == "resistance" and not z["hidden"]]
                    for symbol, zones in scanner.levels.items()
                })
        except asyncio.CancelledError:
            raise
        except Exception as e:  # reconnect; never include broker response data in logs
            message = "login needed" if "login needed" in str(e).lower() else f"connection error ({type(e).__name__})"
            state.status = message
            scanner.status = message
            print("[feed]", message)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 120)


def _candle_rows(response):
    rows = response.get("data", []) if isinstance(response, dict) else []
    if isinstance(rows, dict):
        rows = rows.get("candles", rows.get("data", []))
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        out.append({"time": str(row[0]), "date": str(row[0])[:10],
                    "open": float(row[1]), "high": float(row[2]), "low": float(row[3]),
                    "close": float(row[4]), "volume": float(row[5]),
                    "oi": float(row[6]) if len(row) > 6 and row[6] not in (None, "") else 0})
    return out


def _candle_finished(bar, minutes):
    try:
        stamp = datetime.fromisoformat(bar["time"].replace("Z", "+00:00"))
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=clock.IST)
    return stamp + timedelta(minutes=minutes) <= clock.now()


def _to_15min(bars):
    grouped = {}
    for bar in bars:
        try:
            stamp = datetime.fromisoformat(bar["time"].replace("Z", "+00:00"))
        except ValueError:
            continue
        minute = (stamp.minute // 15) * 15
        key = stamp.replace(minute=minute, second=0, microsecond=0).isoformat()
        agg = grouped.get(key)
        if agg is None:
            grouped[key] = {"time": key, "date": key[:10], "open": bar["open"], "high": bar["high"],
                            "low": bar["low"], "close": bar["close"], "volume": bar["volume"]}
        else:
            agg["high"] = max(agg["high"], bar["high"])
            agg["low"] = min(agg["low"], bar["low"])
            agg["close"] = bar["close"]
            agg["volume"] += bar["volume"]
    return list(grouped.values())


def _history_start(end_date, interval):
    max_days = {"5min": 30, "D": 180}[interval]
    return end_date - timedelta(days=max_days - 1)


async def load_kotak_history():
    """Fetch the shared client’s candles slowly; retry rate limits without logging payloads."""
    global history_status, history_ready
    try:
        client = await asyncio.to_thread(_client_provider)
        now = clock.now().date()
        missed = set()
        for done, ins in enumerate(scanner_universe):
            history_status = f"Loading price history: {done} of {len(scanner_universe)} stocks."
            if not ins.cash_token and ins.cash_segment != "mcx_fo":
                continue
            segment = ins.cash_segment
            if not ins.cash_token:
                continue
            for interval in ("5min", "D"):
                for attempt in range(6):
                    try:
                        result = await asyncio.to_thread(
                            client.historical_data, f"{segment}|{ins.cash_token}", interval,
                            _history_start(now, interval).isoformat(), now.isoformat()
                        )
                        if isinstance(result, dict) and "rate limit" in json.dumps(result).lower():
                            raise RuntimeError("rate limit")
                        rows = _candle_rows(result)
                        if interval == "5min":
                            rows = [b for b in rows if _candle_finished(b, 5)]
                            if ins.symbol in paper.bars:
                                paper.set_history(ins.symbol, interval, rows, refresh=False)
                            scanner.set_history(ins.symbol, "15min", _to_15min(rows))
                            if ins.symbol in paper.bars:
                                scanner_ingested[ins.symbol] = len(paper.bars[ins.symbol])
                        else:
                            rows = [b for b in rows if _candle_finished(b, 24 * 60)]
                            if ins.symbol in paper.daily_bars:
                                paper.set_history(ins.symbol, "D", rows, refresh=False)
                            scanner.set_history(ins.symbol, "D", rows)
                            if ins.symbol in history:
                                history[ins.symbol] = rows
                                swing.history[ins.symbol] = rows
                        break
                    except Exception as exc:
                        rate_limited = "rate" in str(exc).lower() or "limit" in str(exc).lower()
                        if not rate_limited or attempt == 5:
                            missed.add(ins.symbol)
                            break
                        await asyncio.sleep(HISTORY_SPACING * 3 * (attempt + 1))
                await asyncio.sleep(HISTORY_SPACING)
        history_ready = True
        await asyncio.to_thread(paper.refresh_replay)
        history_status = f"price history missing for {', '.join(sorted(missed))}" if missed else "historical candles loaded"
        if missed:
            print("[history]", history_status)
        await load_older_history(client)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        history_status = "history unavailable; login needed" if "login needed" in str(exc).lower() else \
            f"history unavailable ({type(exc).__name__})"


async def daily_block(client, ins, end):
    """One 180-day block of daily bars ending at `end`. None if Kotak never gave a proper answer."""
    for attempt in range(6):
        try:
            reply = await asyncio.to_thread(client.historical_data, f"{ins.cash_segment}|{ins.cash_token}", "D",
                                            _history_start(end, "D").isoformat(), end.isoformat())
            rows = [b for b in _candle_rows(reply) if _candle_finished(b, 24 * 60)]
            if rows or (isinstance(reply, dict) and "data" in reply):
                return rows
        except Exception as exc:
            print("[history]", ins.symbol, type(exc).__name__)
        await asyncio.sleep(HISTORY_SPACING * 3 * (attempt + 1))    # Kotak answers 429 when asked too quickly
    return None


async def load_index_history():
    """NIFTYBEES's official daily value since the fund's early years, for the monthly test."""
    if index_history.due():
        ok = await asyncio.to_thread(index_history.refresh)
        print(f"[history] NIFTYBEES: {len(index_history.bars)} days loaded" if ok else f"[history] NIFTYBEES: {index_history.error}")
    paper.index_bars, paper.index_problem = index_history.bars, index_history.error
    await asyncio.to_thread(paper.refresh_timing)


async def load_older_history(client):
    """Fetch daily bars older than Kotak's 180-day limit, in blocks, for the NIFTYBEES comparison."""
    paper.old_bars = long_history.bars
    await asyncio.to_thread(paper.refresh_compare)
    changed, failed = False, []
    for ins in universe:
        if not ins.cash_token or not long_history.due(ins.symbol):
            continue
        found, end, rows = [], _history_start(clock.now().date(), "D") - timedelta(days=1), []
        for _ in range(long_history.blocks):
            rows = await daily_block(client, ins, end)
            await asyncio.sleep(HISTORY_SPACING)
            if not rows:
                break                           # nothing older, or no answer
            found += rows
            end = _history_start(end, "D") - timedelta(days=1)
        if rows is None:
            failed.append(ins.symbol)           # not saved, so the next start tries again
        else:
            long_history.put(ins.symbol, found)
            changed = True
    if changed:
        await asyncio.to_thread(long_history.save)
        paper.old_bars = long_history.bars
        await asyncio.to_thread(paper.refresh_compare)
    print("[history] older daily prices ready" + (f"; no answer for {', '.join(failed)}" if failed else ""))
    await load_index_history()


async def broadcast():
    global last_finished_session
    while True:
        await asyncio.sleep(PUSH_INTERVAL)
        desk.mark()
        scanner.check_feed(last_market_update, scanner.any_market_open())
        now = clock.now()
        if now.weekday() < 5 and clock.hm(now) >= 15 * 60 + 30 \
                and last_finished_session != now.date().isoformat():
            paper.finish_session(now.date().isoformat(), replay=False)
            if history_ready:
                asyncio.create_task(asyncio.to_thread(paper.refresh_replay))
                asyncio.create_task(asyncio.to_thread(paper.refresh_compare))
                asyncio.create_task(asyncio.to_thread(paper.refresh_timing))
            for symbol, bars in paper.bars.items():
                for bar in bars[scanner_ingested.get(symbol, 0):]:
                    scanner.ingest_5min(symbol, bar)
                scanner_ingested[symbol] = len(bars)
            scanner.finish_session(now.date().isoformat())
            last_finished_session = now.date().isoformat()
        if last_market_update is None or time.monotonic() - last_market_update > 60:
            paper.mark_stale()
        else:
            paper.mark_stale(older_than=60 * (clock._scale if clock.is_sim() else 1))
        daily_goal.watch(paper, now)
        scanner.flush_phone_alerts()
        snap = full_snapshot()        # always evaluate, so the signal journal keeps scoring
        if not clients:
            continue
        msg = json.dumps(snap)
        for ws in list(clients):
            try:
                await ws.send_text(msg)
            except Exception:
                clients.discard(ws)


async def refresh_buy_checks():
    """Every 6 hours, or every 30 minutes until NSE answers."""
    while True:
        try:
            ok = await asyncio.to_thread(buy_checks.refresh)
        except Exception as exc:
            ok = False
            print("[checks]", type(exc).__name__)
        for name, problem in buy_checks.errors.items():
            print(f"[checks] {name}: {problem}")
        await asyncio.sleep(6 * 3600 if ok else 1800)


@asynccontextmanager
async def lifespan(_app):
    tasks = [asyncio.create_task(run_feed()), asyncio.create_task(broadcast())]
    if MODE == "kotak":
        tasks.append(asyncio.create_task(load_kotak_history()))
        tasks.append(asyncio.create_task(refresh_buy_checks()))
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def always_check_for_updates(request: Request, call_next):
    """Browsers may keep a copy of the page and scripts, but must ask whether it's still current."""
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


@app.get("/")
async def index():
    return FileResponse(BASE / "static/index.html")


@app.get("/api/snapshot")
async def snapshot():
    return JSONResponse(full_snapshot())


# ---------------------------------------------------------------- orders -------
def _auth(token: str | None):
    """Order endpoints need ORDER_API_TOKEN when it is set (always set it for live mode)."""
    want = os.getenv("ORDER_API_TOKEN")
    if want and token != want:
        raise HTTPException(401, "bad or missing X-Order-Token")


def _same_origin(request: Request):
    origin = request.headers.get("origin")
    fetch_site = request.headers.get("sec-fetch-site")
    if request.url.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise HTTPException(403, "POST routes require localhost")
    if fetch_site == "cross-site":
        raise HTTPException(403, "cross-site requests are not allowed")
    if origin:
        parsed = urlsplit(origin)
        if (parsed.scheme != request.url.scheme or parsed.netloc != request.url.netloc
                or parsed.path not in ("", "/") or parsed.username or parsed.password):
            raise HTTPException(403, "cross-origin requests are not allowed")
    elif fetch_site != "same-origin":
        raise HTTPException(403, "same-origin metadata is required")


@app.post("/api/paper/pause")
async def paper_pause(req: dict, request: Request):
    _same_origin(request)
    paper.toggle_pause(req.get("paused", True))
    return paper.summary()


@app.post("/api/paper/close-all")
async def paper_close_all(request: Request):
    _same_origin(request)
    return paper.close_all()


@app.post("/api/paper/algo")
async def paper_algo(req: dict, request: Request):
    _same_origin(request)
    try:
        paper.set_algo(str(req.get("name", "")), req.get("enabled") is True)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"algos": paper.algos}


@app.post("/api/paper/filter")
async def paper_filter(req: dict, request: Request):
    _same_origin(request)
    paper.filter_enabled = bool(req.get("enabled"))
    paper._save()
    return {"enabled": paper.filter_enabled}


@app.post("/api/plan/{action}")
async def plan_action(action: str, req: dict, request: Request):
    """Keeps the plan's record. It never places an order."""
    _same_origin(request)
    today, price = clock.now().date(), index_price()[0]
    try:
        if action == "settings":
            plan.configure(req)
        elif action == "add":
            plan.add(req.get("amount"), today, price)
        elif action == "move":
            plan.move(today, price)
        elif action == "undo":
            plan.undo()
        else:
            raise HTTPException(404, "unknown plan action")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return plan_summary()


@app.post("/api/scanner/preferences")
async def scanner_preferences(req: dict, request: Request):
    _same_origin(request)
    try:
        scanner.set_preferences(str(req.get("symbol", "")).upper(), str(req.get("action", "")),
                                req.get("value", False))
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return scanner.snapshot()


@app.post("/api/orders/estimate")
async def order_estimate(req: dict, request: Request):
    _same_origin(request)
    return desk.estimate(req)   # read-only: no ticket, no auth needed


@app.post("/api/orders/preview")
async def order_preview(req: dict, request: Request, x_order_token: str | None = Header(None)):
    _same_origin(request)
    _auth(x_order_token)
    return await asyncio.to_thread(desk.preview, req)


@app.post("/api/orders/confirm")
async def order_confirm(req: dict, request: Request, x_order_token: str | None = Header(None)):
    _same_origin(request)
    _auth(x_order_token)
    # place_order is a blocking HTTP call -> keep it off the event loop
    return await asyncio.to_thread(desk.confirm, str(req.get("ticket", "")))


@app.post("/api/orders/cancel")
async def order_cancel(req: dict, request: Request, x_order_token: str | None = Header(None)):
    _same_origin(request)
    _auth(x_order_token)
    return desk.cancel(str(req.get("id", "")))


@app.post("/api/positions/stop")
async def move_stop(req: dict, request: Request, x_order_token: str | None = Header(None)):
    """Raise / trail a position's stop (paper: enforced by the simulated GTT; live: update your GTT in Neo)."""
    _same_origin(request)
    _auth(x_order_token)
    return desk.update_stop(str(req.get("symbol", "")).upper(), str(req.get("product", "CNC")).upper(),
                            req.get("stop", 0))


@app.post("/api/kill")
async def kill(req: dict, request: Request, x_order_token: str | None = Header(None)):
    _same_origin(request)
    _auth(x_order_token)
    desk.set_killed(bool(req.get("on", True)))
    return {"killed": desk.killed}


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    clients.add(ws)
    try:
        await ws.send_text(json.dumps(full_snapshot()))
        while True:
            await ws.receive_text()  # keepalive; client doesn't send anything meaningful
    except WebSocketDisconnect:
        pass
    finally:
        clients.discard(ws)
