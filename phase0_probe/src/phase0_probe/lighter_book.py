"""Sprint 3A — Lighter ``order_book/{MARKET_INDEX}`` local book with the OFFICIAL nonce continuity rule (Decimal).

Docs (api/websocket.md "Order Book", developers/integration-guides/market-data.md, developers/reference/timestamps.md):
* the ``subscribed/order_book`` frame is a COMPLETE snapshot, later ``update/order_book`` frames carry only changed
  levels; a level's ``size`` is its new total and ``"0"`` removes it;
* continuity: the current update's ``order_book.begin_nonce`` must equal the previous message's ``order_book.nonce``;
  on a mismatch "you missed an update and must resubscribe". ``offset`` belongs to the API server, may jump on
  reconnect and is NOT used for continuity.
Live check (2026-12-01; trimmed fixture tests/fixtures/lighter_ws_sample_trimmed.jsonl): the snapshot has
``begin_nonce = 0`` and ``nonce = N``; the first update has ``begin_nonce = N``; 0 gaps over 908 live updates of
BTC (1) and NVDA (110). The nonce is a
matching-engine counter shared by all markets (both books advance through the same number range), so updates of one
market skip numbers — continuity is only ``begin_nonce == previous nonce`` within ONE market stream.
"""
from __future__ import annotations

from typing import Any

from phase0_probe.book import BookIntegrityError, Level, OrderBook
from phase0_probe.dec import D, ZERO


class LighterNonceGap(Exception):
    def __init__(self, market_id: int, expected: int | None, got: Any) -> None:
        super().__init__(f"lighter market {market_id}: begin_nonce {got!r} != previous nonce {expected!r}")
        self.market_id, self.expected, self.got = market_id, expected, got


def _levels(rows: Any) -> list[Level]:
    if not isinstance(rows, list):
        raise TypeError("order_book levels must be a list")
    return [(D(str(r["price"])), D(str(r["size"]))) for r in rows]


def _int(v: Any, name: str) -> int:
    if not isinstance(v, int) or isinstance(v, bool):
        raise TypeError(f"order_book.{name} must be an integer, got {v!r}")
    return v


def _check_not_crossed(book: OrderBook, market_id: int) -> None:
    b, a = book.best_bid(), book.best_ask()
    if b is not None and a is not None and b >= a:
        raise BookIntegrityError(f"lighter market {market_id}: crossed book bid {b} >= ask {a}")


def lighter_apply_snapshot(book: OrderBook, market_id: int, ob: dict[str, Any], recv_ms: int,
                           exch_ts_ms: int | None) -> None:
    """``subscribed/order_book``: full replace; the book becomes valid at ``nonce``."""
    if ob.get("code", 0) != 0:
        raise BookIntegrityError(f"lighter market {market_id}: order_book code {ob.get('code')}")
    nonce = _int(ob.get("nonce"), "nonce")
    book.replace(_levels(ob.get("bids")), _levels(ob.get("asks")))
    book.last_seq = nonce
    book.valid, book.provisional = True, False
    book.confirmed_ms = book.last_change_ms = recv_ms
    book.exchange_ts_ms = exch_ts_ms
    book.note_exchange_ts(exch_ts_ms, recv_ms)
    _check_not_crossed(book, market_id)


def lighter_apply_update(book: OrderBook, market_id: int, ob: dict[str, Any], recv_ms: int,
                         exch_ts_ms: int | None) -> None:
    """``update/order_book``: verify ``begin_nonce == book.last_seq`` BEFORE touching any level; a mismatch
    invalidates the book and raises :class:`LighterNonceGap` (caller resubscribes for a fresh snapshot)."""
    if not book.valid or book.last_seq is None:
        raise LighterNonceGap(market_id, None, ob.get("begin_nonce"))
    begin = ob.get("begin_nonce")
    if not isinstance(begin, int) or isinstance(begin, bool) or begin != book.last_seq:
        expected = book.last_seq
        book.invalidate()
        raise LighterNonceGap(market_id, expected, begin)
    nonce = _int(ob.get("nonce"), "nonce")
    if ob.get("code", 0) != 0:
        raise BookIntegrityError(f"lighter market {market_id}: order_book code {ob.get('code')}")
    bids, asks = _levels(ob.get("bids")), _levels(ob.get("asks"))
    for side, rows in ((book.bids, bids), (book.asks, asks)):
        for px, sz in rows:
            if sz == ZERO:
                side.pop(px, None)
            elif sz > ZERO:
                side[px] = sz
            else:
                raise BookIntegrityError(f"lighter market {market_id}: negative size {sz} at {px}")
    book.last_seq = nonce
    book.confirmed_ms = recv_ms
    if bids or asks:
        book.last_change_ms = recv_ms
    book.exchange_ts_ms = exch_ts_ms
    book.note_exchange_ts(exch_ts_ms, recv_ms)
    _check_not_crossed(book, market_id)
