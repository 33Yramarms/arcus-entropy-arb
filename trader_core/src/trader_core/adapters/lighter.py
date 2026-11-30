"""Lighter read-only adapter (rules verified live in Sprint 3A, see phase0_probe/src/phase0_probe/lighter_book.py,
lighter_feed.py and phase0_probe/reports/lighter_field_verification.md).

* Subscribe ``{"type": "subscribe", "channel": "order_book/{MARKET_INDEX}"}`` (and ``market_stats/{id}``); frames
  carry ``channel`` = ``"order_book:{id}"`` and ``type`` ``subscribed/order_book`` (COMPLETE snapshot) or
  ``update/order_book`` (changed levels; ``size`` = new total, ``"0"`` removes). Levels are ``{"price", "size"}``.
* Continuity (official): ``order_book.begin_nonce`` of an update must equal the PREVIOUS message's
  ``order_book.nonce`` within the same market. The snapshot has ``begin_nonce = 0`` and seeds continuity with its
  ``nonce``. The nonce is a global matching-engine counter, so "+1" checks are WRONG; ``offset`` is never used.
* A gap / crossed / malformed book invalidates ONLY that market and re-requests a fresh snapshot with
  ``unsubscribe`` + ``subscribe`` (a plain second subscribe is rejected with 30003); updates before the new snapshot
  are dropped; more than ``RESUB_LIMIT`` resubscriptions within ``RESUB_WINDOW_MS`` -> full reconnect.
* Keepalive: ONLY native websocket ping frames (``ping_interval=20``), which do not count toward the 200 client
  messages / minute; the JSON ``{"type": "ping"}`` is NEVER sent. Watchdog 30 s. Errors arrive as
  ``{"error": {"code", "message"}}`` without ``type``.
* ``market_stats``: ``index_price`` (oracle/index), ``current_funding_rate`` (signed PERCENT per hour -> fraction).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from trader_core.adapters.base import (BookIntegrityError, FeedResult, KeepAlivePolicy, LocalBook, VenueFeedAdapter,
                                       level)
from trader_core.dec import D_opt
from trader_core.models import VenueId

PING_INTERVAL_S = 20
LIGHTER_WATCHDOG_MS = 30_000
RESUB_LIMIT = 5
RESUB_WINDOW_MS = 60_000
HUNDRED = Decimal(100)


class LighterNonceGap(BookIntegrityError):
    pass


@dataclass
class _LighterMarket:
    market_id: int
    symbol: str
    book: LocalBook
    awaiting_snapshot: bool = True
    gaps: int = 0
    resubscribes: int = 0
    dropped_while_resyncing: int = 0
    updates: int = 0
    index_price: Decimal | None = None
    funding_hourly: Decimal | None = None
    extra: dict[str, int] = field(default_factory=dict)


def _int(v: Any, name: str) -> int:
    if not isinstance(v, int) or isinstance(v, bool):
        raise BookIntegrityError(f"order_book.{name} must be an integer, got {v!r}")
    return v


def _levels(rows: Any) -> list[tuple[Decimal, Decimal]]:
    if not isinstance(rows, list):
        raise BookIntegrityError("order_book levels must be a list")
    return [level(r["price"], r["size"]) for r in rows]


class LighterAdapter(VenueFeedAdapter):
    venue = VenueId.LIGHTER
    keepalive = KeepAlivePolicy(native_ping_interval_s=PING_INTERVAL_S, json_ping_interval_ms=None,
                                json_ping_message=None, watchdog_ms=LIGHTER_WATCHDOG_MS,
                                note="native WS ping frames only; JSON ping counts toward the 200 msg/min limit")

    def __init__(self, markets: dict[int, str], with_stats: bool = True) -> None:
        super().__init__()
        self.with_stats = with_stats
        self.markets = {mid: _LighterMarket(mid, sym, LocalBook(VenueId.LIGHTER, sym)) for mid, sym in markets.items()}
        self._resub_times: list[int] = []
        self.sent_messages: list[dict[str, Any]] = []     # audit trail of every control frame produced

    def books(self) -> dict[str, LocalBook]:
        return {st.symbol: st.book for st in self.markets.values()}

    def subscribe_messages(self) -> list[dict[str, Any]]:
        chans = ("order_book", "market_stats") if self.with_stats else ("order_book",)
        out = [{"type": "subscribe", "channel": f"{ch}/{mid}"} for mid in self.markets for ch in chans]
        self.sent_messages.extend(out)
        return out

    def on_disconnected(self) -> tuple[str, ...]:
        for st in self.markets.values():
            st.awaiting_snapshot = True
        self._resub_times.clear()
        return super().on_disconnected()

    def _resubscribe(self, st: _LighterMarket, now: int, reason: str) -> FeedResult:
        st.book.invalidate()
        st.awaiting_snapshot = True
        st.resubscribes += 1
        self._resub_times = [t for t in self._resub_times if now - t < RESUB_WINDOW_MS] + [now]
        ev = (("resubscribe", st.symbol, reason[:300]),)
        if len(self._resub_times) > RESUB_LIMIT:
            return FeedResult(invalidated=(st.symbol,), reconnect=True, error=True,
                              events=ev + (("resubscribe_storm", None,
                                            f"{len(self._resub_times)} resubscriptions in {RESUB_WINDOW_MS} ms"),))
        ch = f"order_book/{st.market_id}"
        msgs = ({"type": "unsubscribe", "channel": ch}, {"type": "subscribe", "channel": ch})
        self.sent_messages.extend(msgs)
        return FeedResult(invalidated=(st.symbol,), outgoing=msgs, error=True, events=ev)

    def _handle(self, msg: dict[str, Any], recv_ms: int) -> FeedResult:
        if "error" in msg and "type" not in msg:
            return FeedResult(events=(("server_error", None, str(msg)[:300]),), error=True)
        typ, ch = msg.get("type"), msg.get("channel")
        if not isinstance(typ, str) or not isinstance(ch, str) or ":" not in ch:
            return FeedResult()                    # connected / unsubscribed acks
        name, _, idx = ch.partition(":")
        try:
            st = self.markets.get(int(idx))
        except ValueError:
            return FeedResult()
        if st is None:
            return FeedResult()
        if name == "market_stats":
            return self._stats(st, msg.get("market_stats"))
        if name != "order_book" or typ not in ("subscribed/order_book", "update/order_book"):
            return FeedResult()
        ob = msg.get("order_book")
        exch = msg.get("timestamp") if isinstance(msg.get("timestamp"), int) else None
        try:
            if not isinstance(ob, dict):
                raise BookIntegrityError("order_book payload missing")
            if ob.get("code", 0) != 0:
                raise BookIntegrityError(f"order_book code {ob.get('code')}")
            if typ == "subscribed/order_book":
                nonce = _int(ob.get("nonce"), "nonce")
                b = st.book
                b.invalidate()
                b.replace(_levels(ob.get("bids")), _levels(ob.get("asks")))
                b.check_not_crossed()
                b.seq, b.valid, b.provisional = nonce, True, False
                b.exchange_ts_ms = exch
                b.recv_ms = b.confirmed_ms = recv_ms
                st.awaiting_snapshot = False
                return FeedResult(updated=(st.symbol,), events=(("snapshot", st.symbol, f"nonce={nonce}"),))
            if st.awaiting_snapshot:
                st.dropped_while_resyncing += 1
                return FeedResult()
            self._update(st, ob, recv_ms, exch)
            return FeedResult(updated=(st.symbol,))
        except LighterNonceGap as exc:
            st.gaps += 1
            return self._resubscribe(st, recv_ms, f"gap: {exc}")
        except (BookIntegrityError, ValueError, TypeError, KeyError) as exc:
            return self._resubscribe(st, recv_ms, f"integrity: {type(exc).__name__}: {exc}")

    def _update(self, st: _LighterMarket, ob: dict[str, Any], recv_ms: int, exch: int | None) -> None:
        b = st.book
        begin = ob.get("begin_nonce")
        if b.seq is None or not isinstance(begin, int) or isinstance(begin, bool) or begin != b.seq:
            raise LighterNonceGap(f"market {st.market_id}: begin_nonce {begin!r} != previous nonce {b.seq!r}")
        nonce = _int(ob.get("nonce"), "nonce")
        bids, asks = _levels(ob.get("bids")), _levels(ob.get("asks"))    # validated before any mutation
        for side, rows in ((b.bids, bids), (b.asks, asks)):
            for p, s in rows:
                b.upsert(side, p, s)
        b.check_not_crossed()
        b.seq = nonce
        b.exchange_ts_ms = exch
        b.recv_ms = b.confirmed_ms = recv_ms
        st.updates += 1

    def _stats(self, st: _LighterMarket, ms: Any) -> FeedResult:
        if not isinstance(ms, dict):
            return FeedResult()
        idx = D_opt(ms.get("index_price"))
        cur = D_opt(ms.get("current_funding_rate"))
        st.index_price = idx
        st.funding_hourly = None if cur is None else cur / HUNDRED
        return FeedResult(
            oracle=((st.symbol, idx, "lighter.market_stats.index_price"),) if idx is not None and idx > 0 else (),
            funding=((st.symbol, st.funding_hourly, "lighter.market_stats.current_funding_rate"),)
            if st.funding_hourly is not None else ())
