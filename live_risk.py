"""Fail-closed parsing and exposure accounting for read-only Kotak account reports."""
from dataclasses import dataclass
from datetime import datetime, timezone
import math


class LiveRiskUnavailable(RuntimeError):
    """Broker account data was missing, stale, or could not be reconciled safely."""


@dataclass(frozen=True)
class LiveAccountSnapshot:
    exposure: float
    pending_buy_value: float
    positions: dict[tuple[str, str, str], int]
    pending_sells: dict[tuple[str, str, str], int]
    as_of: str


_ERROR_KEYS = {"error", "errormessage", "fault"}
_TERMINAL_ORDERS = {
    "complete", "completed", "filled", "traded", "rejected", "cancelled",
    "canceled", "expired", "nottraded",
}
_PENDING_ORDERS = {
    "open", "pending", "triggerpending", "partiallyfilled", "partiallytraded",
    "validationpending", "putorderreqreceived", "amendpending", "cancelpending",
    "aftermarketorderreqreceived", "transit", "modified",
}


def _key(value):
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def _number(row, names, label, default=None):
    for name in names:
        if name in row and row[name] not in (None, ""):
            try:
                value = float(row[name])
            except (TypeError, ValueError):
                raise LiveRiskUnavailable(f"Kotak {label} report contains an invalid {name}") from None
            if not math.isfinite(value):
                raise LiveRiskUnavailable(f"Kotak {label} report contains an invalid {name}")
            return value
    if default is not None:
        return float(default)
    raise LiveRiskUnavailable(f"Kotak {label} report is missing a required quantity or price")


def _rows(response, label):
    if not isinstance(response, dict):
        raise LiveRiskUnavailable(f"Kotak {label} report was not an object")
    if any(_key(k) in _ERROR_KEYS and v for k, v in response.items()):
        raise LiveRiskUnavailable(f"Kotak {label} report returned an error")
    status = _key(response.get("stat") or response.get("status"))
    if status in {"error", "notok", "failed", "failure"}:
        raise LiveRiskUnavailable(f"Kotak {label} report returned an error")
    data = response.get("data")
    if isinstance(data, dict):
        names = {"positions": ("positions",), "holdings": ("holdings",),
                 "orders": ("orders", "orderBook")}[label]
        data = next((data[k] for k in names if isinstance(data.get(k), list)), None)
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise LiveRiskUnavailable(f"Kotak {label} report format is unrecognized")
    return data


def _instrument_maps(universe):
    by_token, by_name = {}, {}
    for instrument in universe:
        by_token[str(instrument.cash_token)] = (instrument.symbol, "cash")
        by_name[instrument.symbol.upper()] = (instrument.symbol, "cash")
        if instrument.fut_token:
            by_token[str(instrument.fut_token)] = (instrument.symbol, "fut")
        if instrument.fut_symbol:
            by_name[instrument.fut_symbol.upper()] = (instrument.symbol, "fut")
    by_token.pop("", None)
    return by_token, by_name


def _resolve(row, by_token, by_name, label):
    token = next((str(row[k]) for k in ("tok", "token", "exchangeIdentifier", "instrumentToken")
                  if row.get(k) not in (None, "")), "")
    hit = by_token.get(token)
    name = next((str(row[k]).strip().upper() for k in
                 ("trdSym", "tradingSymbol", "trading_symbol", "symbol", "sym")
                 if row.get(k) not in (None, "")), "")
    if not hit and name:
        hit = by_name.get(name) or by_name.get(name.removesuffix("-EQ"))
    if not hit:
        raise LiveRiskUnavailable(f"Kotak {label} report includes an instrument outside the configured universe")
    symbol, known_segment = hit
    raw_segment = _key(row.get("exSeg") or row.get("exchange_segment") or row.get("segment"))
    if raw_segment:
        if raw_segment.endswith("fo") or raw_segment in {"fut", "future"}:
            segment = "fut"
        elif raw_segment.endswith("cm") or raw_segment in {"cash", "equity"}:
            segment = "cash"
        else:
            raise LiveRiskUnavailable(f"Kotak {label} report has an unknown exchange segment")
        if segment != known_segment:
            raise LiveRiskUnavailable(f"Kotak {label} report symbol and segment do not match")
    else:
        segment = known_segment
    product = str(row.get("prod") or row.get("product") or
                  ("CNC" if label == "holdings" else "")).upper()
    if not product:
        raise LiveRiskUnavailable(f"Kotak {label} report is missing a product")
    return symbol, segment, product


def _position_quantity(row):
    if any(k in row and row[k] not in (None, "") for k in ("netQty", "netqty", "net_quantity")):
        return _integer(row, ("netQty", "netqty", "net_quantity"), "positions")
    fields = ("cfBuyQty", "cfSellQty", "flBuyQty", "flSellQty")
    if any(k in row for k in fields):
        return (_integer(row, ("cfBuyQty",), "positions", 0)
                - _integer(row, ("cfSellQty",), "positions", 0)
                + _integer(row, ("flBuyQty",), "positions", 0)
                - _integer(row, ("flSellQty",), "positions", 0))
    if any(k in row and row[k] not in (None, "") for k in ("quantity", "qty")):
        return _integer(row, ("quantity", "qty"), "positions")
    raise LiveRiskUnavailable("Kotak positions report is missing net quantity")


def _integer(row, names, label, default=None):
    value = _number(row, names, label, default)
    if not value.is_integer():
        raise LiveRiskUnavailable(f"Kotak {label} report contains a fractional share quantity")
    return int(value)


