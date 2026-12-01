"""Hyperliquid (core dex "" + Entropy HIP-3 dex "io") read-only adapter: ONE connection, MANY coins.

Protocol (hyperliquid-docs websocket/subscriptions.md item 23, verified per coin in Sprint 1–2):
* subscribe ``{"method": "subscribe", "subscription": {"type": "l2", "c": <coin>}}`` per coin; frames arrive with
  ``channel == "l2"`` and ``data`` = ``{"s": WsBook}`` (snapshot, ≤ 20 levels/side, ``WsBook.coin``) or
  ``{"u": WsL2Diff}`` / ``{"c": base64(raw-deflate(WsL2Diff))}`` with ``WsL2Diff.c`` = coin, ``t`` = time,
  ``r`` = [bid idx, ask idx] removed (positions in the PREVIOUS sorted book), ``l`` = [bids, asks] upserts by price.
* Routing prototype: every frame is dispatched by its coin (``s.coin`` / ``u.c`` / decoded ``c.c``) to that coin's own
  book; an unknown coin is counted and dropped. VERIFIED LIVE (Sprint 4A smoke, 2026-12-01, 181 s, US box): 5 coins
  (BTC, io:NVDA, io:SNDK + quiet io:GPRO / io:TCNT) with ``l2`` + ``activeAssetCtx`` on ONE socket: one
  ``subscriptionResponse`` per subscription, 0 errors, 0 unrouted, 0 resyncs; diffs arrive ~every 545 ms per active
  coin, ~93 % of them in the compressed ``c`` form.
* Quiet books: HL sends NO empty diffs (0 of 1 068 diffs had empty ``l`` and ``r``); a quiet io book was silent for up
  to 49.8 s. A book therefore cannot be proven current by its own diffs — the connection-level proof below
  (pong every 5 s, ``activeAssetCtx`` ~1 / s / coin) is REQUIRED, not optional.
* Validation on BOTH paths (Sprint 2 fix + this sprint's snapshot fix): every level must have price > 0 and
  size >= 0 (snapshot sizes must be > 0 to be kept); a bad level invalidates ONLY that coin and re-requests it with the
  documented ``unsubscribe`` + ``subscribe`` (first message after subscribing is a snapshot). Diff before snapshot,
  or a remove index outside the previous book, is handled the same way.
* No sequence number exists on HL ``l2``; the book is proven current by each applied diff and by any frame on the
  connection (pong / ctx) while valid (Sprint 1.5 rule: a quiet book on a healthy connection is current).
  Sprint 4B: STALE for HL is therefore a CONNECTION-freshness verdict (last pong / ``activeAssetCtx`` / any frame),
  never a book-idle verdict. Before 4B the ``activeAssetCtx`` path returned without re-publishing the books, so a
  quiet coin was only re-proven by the 5 s pong and flapped STALE (> 2 s) between pongs; fixed (ctx frames now
  re-publish every ready book; tests/test_hl_stale_gating.py).
* Keepalive: HL requires the application ping ``{"method": "ping"}`` (docs: < 60 s); 5 s cadence + 15 s watchdog
  (Sprint 2). Funding / oracle: ``activeAssetCtx`` ``ctx.funding`` and ``ctx.oraclePx`` — both VERIFIED LIVE (Sprint 4A:
  885 / 885 ctx frames carried a positive decimal-string ``oraclePx``; ctx keys = dayBaseVlm, dayNtlVlm, funding,
  impactPxs, markPx, midPx, openInterest, oraclePx, premium, prevDayPx — as documented).
* Sprint 5A — periodic REST reconciliation: every ``HL_RECONCILE_EVERY_MS`` (60 s) the transport POSTs
  ``{"type": "l2Book", "coin": c}`` to ``/info`` (info-endpoint docs: ``{coin, time, levels: [[{px, sz, n}], [...]]}``,
  at most 20 levels per side, full precision when ``nSigFigs`` is omitted) and hands the decoded body to
  :meth:`HyperliquidAdapter.reconcile_snapshot`. The REST book is TIME-ALIGNED with the local diff book before
  comparing (the two are never taken at the same instant): every applied snapshot / diff stores the top
  ``HL_RECONCILE_LEVELS`` (10) levels per side under its exchange time (WsBook ``time`` / WsL2Diff ``t``) in a short
  ring; the REST book at time ``T`` is compared with the local state that was current at ``T`` (the last state with
  time <= T, provided a later diff or ``HL_RECONCILE_PENDING_MAX_MS`` of silence proves nothing else happened at or
  before ``T``). Any price or size difference within the top 10 levels per side -> ``invalidate`` + the documented
  ``unsubscribe`` / ``subscribe`` resync of that coin only. A REST snapshot older than the ring is skipped (counted).
  Conclusion (Sprint 5B): treat REST ``time`` and WsL2Diff ``t`` as the same Unix-ms exchange clock.
  Empirically confirmed on green-poke-1 (87/87 REST reconciles). Official prose does not explicitly assert
  identity — see docs_snapshot/sprint5b_protocol_todos_20261202.md. TODO: VERIFY_FROM_DOCS remains as a
  prose-gap marker, not a silent deletion.
"""
from __future__ import annotations

