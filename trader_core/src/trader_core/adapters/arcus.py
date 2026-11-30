"""Arcus read-only adapter (rules verified in Sprint 1.5 / Sprint 2, see phase0_probe/src/phase0_probe/book.py+feeds.py).

Channels (docs.arcus.xyz api-reference/channels.md, websocket.md), routed by the frame's ``id`` (market ticker):
* ``l2OrderbookUpdates``: ``subscribed`` = snapshot, ``channel_data`` = delta. ``lastSequenceId`` must be EXACTLY
  ``previous + 1``; a duplicate (``<= previous``) is ignored, any gap invalidates the book (-> reconnect, as Sprint 2).
* Baseline (documented resync): deltas are buffered while the book is not valid; a snapshot (``subscribed`` or an
  ``l2Orderbook`` frame) baselines the book and only buffered deltas with a higher id are applied, contiguously from
  snapshot+1. A baseline that is not yet followed by a contiguous delta is PROVISIONAL (NOT_READY): live 2026-11-27 the
  first delta after a snapshot skipped 1–4 ids, so the first skipping delta triggers a rebuild, not a gap reconnect.
* ``l2Orderbook`` (~200 ms full top-N snapshot) = heartbeat/checksum: same seq + same top levels -> "confirmed" (book
  proven current now); seq ahead of the book -> "behind" (proves nothing; ``confirmed_ms`` is NOT refreshed, so the
  book ages into STALE); same seq, different levels -> mismatch -> invalidate + reconnect.
* Sprint 2 delta-stall rule: "behind" uninterrupted for ``ARCUS_STALL_MS`` (5 s) while the heartbeat seq keeps
  advancing -> invalidate + reconnect.
* Timestamps are µs (``timestamp // 1000`` -> ms). Levels are ``[price, size]`` rows; size ``"0"`` removes.
* Funding: global ``markets`` channel ``fundingRate`` (hourly fraction, verified live). Oracle: ``oraclePrices``
  channel ``prices[].marketDisplayName`` / ``price`` — VERIFIED LIVE (Sprint 4A, 2026-12-01: 2 084 / 2 084 rows parsed).
  Observed frame: ``contents = {epoch, prices[]}``, rows ``{marketDisplayName, marketId, price, markPrice}`` plus
  ``oracleEpoch`` (µs) and ``markEpochNanos`` on updates; the ``subscribed`` frame has ``epoch: 0``; ~25 % of rows
  carry no ``oracleEpoch`` (mark-only updates repeating the last oracle ``price``). With ``id`` the stream is per
  market; without ``id`` every market is streamed. No parser change was needed.
* Keepalive: library-native ping frames (``ping_interval=20`` as in Sprint 2), no application ping.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from trader_core.adapters.base import (BookIntegrityError, FeedResult, KeepAlivePolicy, LocalBook, VenueFeedAdapter,
                                       level)
from trader_core.dec import D_opt
from trader_core.models import VenueId

ARCUS_DEPTH = 100
N_CHECK_LEVELS = 20
ARCUS_STALL_MS = 5_000
MAX_BUFFER = 5_000


@dataclass
class _ArcusMarket:
    book: LocalBook
    buffer: list[tuple[dict[str, Any], int]] = field(default_factory=list)
    behind_book_seq: int | None = None
    behind_hb_seq: int | None = None
    behind_recv_ms: int | None = None
    gaps: int = 0
    baseline_gaps: int = 0
    hb_confirmed: int = 0
    hb_mismatch: int = 0
    stall_rebuilds: int = 0

    def reset_behind(self) -> None:
        self.behind_book_seq = self.behind_hb_seq = self.behind_recv_ms = None


def _rows(rows: Any) -> list[tuple[Any, Any]]:
    out = []
    for row in rows or []:
        out.append(level(row[0], row[1]))
    return out


def _seq(c: dict[str, Any]) -> int | None:
    s = c.get("lastSequenceId")
    return s if isinstance(s, int) and not isinstance(s, bool) else None


def _ts_ms(c: dict[str, Any]) -> int | None:
    t = c.get("timestamp")
    return t // 1000 if isinstance(t, int) and not isinstance(t, bool) else None


class ArcusAdapter(VenueFeedAdapter):
    venue = VenueId.ARCUS
    keepalive = KeepAlivePolicy(native_ping_interval_s=20, json_ping_interval_ms=None, json_ping_message=None,
                                watchdog_ms=15_000, note="Sprint 2: websockets ping_interval=20; no JSON ping")

    def __init__(self, markets: list[str], depth: int = ARCUS_DEPTH, with_oracle: bool = True,
                 with_funding: bool = True) -> None:
        super().__init__()
        self.depth = depth
        self.with_oracle, self.with_funding = with_oracle, with_funding
        self.markets = {m: _ArcusMarket(LocalBook(VenueId.ARCUS, m)) for m in markets}

    def books(self) -> dict[str, LocalBook]:
        return {m: st.book for m, st in self.markets.items()}

    def subscribe_messages(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for m in self.markets:
            for ch in ("l2OrderbookUpdates", "l2Orderbook"):
                out.append({"type": "subscribe", "channel": ch, "id": m, "nLevels": self.depth})
            if self.with_oracle:
                out.append({"type": "subscribe", "channel": "oraclePrices", "id": m})
        if self.with_funding:
            out.append({"type": "subscribe", "channel": "markets"})
        return out

    def on_disconnected(self) -> tuple[str, ...]:
        for st in self.markets.values():
            st.buffer.clear()
            st.reset_behind()
        return super().on_disconnected()

    # ------------------------------------------------------------------ frames
    def _handle(self, msg: dict[str, Any], recv_ms: int) -> FeedResult:
        typ, ch, c = msg.get("type"), msg.get("channel"), msg.get("contents")
        if typ == "error":
            return FeedResult(events=(("server_error", None, str(msg)[:300]),), error=True)
        if ch == "markets" and isinstance(c, dict):
            return self._funding(c)
        if ch == "oraclePrices" and isinstance(c, dict):
            return self._oracle(c)
        mid = msg.get("id")
        st = self.markets.get(mid) if isinstance(mid, str) else None
        if st is None or not isinstance(c, dict):
            return FeedResult()
        try:
            if ch == "l2OrderbookUpdates":
                if typ == "subscribed":
                    return self._snapshot(mid, st, c, recv_ms)
                if typ == "channel_data":
                    return self._delta(mid, st, c, recv_ms)
            elif ch == "l2Orderbook" and typ in ("subscribed", "channel_data"):
                if not st.book.valid:
                    return self._snapshot(mid, st, c, recv_ms)
                return self._heartbeat(mid, st, c, recv_ms)
        except (BookIntegrityError, ValueError, TypeError, KeyError, IndexError) as exc:
            st.book.invalidate()
            st.buffer.clear()
            st.reset_behind()
            return FeedResult(invalidated=(mid,), reconnect=True, error=True,
                              events=(("integrity_reconnect", mid, f"{type(exc).__name__}: {exc}"),))
        return FeedResult()

    def _snapshot(self, mid: str, st: _ArcusMarket, c: dict[str, Any], recv_ms: int) -> FeedResult:
        if st.book.valid:
            return FeedResult()
        seq = _seq(c)
        if seq is None:
            raise BookIntegrityError("snapshot without integer lastSequenceId")
        later = [(d, t) for d, t in st.buffer if (_seq(d) is not None and _seq(d) > seq)]
        if later and _seq(later[0][0]) != seq + 1:
            return FeedResult(events=(("snapshot_too_old", mid, f"snapshot {seq}, buffered from {_seq(later[0][0])}"),))
        b = st.book
        b.replace(_rows(c.get("bids")), _rows(c.get("asks")))
        b.truncate(self.depth)
        b.seq, b.valid = seq, True
        b.exchange_ts_ms = _ts_ms(c)
        b.recv_ms = b.confirmed_ms = recv_ms
        for d, _t in later:
            self._apply_delta(st, d, recv_ms)
        b.provisional = not later                 # proven only by a contiguous delta (live 2026-11-27 finding)
        st.buffer.clear()
        b.check_not_crossed()
        return FeedResult(updated=(mid,), events=(("baseline", mid, f"seq={b.seq} provisional={b.provisional}"),))

    def _apply_delta(self, st: _ArcusMarket, c: dict[str, Any], recv_ms: int) -> bool:
        b = st.book
        seq = _seq(c)
        if seq is None:
            raise BookIntegrityError("delta without integer lastSequenceId")
        assert b.seq is not None
        if seq <= b.seq:
            return False                          # duplicate / replay: never applied twice
        if seq != b.seq + 1:
            st.gaps += 1
            raise BookIntegrityError(f"lastSequenceId gap: expected {b.seq + 1}, got {seq}")
        bids, asks = _rows(c.get("bids")), _rows(c.get("asks"))
        for side, rows in ((b.bids, bids), (b.asks, asks)):
            for p, s in rows:
                b.upsert(side, p, s)
        b.truncate(self.depth)
        b.seq = seq
        ts = _ts_ms(c)
        b.exchange_ts_ms = ts if ts is not None else b.exchange_ts_ms
        b.recv_ms = b.confirmed_ms = recv_ms
        return True

    def _delta(self, mid: str, st: _ArcusMarket, c: dict[str, Any], recv_ms: int) -> FeedResult:
        b = st.book
        if not b.valid:
            st.buffer.append((c, recv_ms))
            if len(st.buffer) > MAX_BUFFER:
                raise BookIntegrityError("resync buffer overflow")
            return FeedResult()
        seq = _seq(c)
        if b.provisional and seq is not None and b.seq is not None and seq > b.seq + 1:
            st.baseline_gaps += 1                 # first delta after the snapshot skipped ids: documented rebuild
            b.invalidate()
            st.buffer = [(c, recv_ms)]
            return FeedResult(invalidated=(mid,), events=(("baseline_gap_resync", mid, f"first delta {seq}"),))
        prev = b.seq
        applied = self._apply_delta(st, c, recv_ms)
        if applied and prev is not None and seq == prev + 1:
            b.provisional = False
            st.reset_behind()
            b.check_not_crossed()
            return FeedResult(updated=(mid,))
        return FeedResult()

    def _heartbeat(self, mid: str, st: _ArcusMarket, c: dict[str, Any], recv_ms: int) -> FeedResult:
        b = st.book
        seq = _seq(c)
        if seq is None or b.seq is None or seq > b.seq:
            return self._behind(mid, st, seq, recv_ms)
        st.reset_behind()
        if seq < b.seq:
            return FeedResult()                   # "ahead": our deltas are newer; nothing proven
        hb_b = [x for x in _rows(c.get("bids")) if x[1] > 0][:N_CHECK_LEVELS]
        hb_a = [x for x in _rows(c.get("asks")) if x[1] > 0][:N_CHECK_LEVELS]
        kb, ka = min(len(hb_b), len(b.bids)), min(len(hb_a), len(b.asks))
        if b.sorted_bids()[:kb] != hb_b[:kb] or b.sorted_asks()[:ka] != hb_a[:ka]:
            st.hb_mismatch += 1
            raise BookIntegrityError(f"l2Orderbook checksum mismatch at seq {seq}")
        st.hb_confirmed += 1
        b.recv_ms = b.confirmed_ms = recv_ms      # NOTE: does NOT clear ``provisional`` (Sprint 2 finding)
        return FeedResult(updated=(mid,))

    def _behind(self, mid: str, st: _ArcusMarket, seq: int | None, recv_ms: int) -> FeedResult:
        b = st.book
        if st.behind_recv_ms is None or st.behind_book_seq != b.seq:
            st.behind_book_seq, st.behind_hb_seq, st.behind_recv_ms = b.seq, seq, recv_ms
            return FeedResult()
        if recv_ms - st.behind_recv_ms >= ARCUS_STALL_MS and seq is not None and st.behind_hb_seq is not None \
                and seq > st.behind_hb_seq:
            st.stall_rebuilds += 1
            raise BookIntegrityError(f"delta stream stalled: book seq {b.seq}, l2Orderbook seq {seq} "
                                     f"(behind for {recv_ms - st.behind_recv_ms} ms)")
        return FeedResult()

    # ------------------------------------------------------------------ funding / oracle
    def _funding(self, c: dict[str, Any]) -> FeedResult:
        out = []
        for m in (c.get("markets") or {}).values():
            name = m.get("marketDisplayName") if isinstance(m, dict) else None
            if name in self.markets and m.get("fundingRate") is not None:
                out.append((name, D_opt(m["fundingRate"]), "arcus.markets.fundingRate"))
        return FeedResult(funding=tuple(x for x in out if x[1] is not None))

    def _oracle(self, c: dict[str, Any]) -> FeedResult:
        out = []
        for row in c.get("prices") or []:
            name = row.get("marketDisplayName") if isinstance(row, dict) else None
            px = D_opt(row.get("price")) if name in self.markets else None
            if px is not None and px > 0:
                out.append((name, px, "arcus.oraclePrices.price"))   # verified live 2026-12-01 (Sprint 4A)
        return FeedResult(oracle=tuple(out))