def _unsettled_quantity(row):
    total = 0
    for name, value in row.items():
        normalized = _key(name)
        if ("unsettled" in normalized
                or (normalized.startswith("t") and normalized.endswith("qty")
                    and any(ch.isdigit() for ch in normalized))
                or normalized in {"tplusoneqty", "tplustwoqty"}):
            if value in (None, ""):
                continue
            quantity = _integer({"quantity": value}, ("quantity",), "holdings")
            if quantity < 0:
                raise LiveRiskUnavailable("Kotak holdings report contains a negative unsettled quantity")
            total += quantity
    return total


def _status(row):
    value = next((row[k] for k in ("ordSt", "orderStatus", "order_status", "status")
                  if row.get(k) not in (None, "")), None)
    return _key(value) if value is not None else ""


def build_live_snapshot(positions_report, holdings_report, orders_report, universe, price_for):
    """Value all account positions and unfilled buy orders; reject unknown report shapes."""
    by_token, by_name = _instrument_maps(universe)
    position_rows = _rows(positions_report, "positions")
    holding_rows = _rows(holdings_report, "holdings")
    order_rows = _rows(orders_report, "orders")
    positions, carry_quantities, total_exposure = {}, {}, 0.0
    for row in position_rows:
        key = _resolve(row, by_token, by_name, "positions")
        quantity = _position_quantity(row)
        if not quantity:
            continue
        symbol, segment, _ = key
        price = price_for(symbol, segment)
        if price is None or not math.isfinite(price) or price <= 0:
            raise LiveRiskUnavailable(f"No fresh price to value Kotak position {symbol}")
        positions[key] = positions.get(key, 0) + quantity
        total_exposure += abs(quantity) * price
        if any(name in row for name in ("cfBuyQty", "cfSellQty")):
            carry = (_integer(row, ("cfBuyQty",), "positions", 0)
                     - _integer(row, ("cfSellQty",), "positions", 0))
            carry_quantities[(symbol, segment)] = carry_quantities.get((symbol, segment), 0) + carry

    for row in holding_rows:
        symbol, segment, _ = _resolve(row, by_token, by_name, "holdings")
        if segment != "cash":
            raise LiveRiskUnavailable("Kotak holdings report has a non-cash instrument")
        quantity = _integer(row, ("quantity", "qty", "holdQty", "holdingQty"), "holdings")
        if quantity < 0:
            raise LiveRiskUnavailable("Kotak holdings report contains a negative quantity")
        unsettled = _unsettled_quantity(row)
        total_quantity = quantity + unsettled
        if total_quantity == 0:
            continue
        carry_key = (symbol, segment)
        if carry_key in carry_quantities:
            if carry_quantities[carry_key] != quantity:
                raise LiveRiskUnavailable(f"Kotak positions and holdings disagree for {symbol}")
            if unsettled:
                price = price_for(symbol, segment)
                if price is None or not math.isfinite(price) or price <= 0:
                    raise LiveRiskUnavailable(f"No fresh price to value unsettled Kotak holding {symbol}")
                total_exposure += unsettled * price
            continue
        if any(k[0] == symbol and k[1] == segment for k in positions):
            raise LiveRiskUnavailable(f"Kotak positions and holdings cannot be reconciled for {symbol}")
        price = price_for(symbol, segment)
        if price is None or not math.isfinite(price) or price <= 0:
            raise LiveRiskUnavailable(f"No fresh price to value Kotak holding {symbol}")
        total_exposure += total_quantity * price

    pending_buy_value, pending_sells = 0.0, {}
    for row in order_rows:
        status = _status(row)
        if status in _TERMINAL_ORDERS:
            continue
        if status not in _PENDING_ORDERS:
            raise LiveRiskUnavailable("Kotak order book has a status the safety gate cannot classify")
        key = _resolve(row, by_token, by_name, "orders")
        if key[1] != "cash":
            raise LiveRiskUnavailable("Kotak order book has a futures order that the cash gate cannot value")
        side_value = str(row.get("trnsTp") or row.get("transactionType") or
                         row.get("transaction_type") or "").upper()
        if side_value in {"B", "BUY"}:
            side = "B"
        elif side_value in {"S", "SELL"}:
            side = "S"
        else:
            raise LiveRiskUnavailable("Kotak order book is missing an order side")
        quantity = _integer(row, ("qty", "quantity"), "orders")
        filled = _integer(row, ("fldQty", "filledQty", "filled_quantity"), "orders", 0)
        remaining = _integer(row, ("unFldSz", "unfilledSize", "unfilled_quantity"),
                             "orders", max(0, quantity - filled))
        if quantity < 1 or filled < 0 or remaining < 0:
            raise LiveRiskUnavailable("Kotak order book has an invalid quantity")
        if remaining <= 0:
            continue
        if remaining > quantity:
            raise LiveRiskUnavailable("Kotak order book has an invalid unfilled quantity")
        symbol, segment, _ = key
        if side == "B":
            price = _number(row, ("prc", "price", "limitPrice"), "orders", 0)
            if price <= 0:
                raise LiveRiskUnavailable(f"Pending Kotak buy order for {symbol} has no safe limit price")
            pending_buy_value += remaining * price
        else:
            pending_sells[key] = pending_sells.get(key, 0) + remaining

    return LiveAccountSnapshot(
        exposure=round(total_exposure, 2),
        pending_buy_value=round(pending_buy_value, 2),
        positions=positions,
        pending_sells=pending_sells,
        as_of=datetime.now(timezone.utc).isoformat(),
    )