import base64
import json
import zlib
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from trader_core.adapters.base import (BookIntegrityError, FeedResult, KeepAlivePolicy, LocalBook, VenueFeedAdapter,
                                       level, merge)
from trader_core.dec import D_opt, loads
from trader_core.models import VenueId

HL_PING_EVERY_MS = 5_000
HL_WATCHDOG_MS = 15_000
HL_RECONCILE_EVERY_MS = 60_000
HL_RECONCILE_LEVELS = 10
HL_RECONCILE_PENDING_MAX_MS = 2_000      # REST book newer than every local diff: wait this long for a later diff
HL_HISTORY = 512                         # local top-10 states kept per coin (~4 min at ~0.5 s per diff)
Top = tuple[tuple[tuple[Decimal, Decimal], ...], tuple[tuple[Decimal, Decimal], ...]]


def hl_decode(payload: str) -> Any:
    """base64 -> raw DEFLATE (RFC 1951, wbits=-15) -> UTF-8 JSON (Decimal numbers)."""
    return loads(zlib.decompress(base64.b64decode(payload), wbits=-15).decode("utf-8"))


@dataclass
class _HlCoin:
    book: LocalBook
    diffs: int = 0
    resyncs: int = 0
    dropped_while_resyncing: int = 0
    awaiting_snapshot: bool = True
    history: deque = field(default_factory=lambda: deque(maxlen=HL_HISTORY))   # (exchange t, Top)
    pending_rest: tuple[int, Top, int] | None = None                            # (REST time, Top, recv_ms)
    reconcile_checks: int = 0
    reconcile_matches: int = 0
    reconcile_mismatches: int = 0
    reconcile_skipped: int = 0

    def top(self) -> Top:
        b = self.book
        return (tuple(b.sorted_bids()[:HL_RECONCILE_LEVELS]), tuple(b.sorted_asks()[:HL_RECONCILE_LEVELS]))

    def remember(self, t: int | None) -> None:
        if t is not None:
            self.history.append((t, self.top()))

    def state_at(self, t: int) -> Top | None:
        """Local top-10 that was current at exchange time ``t`` (None if ``t`` predates the ring)."""
        found = None
        for ht, top in self.history:
            if ht <= t:
                found = top
            else:
                break
        return found


