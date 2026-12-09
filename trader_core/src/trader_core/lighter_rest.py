"""Sans-I/O parsers for official Lighter REST account / order / trade / order-book bodies (Sprint 5C).

No network, no clock, no key material. Every numeric quantity goes through ``Decimal(str(...))``.
Field names and status enums are taken from the official OpenAPI extract snapshotted in
``docs_snapshot/lighter_openapi_account_orders_extract_20261202.txt`` and
``docs_snapshot/sprint5c_doc_conclusions_20261202.md``. Unknown fields are ignored; unknown
status strings map to ``UNKNOWN_RECONCILING``. This module never reads the unofficial-as-input last-trade field from the public book body.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping

from trader_core.dec import BPS, ZERO, require_decimal
from trader_core.models import VenueId
from trader_core.oms import FillReport, OrderStatus, VenueOrderState

# Official OpenAPI Order.status enum (lighter-python openapi.json, verified 2026-12-02).
_OPEN_STATUSES = frozenset({"in-progress", "pending", "open"})
_CANCELED_STATUSES = frozenset({
    "canceled", "canceled-post-only", "canceled-reduce-only", "canceled-position-not-allowed",
    "canceled-margin-not-allowed", "canceled-too-much-slippage", "canceled-not-enough-liquidity",
    "canceled-self-trade", "canceled-oco", "canceled-child", "canceled-liquidation",
    "canceled-invalid-balance",
})
_EXPIRED_STATUSES = frozenset({"canceled-expired"})
_FILLED_STATUSES = frozenset({"filled"})

# Official Trade.taker_fee / maker_fee are int32 *rates* in millionths (parts per
# million). Official Order.integrator_*_fee prose: "Fee rate in millionths
# (100 = 1 bp)." Empirically verified 2026-12-02 on Lighter RH testnet: two BTC
# taker fills with usd_amount 19.620480 and 19.614738, taker_fee=350 each, plus
# ask_account_pnl=-0.005742, moved USDC 500.000000 → 499.980525. See
# docs_snapshot/SPRINT5C5_LIGHTER_FEE_SCALE_AND_POLL_20261202.md.
LIGHTER_TRADE_FEE_RATE_DIVISOR = Decimal(1_000_000)


def _as_mapping(body: Any, what: str) -> Mapping[str, Any]:
    if not isinstance(body, Mapping):
        raise ValueError(f"{what}: expected an object, got {type(body).__name__}")
    return body


def _dec(value: Any, name: str, *, default: Decimal | None = None) -> Decimal:
    if value is None:
        if default is not None:
            return default
        raise ValueError(f"{name} is missing")
    out = Decimal(str(value))
    require_decimal(name, out)
    return out


def _int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        # str digits allowed; refuse bool (bool is a subclass of int)
        if isinstance(value, str) and value.lstrip("-").isdigit():
            return int(value)
        raise ValueError(f"{name} is not an int: {value!r}")
    return int(value)


def map_order_status(status: str, filled_qty: Decimal) -> OrderStatus:
    """Map an official ``Order.status`` string onto the OMS ``OrderStatus``.

    ``canceled-expired`` stays ``EXPIRED`` (official expiry spelling; GTT book
    expiry). Lighter DMS (TxType 16) has been observed to use the same venue
    status — see :func:`is_dms_canceled_unfilled`.
    """
    st = str(status).strip().lower()
    if st in _FILLED_STATUSES:
        return OrderStatus.FILLED
    if st in _EXPIRED_STATUSES:
        return OrderStatus.EXPIRED
    if st in _CANCELED_STATUSES:
        return OrderStatus.CANCELED
    if st in _OPEN_STATUSES:
        return OrderStatus.PARTIALLY_FILLED if filled_qty > ZERO else OrderStatus.ACKED
    return OrderStatus.UNKNOWN_RECONCILING


def is_canceled_expired_status(status: str) -> bool:
    return str(status).strip().lower() in _EXPIRED_STATUSES


def is_dms_canceled_unfilled(vs: VenueOrderState) -> bool:
    """True if ``vs`` is an unfilled DMS (or venue) cancel for smoke acceptance.

    The general mapper keeps ``canceled-expired`` → ``EXPIRED`` for OMS
    semantics. Empirically verified 2026-12-02 on Lighter RH testnet: order
    ``844424928870747`` (OrderExpiry=28d) was auto-canceled by a 360s DMS at
    +363s, ``accountInactiveOrders`` reported ``canceled-expired`` (not
    ``canceled``), and ``transaction_time`` landed at +375.9s. Acceptance
    therefore treats both ``CANCELED`` and ``EXPIRED``-from-``canceled-expired``
    as a valid unfilled DMS cancel when ``filled_qty == 0``.
    """
    if vs.filled_qty != ZERO:
        return False
    if vs.status is OrderStatus.CANCELED:
        return True
    if vs.status is OrderStatus.EXPIRED:
        reason = str(vs.reason or "").strip().lower()
        return reason in _EXPIRED_STATUSES or reason == ""
    return False


def parse_account(body: Any) -> Mapping[str, Any]:
    """Return the first ``DetailedAccount`` in an official ``DetailedAccounts`` body."""
    doc = _as_mapping(body, "account")
    accounts = doc.get("accounts")
    if isinstance(accounts, list) and accounts:
        first = accounts[0]
        if not isinstance(first, Mapping):
            raise ValueError("account.accounts[0] is not an object")
        return first
    # some gateways may return the account object directly
    if "available_balance" in doc or "collateral" in doc or "positions" in doc:
        return doc
    raise ValueError("account body has no accounts[]")


def parse_positions(body: Any) -> tuple[dict[str, Any], ...]:
    """Sans-I/O position rows: ``native_symbol``, ``qty`` (signed Decimal), ``entry_price``.

    Official ``AccountPosition.sign`` is an int32 whose sign convention is not written in the
    snapshotted prose. We accept only -1, 0, 1 and set ``qty = Decimal(sign) * Decimal(position)``.
    # TODO: VERIFY_FROM_DOCS if official docs later spell a different convention.
    """
    acct = parse_account(body)
    out: list[dict[str, Any]] = []
    for row in acct.get("positions") or []:
        if not isinstance(row, Mapping):
            continue
        symbol = str(row.get("symbol") or "")
        if not symbol:
            continue
        sign = _int(row.get("sign", 0), "sign")
        if sign not in (-1, 0, 1):
            raise ValueError(f"AccountPosition.sign={sign!r} is not in {{-1,0,1}} (TODO: VERIFY_FROM_DOCS)")
        qty = Decimal(sign) * _dec(row.get("position", "0"), "position")
        entry_raw = row.get("avg_entry_price")
        entry = _dec(entry_raw, "avg_entry_price") if entry_raw not in (None, "") else None
        if entry is not None and entry <= ZERO:
            entry = None
        out.append({"native_symbol": symbol, "qty": qty, "entry_price": entry,
                    "market_id": row.get("market_id")})
    return tuple(out)


# Perp-margin label for top-level ``collateral`` / ``available_balance``.
# Matches ``registry.VENUE_COLLATERAL[LIGHTER]`` ("USDC"). Official Lighter RH settlement
# is USDG (docs.lighter.xyz robinhood-chain/overview); we do not use "USDG" here because
# ``assets[]`` already has a USDG *spot* row (see docs_snapshot/SPRINT5C3_ACCOUNT_DMS_PHASE3_20261202.md).
LIGHTER_COLLATERAL_ASSET = "USDC"


def parse_balances(body: Any) -> tuple[dict[str, Any], ...]:
    """Sans-I/O balances: top-level perp margin plus ``assets[]`` spot rows.

    Official ``DetailedAccount.collateral`` is the margin *total* and
    ``available_balance`` is the margin *available*. Those are always emitted as
    a row labelled :data:`LIGHTER_COLLATERAL_ASSET` (``USDC``) when present.
    ``assets[]`` rows are kept (``total=balance``, ``available=balance-locked_balance``)
    except a spot row whose symbol equals the collateral label, which would collide
    with the perp-margin row (top-level fields win).
    """
    acct = parse_account(body)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    if "collateral" in acct or "available_balance" in acct:
        total = _dec(acct.get("collateral", "0"), "collateral")
        available = _dec(acct.get("available_balance", "0"), "available_balance")
        out.append({"asset": LIGHTER_COLLATERAL_ASSET, "total": total, "available": available})
        seen.add(LIGHTER_COLLATERAL_ASSET)
    for row in acct.get("assets") or []:
        if not isinstance(row, Mapping):
            continue
        symbol = str(row.get("symbol") or "")
        if not symbol or symbol in seen:
            continue
        total = _dec(row.get("balance", "0"), "balance")
        locked = _dec(row.get("locked_balance", "0"), "locked_balance", default=ZERO)
        out.append({"asset": symbol, "total": total, "available": total - locked})
        seen.add(symbol)
    return tuple(out)


def _order_filled_qty(row: Mapping[str, Any]) -> Decimal:
    if row.get("filled_base_amount") not in (None, ""):
        return _dec(row["filled_base_amount"], "filled_base_amount")
    initial = _dec(row.get("initial_base_amount", "0"), "initial_base_amount", default=ZERO)
    remaining = _dec(row.get("remaining_base_amount", "0"), "remaining_base_amount", default=ZERO)
    return initial - remaining


def parse_order(row: Any, *, query_id: str | None = None) -> VenueOrderState:
    doc = _as_mapping(row, "order")
    filled = _order_filled_qty(doc)
    status = map_order_status(str(doc.get("status") or ""), filled)
    cid = query_id
    if cid is None:
        if doc.get("client_order_id") not in (None, ""):
            cid = str(doc["client_order_id"])
        elif doc.get("client_order_index") is not None:
            cid = str(doc["client_order_index"])
        else:
            cid = str(doc.get("order_id") or "")
    oid = doc.get("order_id")
    avg_px: Decimal | None = None
    if filled > ZERO and doc.get("filled_quote_amount") not in (None, ""):
        quote = _dec(doc["filled_quote_amount"], "filled_quote_amount", default=ZERO)
        if quote > ZERO:
            avg_px = quote / filled
    return VenueOrderState(
        client_order_id=cid,
        status=status,
        filled_qty=filled,
        fills=(),
        exchange_order_id=None if oid in (None, "") else str(oid),
        reason=str(doc.get("status") or ""),
        avg_fill_price=avg_px,
    )


def parse_orders(body: Any) -> tuple[VenueOrderState, ...]:
    doc = _as_mapping(body, "orders")
    rows = doc.get("orders")
    if rows is None:
        rows = [doc] if "order_index" in doc or "client_order_index" in doc else []
    if not isinstance(rows, list):
        raise ValueError("orders is not a list")
    return tuple(parse_order(r) for r in rows if isinstance(r, Mapping))


def find_order(body: Any, client_order_id: str) -> VenueOrderState | None:
    """Match an official Order by ``client_order_id`` or ``client_order_index`` (string form)."""
    want = str(client_order_id)
    doc = _as_mapping(body, "orders")
    rows = doc.get("orders")
    if rows is None:
        rows = [doc] if "order_index" in doc or "client_order_index" in doc else []
    if not isinstance(rows, list):
        raise ValueError("orders is not a list")
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        candidates = {str(row[k]) for k in ("client_order_id", "client_order_index", "order_id")
                      if row.get(k) not in (None, "")}
        if want in candidates:
            return parse_order(row, query_id=want)
    return None


def _account_matches(row: Mapping[str, Any], account_index: int, key: str) -> bool:
    raw = row.get(key)
    return raw == account_index or (raw is not None and str(raw) == str(account_index))


def our_trade_is_maker(row: Mapping[str, Any], account_index: int | None) -> bool:
    """Whether the queried account was the maker on this official ``Trade``.

    Official ``is_maker_ask`` is a boolean: True iff the *ask* was the maker.
    Combined with ``ask_account_id`` / ``bid_account_id``:

    * we are the ask → ``is_maker = bool(is_maker_ask)``
    * we are the bid → ``is_maker = not bool(is_maker_ask)``

    If ``account_index`` is omitted, or matches neither side, maker/taker is
    **ambiguous**. This helper then returns False (treated as taker, matching
    the historic default). Callers that need to distinguish "known taker"
    from "unknown" should check the account ids themselves. Self-trade
    (same account on both sides) is resolved as the ask side first.
    """
    if account_index is None:
        return False
    if _account_matches(row, account_index, "ask_account_id"):
        return bool(row.get("is_maker_ask"))
    if _account_matches(row, account_index, "bid_account_id"):
        return not bool(row.get("is_maker_ask"))
    return False


def trade_fee_usd(usd_amount: Any, raw_fee: Any) -> Decimal:
    """``fee_usd = Decimal(usd_amount) * Decimal(raw_fee) / Decimal(1_000_000)``.

    ``raw_fee`` is official ``maker_fee`` or ``taker_fee`` (int32 rate in
    millionths). Empty / ``None`` ``usd_amount`` or ``raw_fee`` yields ``0``.
    """
    if usd_amount in (None, "") or raw_fee in (None, ""):
        return ZERO
    return (_dec(usd_amount, "usd_amount") * _dec(raw_fee, "raw_fee")
            / LIGHTER_TRADE_FEE_RATE_DIVISOR)


def parse_trades(body: Any, *, account_index: int | None = None) -> tuple[FillReport, ...]:
    """Parse official ``Trades.trades[]``.

    ``FillReport.fee_usd`` uses the verified millionths-rate formula
    (:func:`trade_fee_usd`) on ``maker_fee`` if :func:`our_trade_is_maker`
    else ``taker_fee``. See the 5C5 snapshot for the RH testnet evidence.
    """
    doc = _as_mapping(body, "trades")
    rows = doc.get("trades") or []
    if not isinstance(rows, list):
        raise ValueError("trades is not a list")
    out: list[FillReport] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        tid = row.get("trade_id_str") or row.get("trade_id")
        if tid is None:
            continue
        # Which side is "ours" when account_index is known: official ask_account_id / bid_account_id.
        cid = None
        is_maker = our_trade_is_maker(row, account_index)
        if account_index is not None:
            if _account_matches(row, account_index, "ask_account_id"):
                cid = row.get("ask_client_id_str") or row.get("ask_client_id")
            elif _account_matches(row, account_index, "bid_account_id"):
                cid = row.get("bid_client_id_str") or row.get("bid_client_id")
        if cid is None:
            cid = row.get("ask_client_id_str") or row.get("bid_client_id_str") or row.get("ask_client_id") or row.get("bid_client_id") or tid
        ts = 0
        if row.get("timestamp") is not None:
            ts = _int(row["timestamp"], "timestamp")
        elif row.get("transaction_time") is not None:
            ts = _int(row["transaction_time"], "transaction_time")
        raw_fee = row.get("maker_fee") if is_maker else row.get("taker_fee")
        out.append(FillReport(
            VenueId.LIGHTER, str(tid), str(cid),
            _dec(row.get("size", "0"), "size"),
            _dec(row.get("price", "0"), "price"),
            trade_fee_usd(row.get("usd_amount"), raw_fee),
            "maker" if is_maker else "taker",
            ts,
        ))
    return tuple(out)


@dataclass(frozen=True)
class LighterMarketSpec:
    symbol: str
    market_id: int
    price_decimals: int
    size_decimals: int
    min_base_amount: Decimal
    min_quote_amount: Decimal
    mark_price: Decimal | None
    market_type: str
    status: str


def parse_order_book_details(body: Any) -> tuple[LighterMarketSpec, ...]:
    """Public ``GET /api/v1/orderBookDetails`` → per-market precision and official ``mark_price``.

    Intentionally ignores any last-trade field. Live RH testnet confirmed ``order_book_details[]``
    with string ``mark_price`` / ``min_*`` and int ``market_id`` / ``*_decimals``.
    """
    doc = _as_mapping(body, "orderBookDetails")
    rows = doc.get("order_book_details") or []
    if not isinstance(rows, list):
        raise ValueError("order_book_details is not a list")
    out: list[LighterMarketSpec] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        symbol = str(row.get("symbol") or "")
        if not symbol or row.get("market_id") is None:
            continue
        mark = row.get("mark_price")
        out.append(LighterMarketSpec(
            symbol=symbol,
            market_id=_int(row["market_id"], "market_id"),
            price_decimals=_int(row.get("price_decimals", 0), "price_decimals"),
            size_decimals=_int(row.get("size_decimals", 0), "size_decimals"),
            min_base_amount=_dec(row.get("min_base_amount", "0"), "min_base_amount"),
            min_quote_amount=_dec(row.get("min_quote_amount", "0"), "min_quote_amount"),
            mark_price=_dec(mark, "mark_price") if mark not in (None, "") else None,
            market_type=str(row.get("market_type") or ""),
            status=str(row.get("status") or ""),
        ))
    return tuple(out)


def market_spec_for_symbol(specs: tuple[LighterMarketSpec, ...], symbol: str) -> LighterMarketSpec:
    want = symbol.strip().upper()
    for s in specs:
        if s.symbol.upper() == want and s.market_type in ("perp", "") and s.status in ("active", ""):
            return s
    for s in specs:
        if s.symbol.upper() == want:
            return s
    raise KeyError(f"no Lighter market in orderBookDetails for {symbol!r}")


def parse_order_book_top(body: Any) -> tuple[Decimal | None, Decimal | None]:
    """Best bid / best ask from official public ``GET /api/v1/orderBookOrders`` (prices are strings)."""
    doc = _as_mapping(body, "orderBookOrders")
    bids = doc.get("bids") or []
    asks = doc.get("asks") or []
    best_bid = best_ask = None
    if isinstance(bids, list) and bids and isinstance(bids[0], Mapping) and bids[0].get("price") is not None:
        best_bid = _dec(bids[0]["price"], "bids[0].price")
    if isinstance(asks, list) and asks and isinstance(asks[0], Mapping) and asks[0].get("price") is not None:
        best_ask = _dec(asks[0]["price"], "asks[0].price")
    return best_bid, best_ask


def mid_from_top(best_bid: Decimal | None, best_ask: Decimal | None) -> Decimal | None:
    if best_bid is not None and best_ask is not None:
        return (best_bid + best_ask) / Decimal(2)
    return best_bid if best_bid is not None else best_ask



def trade_fee_scale_candidates(size: Decimal, price: Decimal, taker_fee: Any, maker_fee: Any) -> tuple[dict[str, Any], ...]:
    """Diagnostic table of official int32 ``taker_fee`` / ``maker_fee`` under common divisors.

    The live fill formula (Sprint 5C5) is the 1_000_000 (millionths-rate) row:
    ``fee_usd = usd_amount * raw_fee / 1_000_000``. This helper does not pick a
    scale; it remains for smoke diagnostics. Implied bps here divide by
    ``size * price``, not official ``usd_amount``.
    """
    notional = size * price
    raw_t = _dec(taker_fee, "taker_fee", default=ZERO)
    raw_m = _dec(maker_fee, "maker_fee", default=ZERO)
    out: list[dict[str, Any]] = []
    for div in (1, 10, 100, 1_000, 10_000, 100_000, 1_000_000, 100_000_000):
        scale = Decimal(div)
        taker = raw_t / scale
        maker = raw_m / scale
        row: dict[str, Any] = {"divisor": div, "taker_fee": taker, "maker_fee": maker}
        if notional != ZERO:
            row["taker_implied_bps"] = taker / notional * BPS
            row["maker_implied_bps"] = maker / notional * BPS
        out.append(row)
    return tuple(out)


def raw_trade_fee_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    """Pull official ``taker_fee`` / ``maker_fee`` / ``size`` / ``price`` (and ids) without scaling."""
    out: dict[str, Any] = {}
    for key in ("trade_id", "trade_id_str", "size", "price", "usd_amount", "taker_fee", "maker_fee",
                "type", "market_id", "is_maker_ask", "timestamp"):
        if key in row:
            out[key] = row[key]
    return out


def parse_next_nonce(body: Any) -> int | None:
    """Parse official GET /api/v1/nextNonce body.

    Official OpenAPI ``NextNonce`` (docs.lighter.xyz/api/api-keys/nextnonce.md) requires
    ``code`` and ``nonce`` (int64). The field name is ``nonce``, not ``next_nonce``.
    An unofficial ``next_nonce`` key is accepted only as a last-resort alias for older
    local fixtures; it is not an official field.
    """
    doc = _as_mapping(body, "nextNonce")
    raw = doc.get("nonce")
    if raw is None:
        raw = doc.get("next_nonce")  # unofficial alias, not in the official schema
    if raw is None:
        return None
    try:
        return _int(raw, "nonce")
    except ValueError:
        return None


__all__ = ["LighterMarketSpec", "LIGHTER_TRADE_FEE_RATE_DIVISOR", "find_order", "is_canceled_expired_status",
           "is_dms_canceled_unfilled", "map_order_status", "market_spec_for_symbol",
           "LIGHTER_COLLATERAL_ASSET", "mid_from_top", "our_trade_is_maker", "parse_account", "parse_balances", "parse_next_nonce", "parse_order",
           "parse_order_book_details", "parse_order_book_top", "parse_orders", "parse_positions",
           "parse_trades", "raw_trade_fee_fields", "trade_fee_scale_candidates", "trade_fee_usd"]