class HyperliquidAdapter(VenueFeedAdapter):
    venue = VenueId.HYPERLIQUID
    keepalive = KeepAlivePolicy(native_ping_interval_s=None, json_ping_interval_ms=HL_PING_EVERY_MS,
                                json_ping_message=json.dumps({"method": "ping"}), watchdog_ms=HL_WATCHDOG_MS,
                                note="HL docs require an application ping (< 60 s); Sprint 2: 5 s ping, 15 s watchdog")

    def __init__(self, coins: list[str], with_ctx: bool = True) -> None:
        super().__init__()
        self.with_ctx = with_ctx
        self.coins = {c: _HlCoin(LocalBook(VenueId.HYPERLIQUID, c)) for c in coins}
        self.unrouted = 0

    def books(self) -> dict[str, LocalBook]:
        return {c: st.book for c, st in self.coins.items()}

    def _sub(self, coin: str) -> dict[str, Any]:
        return {"type": "l2", "c": coin}

    def subscribe_messages(self) -> list[dict[str, Any]]:
        out = [{"method": "subscribe", "subscription": self._sub(c)} for c in self.coins]
        if self.with_ctx:
            out += [{"method": "subscribe", "subscription": {"type": "activeAssetCtx", "coin": c}} for c in self.coins]
        return out

    def on_disconnected(self) -> tuple[str, ...]:
        for st in self.coins.values():
            st.awaiting_snapshot = True
            st.history.clear()
            st.pending_rest = None
        return super().on_disconnected()

    # ------------------------------------------------------------------ Sprint 5A: REST l2Book reconciliation
    @staticmethod
    def _parse_rest(body: Any, coin: str) -> tuple[int, Top]:
        if not isinstance(body, dict) or body.get("coin") != coin:
            raise BookIntegrityError(f"l2Book body is not for {coin}")
        t = body.get("time")
        if not isinstance(t, int) or isinstance(t, bool):
            raise BookIntegrityError("l2Book body without integer time")
        levels = body.get("levels")
        if not isinstance(levels, list) or len(levels) != 2:
            raise BookIntegrityError("l2Book levels must be [bids, asks]")
        bids = [level(r["px"], r["sz"]) for r in levels[0] or []]
        asks = [level(r["px"], r["sz"]) for r in levels[1] or []]
        bids.sort(key=lambda x: x[0], reverse=True)
        asks.sort(key=lambda x: x[0])
        return t, (tuple(bids[:HL_RECONCILE_LEVELS]), tuple(asks[:HL_RECONCILE_LEVELS]))

    def _compare(self, coin: str, st: _HlCoin, rest_t: int, rest: Top, local: Top) -> FeedResult:
        st.reconcile_checks += 1
        if local == rest:
            st.reconcile_matches += 1
            return FeedResult()
        st.reconcile_mismatches += 1
        diff = []
        for name, lo, re in (("bid", local[0], rest[0]), ("ask", local[1], rest[1])):
            for i in range(max(len(lo), len(re))):
                a = lo[i] if i < len(lo) else None
                b = re[i] if i < len(re) else None
                if a != b:
                    diff.append(f"{name}[{i}] local={a} rest={b}")
                    break
        res = self._resync(coin, st, f"REST l2Book mismatch at t={rest_t} (top {HL_RECONCILE_LEVELS}): "
                                     + "; ".join(diff))
        return merge((res, FeedResult(events=(("reconcile_mismatch", coin, "; ".join(diff)[:300]),))))

    def reconcile_snapshot(self, coin: str, body: Any, recv_ms: int) -> FeedResult:
        """Compare a REST ``l2Book`` body with the local diff book (time-aligned, see module docstring)."""
        st = self.coins.get(coin)
        if st is None:
            return FeedResult(events=(("reconcile_unrouted", coin, "REST l2Book for an unknown coin"),))
        try:
            rest_t, rest = self._parse_rest(body, coin)
        except (BookIntegrityError, ValueError, TypeError, KeyError) as exc:
            st.reconcile_skipped += 1
            return FeedResult(events=(("reconcile_bad_body", coin, f"{type(exc).__name__}: {exc}"[:300]),))
        if not st.book.ready or not st.history:
            st.reconcile_skipped += 1
            return FeedResult(events=(("reconcile_skipped", coin, "local book not ready"),))
        latest_t = st.history[-1][0]
        if rest_t > latest_t:
            st.pending_rest = (rest_t, rest, recv_ms)       # resolved by the next diff or after the pending window
            return FeedResult()
        local = st.state_at(rest_t)
        if local is None:
            st.reconcile_skipped += 1
            return FeedResult(events=(("reconcile_skipped", coin, f"REST time {rest_t} older than local history"),))
        return self._compare(coin, st, rest_t, rest, local)

    def _resolve_pending_before_diff(self, coin: str, st: _HlCoin, diff_t: int | None) -> FeedResult | None:
        """Called BEFORE applying a diff: a diff newer than the pending REST time proves the current local state
        is the state at that time."""
        p = st.pending_rest
        if p is None or diff_t is None or diff_t <= p[0]:
            return None
        st.pending_rest = None
        return self._compare(coin, st, p[0], p[1], st.top())

    def _resolve_pending_after_diff(self, coin: str, st: _HlCoin, diff_t: int | None) -> FeedResult | None:
        p = st.pending_rest
        if p is None or diff_t is None or diff_t != p[0]:
            return None
        st.pending_rest = None
        return self._compare(coin, st, p[0], p[1], st.top())

    def on_tick(self, now_ms: int) -> FeedResult:
        """A pending REST comparison with no later diff for ``HL_RECONCILE_PENDING_MAX_MS``: the quiet local book is
        the book at that time (HL sends no empty diffs)."""
        outs = []
        for coin, st in self.coins.items():
            p = st.pending_rest
            if p is not None and now_ms - p[2] >= HL_RECONCILE_PENDING_MAX_MS:
                st.pending_rest = None
                if st.book.ready:
                    outs.append(self._compare(coin, st, p[0], p[1], st.top()))
        return merge(outs)

    # ------------------------------------------------------------------ routing
    @staticmethod
    def route_coin(data: Any) -> str | None:
        """Coin of an ``l2`` frame payload (``s.coin`` / ``u.c``); compressed frames are routed after decoding."""
        if not isinstance(data, dict):
            return None
        if isinstance(data.get("s"), dict):
            c = data["s"].get("coin")
        elif isinstance(data.get("u"), dict):
            c = data["u"].get("c")
        else:
            return None
        return c if isinstance(c, str) else None

    def _handle(self, msg: dict[str, Any], recv_ms: int) -> FeedResult:
        ch, data = msg.get("channel"), msg.get("data")
        proven = self._prove_connection(recv_ms)
        if ch == "error":
            return FeedResult(events=(("server_error", None, str(msg)[:300]),), error=True)
        if ch == "activeAssetCtx" and isinstance(data, dict):
            # Sprint 4B fix: a ctx frame is connection-level proof like a pong — it re-publishes EVERY ready book
            # (``updated=proven``), so a quiet book (no diff for 20-50 s, Sprint 4A live) stays HEALTHY while ctx
            # frames keep arriving ~1 Hz; staleness never derives from book idleness.
            return merge((FeedResult(updated=proven), self._ctx(data)))
        if ch != "l2" or not isinstance(data, dict):
            return FeedResult(updated=proven)
        if isinstance(data.get("c"), str):
            try:
                data = {"u": hl_decode(data["c"])}
            except (ValueError, zlib.error, UnicodeDecodeError) as exc:
                return FeedResult(events=(("payload_error", None, f"undecodable compressed diff: {exc}"),),
                                  error=True)
        coin = self.route_coin(data)
        st = self.coins.get(coin) if coin is not None else None
        if st is None:
            self.unrouted += 1
            return FeedResult(events=(("unrouted", coin, "l2 frame for an unsubscribed / unknown coin"),))
        assert coin is not None
        try:
            if "s" in data:
                self._snapshot(st, data["s"], recv_ms)
                return FeedResult(updated=(coin,))
            if st.awaiting_snapshot:                       # diffs before the (re)subscribe snapshot are dropped
                st.dropped_while_resyncing += 1
                return FeedResult(updated=proven)
            dt = data["u"].get("t") if isinstance(data["u"], dict) else None
            dt = dt if isinstance(dt, int) and not isinstance(dt, bool) else None
            pre = self._resolve_pending_before_diff(coin, st, dt)
            if pre is not None and pre.invalidated:
                return pre
            self._diff(st, data["u"], recv_ms)
            st.remember(dt)
            post = self._resolve_pending_after_diff(coin, st, dt)
            if post is not None and post.invalidated:
                return post
            return merge([r for r in (pre, post) if r is not None] + [FeedResult(updated=(coin,))])
        except (BookIntegrityError, ValueError, TypeError, KeyError, IndexError) as exc:
            return self._resync(coin, st, f"{type(exc).__name__}: {exc}")

    def _prove_connection(self, recv_ms: int) -> tuple[str, ...]:
        out = []
        for c, st in self.coins.items():
            if st.book.ready:
                st.book.confirmed_ms = st.book.recv_ms = recv_ms
                out.append(c)
        return tuple(out)

    def _resync(self, coin: str, st: _HlCoin, reason: str) -> FeedResult:
        st.book.invalidate()
        st.awaiting_snapshot = True
        st.history.clear()
        st.pending_rest = None
        st.resyncs += 1
        sub = self._sub(coin)
        return FeedResult(invalidated=(coin,), error=True, events=(("resubscribe", coin, reason[:300]),),
                          outgoing=({"method": "unsubscribe", "subscription": sub},
                                    {"method": "subscribe", "subscription": sub}))

    def _snapshot(self, st: _HlCoin, wsbook: dict[str, Any], recv_ms: int) -> None:
        levels = wsbook.get("levels")
        if not isinstance(levels, list) or len(levels) != 2:
            raise BookIntegrityError("WsBook.levels must be [bids, asks]")
        sides = []
        for rows in levels:
            parsed = [level(r["px"], r["sz"]) for r in rows or []]
            if any(s <= 0 for _p, s in parsed):                # snapshot levels must carry a positive size
                raise BookIntegrityError("non-positive size in l2 snapshot")
            sides.append(parsed)
        b = st.book
        b.invalidate()
        b.replace(sides[0], sides[1])
        b.check_not_crossed()
        t = wsbook.get("time")
        b.exchange_ts_ms = t if isinstance(t, int) and not isinstance(t, bool) else None
        b.valid, b.provisional = True, False
        b.recv_ms = b.confirmed_ms = recv_ms
        st.awaiting_snapshot = False
        st.history.clear()
        st.pending_rest = None
        st.remember(b.exchange_ts_ms)

    def _diff(self, st: _HlCoin, diff: dict[str, Any], recv_ms: int) -> None:
        b = st.book
        removes = diff.get("r") or [[], []]
        upserts = diff.get("l") or [[], []]
        # validate every upsert BEFORE mutating anything (a bad frame never half-applies)
        parsed = [[level(lv["p"], lv["s"]) for lv in (upserts[i] or [])] for i in (0, 1)]
        for i, (side, ordered) in enumerate(((b.bids, b.sorted_bids()), (b.asks, b.sorted_asks()))):
            for idx in removes[i] or []:
                if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0 or idx >= len(ordered):
                    raise BookIntegrityError(f"remove index {idx!r} outside previous book ({len(ordered)} levels)")
                side.pop(ordered[idx][0], None)
            for p, s in parsed[i]:
                b.upsert(side, p, s)
        b.check_not_crossed()
        t = diff.get("t")
        b.exchange_ts_ms = t if isinstance(t, int) and not isinstance(t, bool) else b.exchange_ts_ms
        b.recv_ms = b.confirmed_ms = recv_ms
        st.diffs += 1

    def _ctx(self, data: dict[str, Any]) -> FeedResult:
        coin = data.get("coin")
        if coin not in self.coins:
            return FeedResult()
        ctx = data.get("ctx") or {}
        fund = D_opt(ctx.get("funding"))
        orc = D_opt(ctx.get("oraclePx"))
        return FeedResult(funding=((coin, fund, "hl.activeAssetCtx.funding"),) if fund is not None else (),
                          oracle=((coin, orc, "hl.activeAssetCtx.oraclePx"),) if orc is not None and orc > 0 else ())
