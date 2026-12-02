"""Sprint 5B testnet smoke: credential / dead-man check, far post-only, optional DMS-kill, tiny round trip.

TESTNET ONLY. Every adapter is constructed behind EnvironmentGuard (mainnet hosts and Lighter chain 304
are hard-denied). Credentials come from the environment or a local ``.env`` (never from the repo).
``--dry-run-sign`` does **not** load ``trader_core/.env`` or ``./.env`` (tests and accidental
``LIGHTER_TESTNET_API_KEY_INDEX=0`` leftovers must not pollute a dry run).

    # Phase 1+2+3, local sign + guard only, ZERO network (safe on this box and on green-poke-1 without going live):
    set -a && source .env && set +a
    uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --dry-run-sign

    # Same, then the DMS-kill dry rehearsal (prints the derived wait; does not sleep and does not send):
    uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --dry-run-sign --test-dms-kill

    # LIVE on green-poke-1 (operator, after reviewing .env) — phase 1 only, then 2, then 3:
    uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --phase 1
    uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --phase 2
    uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --phase 2 --test-dms-kill
    uv run python scripts/run_testnet_smoke.py --venues arcus,lighter --symbol BTC --q-usd 20 --phase 3

``--test-dms-kill`` wait is derived from each venue's configured switch window (plus a 5 s margin), NOT a
hard-coded 65 s. Arcus/HL default window is 60 s (~65 s wait). Lighter's official minimum lead is 5 minutes,
so a Lighter kill test waits ~365 s with the default 360 s window. A 65 s wait on Lighter would be a false
negative (the order would still be live). Post-window DMS polling then waits up to 90 s (0.5 s interval)
for CANCELED or canceled-expired (RH ~60 s background cancel scan + ~15 s read-API lag). Phase 3 order
terminal-state polls wait up to 20 s so a filled Lighter close is not left SUBMITTING while the
read index catches up. Post-place and position short polls stay at 8 s.

``--dry-run-sign`` without ``--fetch-public-books`` never opens a socket (RH Lighter and Arcus
market_id / precision / mid come from bundled sanitized fixtures so we do not hard-code
mainnet ids or fall back to a mainnet book). Use ``--fetch-public-books`` (optionally with
``--dry-run-sign``) or a live run on green-poke-1 to GET official testnet books and (for
Arcus) the public WS first-frame baseline. This script does not import aiohttp/websockets/urllib;
adapters do.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import copy
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.clock import SystemClock  # noqa: E402
from trader_core.dead_man_switch import DmsVenueConfig, lighter_dms_config  # noqa: E402
from trader_core.dec import ZERO, loads as dec_loads, require_decimal  # noqa: E402
from trader_core.decision_loop import DecisionLoopConfig  # noqa: E402
from trader_core.exec_arcus import (TESTNET_REST as ARCUS_REST, TESTNET_WS as ARCUS_WS,  # noqa: E402
                                    ArcusExecution, fetch_bbo, fetch_markets,
                                    fetch_ws_baseline, parse_bbo_mid, parse_bbo_top)
from trader_core.order_align import (FAR_BUY_FRACTION, IOC_PROTECT_BPS, align_qty,  # noqa: E402
                                     far_touch_price, protective_ioc_price)  # noqa: E402
from trader_core.exec_base import (DEFAULT_LIGHTER_PROFILE, BusinessRejectError, EnvironmentGuard,  # noqa: E402
                                   EnvironmentViolation, MAINNET_DENIED_HOSTS, MAINNET_DENIED_WSS,
                                   TESTNET_HOSTS, install_redaction)
from trader_core.exec_hyperliquid import (TESTNET_REST as HL_REST, TESTNET_WS as HL_WS,  # noqa: E402
                                          HyperliquidExecution, fetch_all_mids)
from trader_core.exec_lighter import (INACTIVE_ORDERS_LIMIT, TESTNET_CHAIN_ID,  # noqa: E402
                                      TESTNET_REST as L_REST, TESTNET_WS as L_WS,
                                      LighterExecution, LocalHttpLighterSigner, OfficialLighterSigner,
                                      OfficialSignerNotAvailable, RecordingSigner, fetch_public_json)
from trader_core.lighter_rest import (is_dms_canceled_unfilled, market_spec_for_symbol, mid_from_top,  # noqa: E402
                                      parse_order_book_details, parse_order_book_top, parse_trades,
                                      raw_trade_fee_fields)
from trader_core.models import RiskDecision, Side, VenueId  # noqa: E402
from trader_core.oms import (CURSOR_LIGHTER_COI, EventKind, ExchangeEvent, FillReport,  # noqa: E402
                             LIGHTER_MAX_CLIENT_ORDER_INDEX, LIGHTER_SAFE_ORDER_EXPIRY_PERIOD_MS,
                             LegRole, MemoryOmsStore, OmsConfig, OrderManager, OrderRequest, OrderSnapshot,
                             OrderStatus, OrderType, QueryResult, TimeInForce, VenueOrderState,
                             make_client_order_id)  # noqa: E402
from trader_core.registry_sync import (load_config, parse_arcus_specs, parse_lighter_specs,  # noqa: E402
                                       registry_from_config)

DEFAULT_CONFIG = ROOT / "config" / "instruments.json"
DEFAULT_LIGHTER_OBD_FIXTURE = ROOT / "tests" / "fixtures" / "lighter_rh_testnet_orderBookDetails_sanitized.json"
DEFAULT_LIGHTER_BOOK_FIXTURE = ROOT / "tests" / "fixtures" / "lighter_rh_testnet_orderBookOrders_sanitized.json"
DEFAULT_ARCUS_MARKETS_FIXTURE = ROOT / "tests" / "fixtures" / "arcus_testnet_markets_BTC-USD_sanitized.json"
DEFAULT_ARCUS_BBO_FIXTURE = ROOT / "tests" / "fixtures" / "arcus_testnet_bbo_BTC-USD_sanitized.json"
DMS_KILL_MARGIN_MS = 5_000
POLL_INTERVAL_MS = 500
# Post-place (DMS OPEN) and position short polls. Not used for Phase 3 order
# terminal-state waits (those use PHASE3_ORDER_POLL_TIMEOUT_MS).
POLL_TIMEOUT_MS = 8_000
# Post-window DMS poll: 5C4 raised 8s → 30s after a 13s transaction_time lag.
# Live RH later showed a ~60s background cancel-scan cycle plus ~15s read-index
# lag; 90s covers that (Sprint 5C5).
DMS_POST_WINDOW_POLL_TIMEOUT_MS = 90_000
# Phase 3 open / close / flatten order terminal-state poll. Split from
# POLL_TIMEOUT_MS so a filled Lighter close is not left SUBMITTING when the
# accountInactive/active index is stale for >8s (observed on RH).
PHASE3_ORDER_POLL_TIMEOUT_MS = 20_000
SLIPPAGE_BPS_DEFAULT = Decimal(IOC_PROTECT_BPS)
SLIPPAGE_BPS_MAX = Decimal(500)
VENUE_NAMES = {"arcus": VenueId.ARCUS, "hyperliquid": VenueId.HYPERLIQUID, "hl": VenueId.HYPERLIQUID,
               "lighter": VenueId.LIGHTER}


def load_dotenv(path: Path) -> None:
    """Minimal .env loader (no extra dependency). Does not overwrite existing environment variables."""
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip().strip("'").strip('"')
        if k and k not in os.environ:
            os.environ[k] = v


def parse_slippage_bps(raw: str | Decimal) -> Decimal:
    """Parse ``--slippage-bps``: positive Decimal, at most ``SLIPPAGE_BPS_MAX`` (500)."""
    try:
        bps = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"not a Decimal: {raw!r}") from exc
    require_decimal("slippage-bps", bps)
    if bps <= ZERO or bps > SLIPPAGE_BPS_MAX:
        raise ValueError(f"must be positive and <= {SLIPPAGE_BPS_MAX}, got {bps}")
    return bps


def dms_wait_ms(window_ms: int, margin_ms: int = DMS_KILL_MARGIN_MS) -> int:
    """Seconds-to-wait is derived from the configured venue window, never a hard 65 s."""
    return window_ms + margin_ms


def parse_asset_index(raw: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        k, _, v = part.partition(":")
        out[k.strip()] = int(v.strip())
    return out


def env(name: str, default: str | None = None) -> str:
    v = os.environ.get(name, default)
    if v is None or v == "":
        raise SystemExit(f"missing environment variable {name} (see .env.example)")
    return v


def _smoke_expiry_ms(venue: VenueId, tif: TimeInForce, clock_ms: int) -> int:
    """Per-venue dummy expiry. Arcus stays now+40d (>= 30d min). Lighter non-IOC uses the
    official WASM default now+28d, inside [now+5min, now+28d]; IOC uses NilOrderExpiry 0."""
    if venue is VenueId.LIGHTER:
        if tif is TimeInForce.IOC:
            return 0
        return clock_ms + LIGHTER_SAFE_ORDER_EXPIRY_PERIOD_MS
    return clock_ms + 40 * 86_400_000


# Per-process sequence mixed into clock_ms * 100 + seq (official Lighter range 1..2^48-1).
_SMOKE_COI_SEQ = {"n": 0}


def next_smoke_lighter_index(clock_ms: int) -> int:
    """Unique Lighter ``client_order_index`` for one smoke process: ``clock_ms * 100 + seq``.

    Official bound is ``1..2^48-1``. ``clock_ms * 100`` stays inside that bound for
    contemporary millisecond timestamps (2^48-1 ≈ year 10889 at this scale). The
    sequence distinguishes multiple orders in the same millisecond. See
    :func:`bind_smoke_lighter_index` for the OMS-allocator interaction.
    """
    _SMOKE_COI_SEQ["n"] += 1
    idx = int(clock_ms) * 100 + _SMOKE_COI_SEQ["n"]
    if not 1 <= idx <= LIGHTER_MAX_CLIENT_ORDER_INDEX:
        raise SmokeCheckError(
            f"smoke client_order_index {idx} outside official 1..2^48-1 "
            f"(clock_ms={clock_ms} seq={_SMOKE_COI_SEQ['n']})")
    return idx


def smoke_intent(kind: str, venue: VenueId, run_id: str) -> str:
    """Per-run intent id so Arcus history does not accumulate reused clientIds."""
    return f"{kind}-{venue.value}-{run_id}"


def make_run_id(clock: Any, run_id: str | None = None) -> str:
    return run_id if run_id is not None else str(int(clock.now_ms()))


def build_dummy_order(venue: VenueId, symbol: str, native: str, qty: Decimal, price: Decimal,
                      clock_ms: int, *, tif: TimeInForce = TimeInForce.POST_ONLY,
                      reduce_only: bool = False, side: Side = Side.BUY,
                      intent_id: str = "smoke-1", group_id: str = "smoke-1",
                      attempt: int = 0) -> OrderSnapshot:
    req = OrderRequest(intent_id=intent_id, group_id=group_id, role=LegRole.PRIMARY, leg=0, attempt=attempt,
                       venue=venue, canonical_symbol=symbol, native_symbol=native, side=side,
                       qty=qty, price=price, order_type=OrderType.LIMIT, tif=tif, risk_ref=intent_id,
                       reduce_only=reduce_only, expiry_ms=_smoke_expiry_ms(venue, tif, clock_ms))
    cid = make_client_order_id(req)
    extra: dict = {}
    if venue is VenueId.LIGHTER:
        extra = {"client_order_index": next_smoke_lighter_index(clock_ms), "nonce": None}
    return OrderSnapshot(cid, req, OrderStatus.RESERVED, ZERO, ZERO, ZERO, clock_ms, clock_ms, **extra)


def phase1_dry(adapters: Mapping[VenueId, Any], windows: Mapping[VenueId, int], clock_ms: int) -> list[str]:
    notes = ["phase 1 (dry-run): sign scheduleCancel / set_dead_man_switch; query_* skipped (no network)"]
    for v, ad in adapters.items():
        ack = _run(ad.set_dead_man_switch(clock_ms + windows[v]))
        notes.append(f"  {v.value}: signed dead-man deadline_ms={ack.deadline_ms} (accepted local {ack.accepted_ms})")
    return notes


def extra_min_base(spec: Any) -> Decimal:
    direct = getattr(spec, "min_base_amount", None)
    if direct is not None:
        return Decimal(str(direct))
    extra = dict(getattr(spec, "extra", ()) or ())
    raw = extra.get("min_base_amount") or extra.get("minOrderSize") or "0"
    return Decimal(str(raw)) if raw not in (None, "None") else ZERO


def lot_decimals(lot: Decimal) -> int:
    """Decimal places of a lot step such as 0.00001 -> 5 (used as HL szDecimals)."""
    exp = lot.normalize().as_tuple().exponent
    return max(0, -int(exp))


def book_spec(listing: Any, *, min_base: Decimal = ZERO) -> dict[str, Decimal]:
    return {
        "tick": listing.tick_size,
        "lot": listing.lot_size,
        "min_base": min_base,
        "min_quote": listing.min_notional or ZERO,
    }


class SmokeCheckError(Exception):
    """A live/unit smoke assertion failed; main maps this to a non-zero exit."""


def is_open_venue_status(status: OrderStatus) -> bool:
    return status in (OrderStatus.ACKED, OrderStatus.PARTIALLY_FILLED)


def is_canceled_unfilled(vs: VenueOrderState) -> bool:
    return vs.status is OrderStatus.CANCELED and vs.filled_qty == ZERO


def is_terminal_venue_status(status: OrderStatus) -> bool:
    return status in (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED)


def position_qty(positions: Any, native: str) -> Decimal:
    total = ZERO
    for p in positions or ():
        sym = getattr(p, "native_symbol", None) or (p.get("native_symbol") if isinstance(p, dict) else None)
        if str(sym).upper() == native.upper() or str(sym).upper().startswith(native.upper() + "-"):
            qty = getattr(p, "qty", None)
            if qty is None and isinstance(p, dict):
                qty = p.get("qty")
            total += Decimal(str(qty))
    return total


def top_touch(side: Side, mid: Decimal, top: tuple[Any, Any] | None) -> Decimal:
    """Best opposite price: buy lifts the ask, sell hits the bid; mid is the fallback."""
    if top is not None:
        bid, ask = top
        if side is Side.BUY and ask is not None:
            return ask
        if side is Side.SELL and bid is not None:
            return bid
    return mid


class _NoopGateway:
    def submit(self, order: OrderSnapshot) -> None:
        return None

    def cancel(self, order: OrderSnapshot) -> None:
        return None

    def query(self, venue: VenueId, client_order_id: str) -> QueryResult:
        return QueryResult(found=None)

    def poll(self, now_ms: int) -> list:
        return []


def make_smoke_oms(clock: Any) -> OrderManager:
    return OrderManager(MemoryOmsStore(), clock, _NoopGateway(), OmsConfig())


def bind_smoke_lighter_index(oms: OrderManager, cid: str, smoke_index: int) -> OrderSnapshot:
    """Override the OMS-allocated Lighter index with the smoke unique index.

    ``OrderManager.reserve`` assigns a persisted monotonic ``client_order_index``
    (cursor ``lighter.client_order_index``, ``1..2^48-1``). Smoke must instead
    use ``clock_ms * 100 + seq`` so a green-poke rerun cannot collide with
    historical venue orders. After reserve (before or after OMS ``submit``),
    stamp the smoke index onto the stored snapshot and advance the allocator
    plus the persisted cursor to that index. The cursor stays strictly
    monotonic: ``peek_next()`` becomes ``smoke_index + 1`` and a lower index is
    never reused. ``smoke_index`` must be greater than the current cursor
    (true for a fresh ``MemoryOmsStore`` starting at 0 and a clock-ms-scale
    index).
    """
    if not 1 <= smoke_index <= LIGHTER_MAX_CLIENT_ORDER_INDEX:
        raise SmokeCheckError(f"smoke client_order_index {smoke_index} outside official 1..2^48-1")
    o = oms.get(cid)
    if o is None:
        raise SmokeCheckError(f"OMS has no order {cid} to bind a Lighter index")
    if o.client_order_index == smoke_index:
        return o
    if smoke_index <= oms.coi.last:
        raise SmokeCheckError(
            f"smoke client_order_index {smoke_index} would not advance OMS cursor {oms.coi.last}")
    nxt = replace(o, client_order_index=smoke_index)
    oms.store.commit(orders=[nxt], cursors={CURSOR_LIGHTER_COI: smoke_index})
    oms.coi.confirm(smoke_index)
    oms._orders[cid] = nxt
    return nxt


def oms_register_and_submit(oms: OrderManager, req: OrderRequest, now_ms: int, *,
                            lighter_index: int | None = None) -> OrderSnapshot:
    decision = RiskDecision(req.risk_ref, True, (), now_ms)
    res = oms.reserve(req, decision)
    if not res.ok or res.order is None:
        raise SmokeCheckError(f"OMS reserve failed: {res.reason}")
    if req.venue is VenueId.LIGHTER and lighter_index is not None:
        bind_smoke_lighter_index(oms, res.order.client_order_id, lighter_index)
    if not oms.submit(res.order.client_order_id):
        raise SmokeCheckError(f"OMS submit failed for {res.order.client_order_id}")
    snap = oms.get(res.order.client_order_id)
    if snap is None:
        raise SmokeCheckError("OMS lost the reserved order")
    return snap


def oms_apply_query(oms: OrderManager, cid: str, vs: VenueOrderState | None, now_ms: int) -> OrderSnapshot:
    o = oms.get(cid)
    if o is None:
        raise SmokeCheckError(f"OMS has no order {cid}")
    if vs is None:
        return o
    if vs.filled_qty > ZERO:
        fill = FillReport(
            venue=o.venue, trade_id=f"smoke-{cid}-{vs.filled_qty}", client_order_id=cid,
            qty=vs.filled_qty - o.filled_qty if vs.filled_qty > o.filled_qty else vs.filled_qty,
            price=o.request.price, fee_usd=ZERO, liquidity="taker", ts_ms=now_ms,
        )
        if fill.qty > ZERO:
            oms.on_event(ExchangeEvent(EventKind.FILL, o.venue, cid, now_ms, fill=fill))
    o = oms.get(cid)
    assert o is not None
    if o.terminal:
        return o
    if vs.status is OrderStatus.ACKED or vs.status is OrderStatus.PARTIALLY_FILLED:
        oms.on_event(ExchangeEvent(EventKind.ACK, o.venue, cid, now_ms,
                                   exchange_order_id=vs.exchange_order_id))
    elif vs.status is OrderStatus.CANCELED:
        oms.on_event(ExchangeEvent(EventKind.CANCELED, o.venue, cid, now_ms,
                                   exchange_order_id=vs.exchange_order_id, reason=vs.reason))
    elif vs.status is OrderStatus.EXPIRED:
        oms.on_event(ExchangeEvent(EventKind.EXPIRED, o.venue, cid, now_ms, reason=vs.reason))
    elif vs.status is OrderStatus.REJECTED:
        oms.on_event(ExchangeEvent(EventKind.REJECT, o.venue, cid, now_ms, reason=vs.reason))
    out = oms.get(cid)
    assert out is not None
    return out


async def default_sleep_ms(ms: int) -> None:
    """Live waiter: integer-second ceil so we never pass a float to sleep from this helper."""
    if ms <= 0:
        return
    await asyncio.sleep((ms + 999) // 1000)


async def default_poll_sleep_ms(ms: int) -> None:
    """Live short-poll waiter. ``asyncio.sleep`` takes seconds; 500 ms is passed as a fraction.

    Tests inject a sleeper that records the interval and must not actually wait.
    """
    if ms <= 0:
        return
    await asyncio.sleep(ms / 1000)


async def _poll_order_until(adapter: Any, coid: str, predicate: Callable[[VenueOrderState | None], bool],
                            *, interval_ms: int = POLL_INTERVAL_MS, timeout_ms: int = POLL_TIMEOUT_MS,
                            sleep_ms: Any = None) -> VenueOrderState | None:
    """Query ``adapter.query_order`` every ``interval_ms`` until ``predicate`` or ``timeout_ms``.

    Elapsed time is counted from scheduled intervals (not wall clock) so a test
    sleeper that does not advance real time still times out correctly. Returns
    the last ``VenueOrderState`` (possibly ``None``) when the predicate never
    matches.
    """
    wait = sleep_ms or default_poll_sleep_ms
    elapsed = 0
    last: VenueOrderState | None = None
    while True:
        q = await adapter.query_order(coid)
        last = q.found
        if predicate(last):
            return last
        if elapsed >= timeout_ms:
            return last
        await wait(interval_ms)
        elapsed += interval_ms


async def _poll_positions_until(adapter: Any, native: str, predicate: Callable[[Decimal], bool],
                                *, interval_ms: int = POLL_INTERVAL_MS, timeout_ms: int = POLL_TIMEOUT_MS,
                                sleep_ms: Any = None) -> tuple[Decimal, Any]:
    """Poll ``query_positions`` until ``predicate(position_qty)`` or timeout."""
    wait = sleep_ms or default_poll_sleep_ms
    elapsed = 0
    last_qty = ZERO
    last_pos: Any = ()
    while True:
        last_pos = await adapter.query_positions()
        last_qty = position_qty(last_pos, native)
        if predicate(last_qty):
            return last_qty, last_pos
        if elapsed >= timeout_ms:
            return last_qty, last_pos
        await wait(interval_ms)
        elapsed += interval_ms


def _is_cancel_already_gone(exc: BaseException) -> bool:
    """True for a business reject that means the order is already canceled or missing.

    Classification uses the exec_base taxonomy: only :class:`BusinessRejectError`
    (not network / rate-limit) is ignored, and only when the message or code
    indicates already-canceled / not-found.
    """
    if not isinstance(exc, BusinessRejectError):
        return False
    text = " ".join(str(p) for p in (exc, exc.code) if p is not None).lower()
    needles = (
        "already canceled", "already cancelled", "already-canceled", "already-cancelled",
        "not found", "notfound", "does not exist", "doesn't exist", "unknown order",
        "order not found", "no such order", "no order", "order does not exist",
        "cancel not found", "not open",
    )
    return any(n in text for n in needles)


async def _safe_cancel_unconfirmed(adapter: Any, order: OrderSnapshot, notes: list[str], *,
                                   confirmed_terminal: bool) -> None:
    """If submit succeeded and a terminal state was not confirmed, try cancel once.

    Even when ``query_order`` returned ``None``, a 202 ACK / sendTx may still be
    booking. Already-canceled / not-found business rejects are ignored; other
    failures are noted and not raised.
    """
    if confirmed_terminal:
        return
    try:
        await adapter.cancel_order(order)
        notes.append(f"  {order.venue.value}: fallback cancel_order {order.client_order_id}")
    except Exception as exc:  # noqa: BLE001
        if _is_cancel_already_gone(exc):
            notes.append(f"  {order.venue.value}: fallback cancel ignored "
                         f"(already-canceled/not-found BusinessRejectError)")
        else:
            notes.append(f"  {order.venue.value}: fallback cancel failed ({type(exc).__name__}: {exc})")


async def run_dms_kill(adapters: Mapping[VenueId, Any], symbol: str, natives: Mapping[VenueId, str],
                       q_usd: Decimal, mids: Mapping[VenueId, Decimal],
                       specs: Mapping[VenueId, Mapping[str, Decimal]],
                       windows: Mapping[VenueId, int], clock: Any, *,
                       dry: bool = False,
                       sleep_ms: Any = None,
                       run_id: str | None = None) -> list[str]:
    """Real E2E venue-side auto-cancel: far post-only, assert OPEN, arm, staged wait, assert CANCELED.

    Always fallback-cancels unconfirmed orders (even if query_order is None) and disarms the
    switch in ``finally`` so a leftover deadline cannot cancel later Phase 3 / later-session
    orders (Arcus/HL abort; Lighter TIF=2).
    """
    wait = sleep_ms or default_sleep_ms
    run_id = make_run_id(clock, run_id)
    notes = ["--test-dms-kill: real E2E (far post-only, no immediate cancel; arm once; staged wait; "
             "assert CANCELED or canceled-expired with filled_qty==0). Disarm in finally."]
    notes.append(f"  run_id={run_id}")
    notes.append("  wait is derived from each venue window + "
                 f"{DMS_KILL_MARGIN_MS} ms margin (NOT a hard 65 s):")
    for v, w in windows.items():
        wait_v = dms_wait_ms(w)
        notes.append(f"  {v.value}: window_ms={w} wait_ms={wait_v} ({(wait_v + 999) // 1000} s)")
    if dry:
        notes.append("  dry-run: not sleeping, not querying the venue, not sending a live order.")
        for v, ad in adapters.items():
            if v not in mids:
                notes.append(f"  {v.value}: skipped (no TESTNET mid)")
                continue
            mid, sp = mids[v], specs[v]
            far = far_touch_price(mid, sp["tick"], Side.BUY, fraction=FAR_BUY_FRACTION)
            qty = align_qty(q_usd / mid, sp["lot"], far, min_base=sp["min_base"], min_quote=sp["min_quote"])
            order = build_dummy_order(v, symbol, natives[v], qty, far, clock.now_ms(),
                                      intent_id=smoke_intent("dms-kill", v, run_id))
            await ad.submit_order(order)
            notes.append(f"  {v.value}: dry-signed post-only far={far} qty={qty} "
                         f"client_order_id={order.client_order_id}")
        return notes

    placed: dict[VenueId, OrderSnapshot] = {}
    confirmed: dict[VenueId, bool] = {}
    failed: list[str] = []
    try:
        for v, ad in adapters.items():
            if v not in mids:
                raise SmokeCheckError(f"{v.value}: no TESTNET mid; refusing a mainnet fallback")
            mid, sp = mids[v], specs[v]
            far = far_touch_price(mid, sp["tick"], Side.BUY, fraction=FAR_BUY_FRACTION)
            qty = align_qty(q_usd / mid, sp["lot"], far, min_base=sp["min_base"], min_quote=sp["min_quote"])
            order = build_dummy_order(v, symbol, natives[v], qty, far, clock.now_ms(),
                                      intent_id=smoke_intent("dms-kill", v, run_id))
            await ad.submit_order(order)
            placed[v] = order
            confirmed[v] = False
            vs = await _poll_order_until(
                ad, order.client_order_id,
                lambda st: st is not None and is_open_venue_status(st.status),
                sleep_ms=sleep_ms)
            if vs is None or not is_open_venue_status(vs.status):
                raise SmokeCheckError(
                    f"{v.value}: expected OPEN/active after post-only, got {vs}")
            notes.append(f"  {v.value}: OPEN client_order_id={order.client_order_id} "
                         f"status={vs.status.value} filled_qty={vs.filled_qty} far={far} qty={qty}")
        armed_at = clock.now_ms()
        for v, ad in adapters.items():
            deadline = armed_at + windows[v]
            ack = await ad.set_dead_man_switch(deadline)
            notes.append(f"  {v.value}: armed DMS deadline_ms={ack.deadline_ms} "
                         f"(window_ms={windows[v]}); not renewing")
        schedule = sorted((dms_wait_ms(windows[v]), v) for v in placed)
        elapsed = 0
        for due, v in schedule:
            delta = due - elapsed
            if delta > 0:
                await wait(delta)
                elapsed += delta
            order = placed[v]
            vs = await _poll_order_until(
                adapters[v], order.client_order_id,
                lambda st: st is not None and is_dms_canceled_unfilled(st),
                interval_ms=POLL_INTERVAL_MS,
                timeout_ms=DMS_POST_WINDOW_POLL_TIMEOUT_MS,
                sleep_ms=sleep_ms)
            if vs is None or not is_dms_canceled_unfilled(vs):
                raise SmokeCheckError(
                    f"{v.value}: after window+5s expected CANCELED or canceled-expired "
                    f"with filled_qty==0, got {vs}")
            confirmed[v] = True
            notes.append(f"  {v.value}: DMS cancel filled_qty={vs.filled_qty} "
                         f"status={vs.status.value} reason={vs.reason!r} after wait_ms={due}")
    except Exception as exc:
        failed.append(f"{type(exc).__name__}: {exc}")
        raise
    finally:
        for v, order in placed.items():
            await _safe_cancel_unconfirmed(adapters[v], order, notes,
                                           confirmed_terminal=confirmed.get(v, False))
        for v, ad in adapters.items():
            try:
                await ad.set_dead_man_switch(None)
                notes.append(f"  {v.value}: DMS disarmed (set_dead_man_switch(None))")
            except Exception as exc:  # noqa: BLE001
                notes.append(f"  {v.value}: DMS disarm failed ({type(exc).__name__}: {exc})")
    if failed:
        raise SmokeCheckError(failed[0])
    return notes


async def _print_lighter_fee_fields(ad: Any, native: str, notes: list[str]) -> None:
    body: Any = None
    src = "/api/v1/trades"
    try:
        mid = None
        listing = getattr(ad, "registry", None)
        if listing is not None:
            lst = ad.registry.listing(VenueId.LIGHTER, native) if hasattr(ad, "registry") else None
            mid = None if lst is None else lst.market_id
        fetcher = getattr(ad, "query_account_trades", None)
        if fetcher is not None:
            body = await fetcher(market_id=mid, limit=20)
    except Exception as exc:  # noqa: BLE001
        notes.append(f"  lighter trades fetch failed ({type(exc).__name__}: {exc}); "
                     "falling back to accountInactiveOrders")
        try:
            auth = {"Authorization": ad._auth_token()}
            body = await ad._get("/api/v1/accountInactiveOrders", {
                "account_index": str(ad.account_index), "limit": str(INACTIVE_ORDERS_LIMIT),
            }, headers=auth)
            src = "/api/v1/accountInactiveOrders"
        except Exception as exc2:  # noqa: BLE001
            notes.append(f"  lighter accountInactiveOrders fallback failed ({type(exc2).__name__}: {exc2})")
            return
    if not isinstance(body, dict):
        notes.append(f"  lighter {src}: unexpected body type {type(body).__name__}")
        return
    rows = body.get("trades") or body.get("orders") or []
    acct = getattr(ad, "account_index", None)
    notes.append(f"  lighter fee fields from {src} (sanitized; "
                 f"fee_usd = usd_amount * raw_fee / 1_000_000):")
    shown = 0
    if body.get("trades"):
        try:
            for fill in parse_trades(body, account_index=acct)[:5]:
                notes.append(f"    trade_id={fill.trade_id} liquidity={fill.liquidity} "
                             f"fee_usd={fill.fee_usd}")
                shown += 1
        except Exception as exc:  # noqa: BLE001
            notes.append(f"    parse_trades failed ({type(exc).__name__}: {exc})")
    for row in rows:
        if not isinstance(row, dict):
            continue
        fields = raw_trade_fee_fields(row)
        if "taker_fee" not in fields and "maker_fee" not in fields:
            # inactive-order fallback: print official fee-like strings if present
            extra = {k: row[k] for k in ("integrator_taker_fee", "integrator_maker_fee",
                                         "filled_base_amount", "filled_quote_amount", "price",
                                         "status") if k in row}
            if extra:
                notes.append(f"    order_fields={extra}")
                shown += 1
            continue
        notes.append(f"    raw={fields}")
        shown += 1
        if shown >= 8:
            break
    if shown == 0:
        notes.append("    (no trades / fee fields in the response)")


async def run_phase3_roundtrip(adapters: Mapping[VenueId, Any], symbol: str,
                               natives: Mapping[VenueId, str], q_usd: Decimal,
                               mids: Mapping[VenueId, Decimal],
                               specs: Mapping[VenueId, Mapping[str, Decimal]],
                               tops: Mapping[VenueId, tuple[Any, Any]] | None,
                               clock: Any, *, dry: bool = False,
                               sleep_ms: Any = None, run_id: str | None = None,
                               slippage_bps: Decimal | None = None) -> list[str]:
    """Per-venue $q_usd IOC open (protective limit) then reduce-only IOC close, driven through OMS."""
    tops = tops or {}
    run_id = make_run_id(clock, run_id)
    slip = SLIPPAGE_BPS_DEFAULT if slippage_bps is None else slippage_bps
    notes = [f"phase 3: per-venue ${q_usd} IOC open / reduce-only IOC close "
             f"(protective limit {slip} bps, tick/lot aligned); OMS updates; "
             "assert flat BTC and no leftover working orders."]
    notes.append(f"  run_id={run_id}")
    if dry:
        notes.append("  dry-run: local sign only (zero network, no venue asserts).")
        for v, ad in adapters.items():
            if v not in mids:
                notes.append(f"  {v.value}: skipped (no TESTNET mid)")
                continue
            mid, sp = mids[v], specs[v]
            native = natives[v]
            ask_touch = top_touch(Side.BUY, mid, tops.get(v))
            bid_touch = top_touch(Side.SELL, mid, tops.get(v))
            buy_px = protective_ioc_price(ask_touch, sp["tick"], Side.BUY, bps=slip)
            sell_px = protective_ioc_price(bid_touch, sp["tick"], Side.SELL, bps=slip)
            qty = align_qty(q_usd / mid, sp["lot"], buy_px, min_base=sp["min_base"], min_quote=sp["min_quote"])
            open_o = build_dummy_order(v, symbol, native, qty, buy_px, clock.now_ms(),
                                       tif=TimeInForce.IOC, side=Side.BUY,
                                       intent_id=smoke_intent("p3-open", v, run_id))
            close_o = build_dummy_order(v, symbol, native, qty, sell_px, clock.now_ms(),
                                        tif=TimeInForce.IOC, side=Side.SELL, reduce_only=True,
                                        intent_id=smoke_intent("p3-close", v, run_id))
            await ad.submit_order(open_o)
            await ad.submit_order(close_o)
            notes.append(f"  {v.value}: dry-signed IOC open {qty}@{buy_px} and reduce-only close "
                         f"{qty}@{sell_px} (touch_ask={ask_touch} touch_bid={bid_touch} mid={mid})")
        return notes

    oms = make_smoke_oms(clock)
    leftover_flatten: list[str] = []
    pending: dict[str, tuple[Any, OrderSnapshot]] = {}
    confirmed_ids: set[str] = set()
    try:
        for v, ad in adapters.items():
            if v not in mids:
                raise SmokeCheckError(f"{v.value}: no TESTNET mid; refusing a mainnet fallback")
            mid, sp = mids[v], specs[v]
            native = natives[v]
            pre_bals = await ad.query_balances()
            pre_pos = await ad.query_positions()
            notes.append(f"  {v.value}: pre balances={pre_bals} positions={pre_pos}")
            ask_touch = top_touch(Side.BUY, mid, tops.get(v))
            bid_touch = top_touch(Side.SELL, mid, tops.get(v))
            buy_px = protective_ioc_price(ask_touch, sp["tick"], Side.BUY, bps=slip)
            sell_px = protective_ioc_price(bid_touch, sp["tick"], Side.SELL, bps=slip)
            qty = align_qty(q_usd / mid, sp["lot"], buy_px, min_base=sp["min_base"], min_quote=sp["min_quote"])
            open_o = build_dummy_order(v, symbol, native, qty, buy_px, clock.now_ms(),
                                       tif=TimeInForce.IOC, side=Side.BUY,
                                       intent_id=smoke_intent("p3-open", v, run_id))
            oms_register_and_submit(oms, open_o.request, clock.now_ms(),
                                    lighter_index=open_o.client_order_index)
            await ad.submit_order(open_o)
            pending[open_o.client_order_id] = (ad, open_o)
            vs_open = await _poll_order_until(
                ad, open_o.client_order_id,
                lambda st: st is not None and st.status is OrderStatus.FILLED and st.filled_qty > ZERO,
                interval_ms=POLL_INTERVAL_MS,
                timeout_ms=PHASE3_ORDER_POLL_TIMEOUT_MS,
                sleep_ms=sleep_ms)
            oms_apply_query(oms, open_o.client_order_id, vs_open, clock.now_ms())
            mid_qty, mid_pos = await _poll_positions_until(
                ad, native, lambda q: q != ZERO, sleep_ms=sleep_ms)
            notes.append(f"  {v.value}: open IOC {qty}@{buy_px} query={vs_open} position_{native}={mid_qty}")
            if vs_open is None or vs_open.status is not OrderStatus.FILLED or vs_open.filled_qty <= ZERO:
                raise SmokeCheckError(f"{v.value}: open IOC did not fill (query={vs_open})")
            confirmed_ids.add(open_o.client_order_id)
            if mid_qty == ZERO:
                raise SmokeCheckError(f"{v.value}: open filled but {native} position is still 0")
            if v is VenueId.LIGHTER:
                await _print_lighter_fee_fields(ad, native, notes)
            close_side = Side.SELL if mid_qty > ZERO else Side.BUY
            close_px = sell_px if close_side is Side.SELL else buy_px
            close_qty = mid_qty.copy_abs()
            close_qty = align_qty(close_qty, sp["lot"], close_px, min_base=ZERO, min_quote=ZERO)
            close_o = build_dummy_order(v, symbol, native, close_qty, close_px, clock.now_ms(),
                                        tif=TimeInForce.IOC, side=close_side, reduce_only=True,
                                        intent_id=smoke_intent("p3-close", v, run_id))
            oms_register_and_submit(oms, close_o.request, clock.now_ms(),
                                    lighter_index=close_o.client_order_index)
            await ad.submit_order(close_o)
            pending[close_o.client_order_id] = (ad, close_o)
            vs_close = await _poll_order_until(
                ad, close_o.client_order_id,
                lambda st: st is not None and is_terminal_venue_status(st.status),
                interval_ms=POLL_INTERVAL_MS,
                timeout_ms=PHASE3_ORDER_POLL_TIMEOUT_MS,
                sleep_ms=sleep_ms)
            if vs_close is not None and is_terminal_venue_status(vs_close.status):
                confirmed_ids.add(close_o.client_order_id)
            oms_apply_query(oms, close_o.client_order_id, vs_close, clock.now_ms())
            post_qty, post_pos = await _poll_positions_until(
                ad, native, lambda q: q == ZERO, sleep_ms=sleep_ms)
            post_bals = await ad.query_balances()
            notes.append(f"  {v.value}: close reduce-only IOC {close_qty}@{close_px} query={vs_close} "
                         f"position_{native}={post_qty} balances={post_bals}")
            oms_open = oms.get(open_o.client_order_id)
            oms_close = oms.get(close_o.client_order_id)
            notes.append(f"  {v.value}: OMS open={None if oms_open is None else oms_open.status.value} "
                         f"close={None if oms_close is None else oms_close.status.value}")
            if post_qty != ZERO:
                leftover_flatten.append(v.value)
                # safety flatten
                flat_side = Side.SELL if post_qty > ZERO else Side.BUY
                flat_px = sell_px if flat_side is Side.SELL else buy_px
                flat_qty = align_qty(post_qty.copy_abs(), sp["lot"], flat_px)
                flat_o = build_dummy_order(v, symbol, native, flat_qty, flat_px, clock.now_ms(),
                                           tif=TimeInForce.IOC, side=flat_side, reduce_only=True,
                                           intent_id=smoke_intent("p3-flatten", v, run_id))
                try:
                    await ad.submit_order(flat_o)
                    pending[flat_o.client_order_id] = (ad, flat_o)
                    fq_vs = await _poll_order_until(
                        ad, flat_o.client_order_id,
                        lambda st: st is not None and is_terminal_venue_status(st.status),
                        interval_ms=POLL_INTERVAL_MS,
                        timeout_ms=PHASE3_ORDER_POLL_TIMEOUT_MS,
                        sleep_ms=sleep_ms)
                    if fq_vs is not None and is_terminal_venue_status(fq_vs.status):
                        confirmed_ids.add(flat_o.client_order_id)
                    fp, _ = await _poll_positions_until(
                        ad, native, lambda q: q == ZERO, sleep_ms=sleep_ms)
                    notes.append(f"  {v.value}: safety flatten {flat_qty}@{flat_px} query={fq_vs} "
                                 f"position_{native}={fp}")
                except Exception as exc:  # noqa: BLE001
                    notes.append(f"  {v.value}: safety flatten failed ({type(exc).__name__}: {exc})")
                raise SmokeCheckError(f"{v.value}: final {native} position {post_qty} is not 0")
            # no leftover working order for this pair
            for snap in (oms_open, oms_close):
                if snap is not None and is_open_venue_status(snap.status):
                    raise SmokeCheckError(f"{v.value}: OMS still has a working order {snap.client_order_id}")
            for cid in (open_o.client_order_id, close_o.client_order_id):
                qf = await ad.query_order(cid)
                if qf.found is not None and is_open_venue_status(qf.found.status):
                    raise SmokeCheckError(f"{v.value}: venue still has a working order {cid}: {qf.found}")
        notes.append("phase 3: both venues flat, no leftover working orders.")
        return notes
    finally:
        for cid, (ad_f, order_f) in pending.items():
            await _safe_cancel_unconfirmed(ad_f, order_f, notes,
                                           confirmed_terminal=cid in confirmed_ids)
        if leftover_flatten:
            notes.append(f"  safety flatten was attempted for: {', '.join(leftover_flatten)}")


async def phase2_place(adapters: Mapping[VenueId, Any], symbol: str, natives: Mapping[VenueId, str],
                       q_usd: Decimal, mids: Mapping[VenueId, Decimal],
                       specs: Mapping[VenueId, Mapping[str, Decimal]],
                       clock_ms: int, *, dry: bool, phase: str = "2",
                       run_id: str | None = None) -> list[str]:
    kind = "dry-run" if dry else "LIVE testnet"
    run_id = run_id if run_id is not None else str(int(clock_ms))
    notes = [f"phase {phase} ({kind}): post-only 5% through the far touch of each venue TESTNET mid "
             f"(buy price floored to tick, qty aligned to lot / mins), then cancel"]
    notes.append(f"  run_id={run_id}")
    for v, ad in adapters.items():
        if v not in mids:
            notes.append(f"  {v.value}: skipped (no TESTNET mid; refusing a mainnet fallback)")
            continue
        mid = mids[v]
        sp = specs[v]
        far = far_touch_price(mid, sp["tick"], Side.BUY, fraction=FAR_BUY_FRACTION)
        raw_qty = q_usd / mid
        qty = align_qty(raw_qty, sp["lot"], far, min_base=sp["min_base"], min_quote=sp["min_quote"])
        order = build_dummy_order(v, symbol, natives[v], qty, far, clock_ms,
                                  intent_id=smoke_intent("p2", v, run_id))
        await ad.submit_order(order)
        await ad.cancel_order(order)
        notes.append(f"  {v.value}: mid={mid} far={far} qty={qty} tick={sp['tick']} lot={sp['lot']} "
                     f"client_order_id={order.client_order_id}")
    return notes


def overlay_lighter_specs(doc: dict[str, Any], details_body: Mapping[str, Any], symbols: list[str]) -> dict[str, Any]:
    """Replace Lighter market_id / tick / lot / min_notional from official orderBookDetails (no mainnet ids)."""
    out = copy.deepcopy(doc)
    specs = parse_lighter_specs(details_body)
    want = {s.upper() for s in symbols}
    for inst in out["instruments"]:
        sym = str(inst["canonical_symbol"]).upper()
        if sym not in want:
            continue
        live = specs.get(sym)
        if live is None:
            raise SystemExit(f"{sym} is not in the Lighter RH testnet orderBookDetails body")
        for lst in inst["listings"]:
            if lst.get("venue") != "lighter":
                continue
            lst["market_id"] = live.market_id
            lst["tick_size"] = format(live.tick_size, "f")
            lst["lot_size"] = format(live.lot_size, "f")
            if live.min_notional is not None:
                lst["min_notional"] = format(live.min_notional, "f")
    return out


def overlay_arcus_specs(doc: dict[str, Any], markets_body: Mapping[str, Any], symbols: list[str]) -> dict[str, Any]:
    """Replace Arcus market_id / tick / lot / min_notional from official testnet /v1/markets."""
    out = copy.deepcopy(doc)
    specs = parse_arcus_specs(markets_body)
    want = {s.upper() for s in symbols}
    for inst in out["instruments"]:
        sym = str(inst["canonical_symbol"]).upper()
        if sym not in want:
            continue
        for lst in inst["listings"]:
            if lst.get("venue") != "arcus":
                continue
            native = str(lst.get("native_symbol") or sym).upper()
            live = specs.get(native) or specs.get(f"{native}-USD") or specs.get(sym)
            if live is None:
                raise SystemExit(f"{native} is not in the Arcus testnet /v1/markets body")
            lst["market_id"] = live.market_id
            lst["tick_size"] = format(live.tick_size, "f")
            lst["lot_size"] = format(live.lot_size, "f")
            if live.min_notional is not None:
                lst["min_notional"] = format(live.min_notional, "f")
    return out


def phase3_note() -> list[str]:
    return ["phase 3 (dry-run): local IOC open/close signatures and 50 bps tick/lot alignment only; "
            "zero network and no venue asserts. Live --phase 3 runs the $20 open/close + OMS + fee print."]


def _run(coro: Any) -> Any:
    if hasattr(coro, "__await__"):
        return asyncio.run(coro)
    return coro


def _wants_dry_run_sign(argv: list[str] | None) -> bool:
    return "--dry-run-sign" in (argv if argv is not None else sys.argv[1:])


def main(argv: list[str] | None = None) -> int:
    install_redaction()
    # --dry-run-sign must not load trader_core/.env or cwd .env (illegal leftover indexes must not leak in).
    if not _wants_dry_run_sign(argv):
        load_dotenv(ROOT / ".env")
        load_dotenv(Path.cwd() / ".env")
    ap = argparse.ArgumentParser(description="Arcus/HL/Lighter TESTNET smoke (use --dry-run-sign to stay offline)")
    ap.add_argument("--venues", default="arcus,lighter", help="comma list: arcus,lighter,hyperliquid")
    ap.add_argument("--symbol", default="BTC")
    ap.add_argument("--q-usd", default="20", help="tiny notional (USD) for live phases")
    ap.add_argument("--dry-run-sign", action="store_true",
                    help="local signature + EnvironmentGuard only; zero network")
    ap.add_argument("--test-dms-kill", action="store_true",
                    help="E2E venue-side auto-cancel: far post-only (no immediate cancel), arm DMS, "
                         "staged wait (window+5s), then poll up to 90s for CANCELED or "
                         "canceled-expired with filled_qty==0, then disarm")
    ap.add_argument("--phase", default="all", choices=("all", "1", "2", "3"),
                    help="1=credentials/DMS arm, 2=far post-only, 3=IOC open/close. "
                         "Phase 3 order terminal-state polls wait up to 20s (place/position "
                         "short polls stay 8s).")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--fetch-public-books", action="store_true",
                    help="GET official TESTNET public books (Lighter RH orderBookDetails / orderBookOrders, "
                         "Arcus /v1/markets + WS baseline or /v1/bbo, HL allMids). "
                         "Default off for --dry-run-sign so tests stay offline.")
    ap.add_argument("--lighter-orderbook-fixture", default=str(DEFAULT_LIGHTER_OBD_FIXTURE),
                    help="Sanitized orderBookDetails JSON used when not fetching")
    ap.add_argument("--arcus-markets-fixture", default=str(DEFAULT_ARCUS_MARKETS_FIXTURE),
                    help="Sanitized Arcus /v1/markets JSON used when not fetching")
    ap.add_argument("--arcus-bbo-fixture", default=str(DEFAULT_ARCUS_BBO_FIXTURE),
                    help="Sanitized Arcus BBO JSON used when not fetching")
    ap.add_argument("--slippage-bps", default=str(int(SLIPPAGE_BPS_DEFAULT)),
                    help="Phase 3 IOC protection in bps around the opposite touch "
                         f"(default {int(SLIPPAGE_BPS_DEFAULT)}; must be positive and "
                         f"<= {int(SLIPPAGE_BPS_MAX)}). Widen on a testnet with a loose spread.")
    args = ap.parse_args(argv)
    try:
        slippage_bps = parse_slippage_bps(args.slippage_bps)
    except ValueError as exc:
        raise SystemExit(f"--slippage-bps: {exc}") from exc

    try:
        guard = EnvironmentGuard("testnet")
    except EnvironmentViolation as exc:
        raise SystemExit(f"EnvironmentGuard refused: {exc}") from exc

    # Prove the hard lock on mainnet hosts (no sockets).
    for v, hosts in TESTNET_HOSTS.items():
        for h in hosts:
            guard.check_endpoint(v, f"https://{h}")
    for bad in sorted(MAINNET_DENIED_HOSTS):
        try:
            # pick a venue; any check should raise
            guard.check_endpoint(VenueId.ARCUS if "arcus" in bad else (
                VenueId.HYPERLIQUID if "hyperliquid" in bad else VenueId.LIGHTER), f"https://{bad}")
            raise SystemExit(f"EnvironmentGuard failed to refuse mainnet host {bad}")
        except EnvironmentViolation:
            pass
    for wss in sorted(MAINNET_DENIED_WSS):
        try:
            guard.check_endpoint(VenueId.LIGHTER, wss)
            raise SystemExit(f"EnvironmentGuard failed to refuse RH mainnet WSS {wss}")
        except EnvironmentViolation:
            pass
    try:
        guard.check_chain_id(VenueId.LIGHTER, 304)
        raise SystemExit("EnvironmentGuard failed to refuse Lighter chain 304")
    except EnvironmentViolation:
        pass
    guard.check_chain_id(VenueId.LIGHTER, TESTNET_CHAIN_ID)

    venues = []
    for name in args.venues.split(","):
        name = name.strip().lower()
        if not name:
            continue
        if name not in VENUE_NAMES:
            raise SystemExit(f"unknown venue {name!r}")
        venues.append(VENUE_NAMES[name])
    if not venues:
        raise SystemExit("no venues")

    dry = bool(args.dry_run_sign)
    fetch_books = (not dry) or bool(args.fetch_public_books)
    clock = SystemClock()
    config_doc = load_config(args.config)
    lighter_src = "fixture"
    details_body: dict[str, Any] | None = None
    if VenueId.LIGHTER in venues or VenueId.HYPERLIQUID in venues:
        if fetch_books and VenueId.LIGHTER in venues:
            details_url = DEFAULT_LIGHTER_PROFILE.rest_url.rstrip("/") + "/api/v1/orderBookDetails"
            details_body = fetch_public_json(details_url, guard=guard)
            lighter_src = details_url
        else:
            fixture = Path(args.lighter_orderbook_fixture)
            details_body = dec_loads(fixture.read_text())
            lighter_src = str(fixture)
        config_doc = overlay_lighter_specs(config_doc, details_body, [args.symbol])
    arcus_markets_src = "fixture"
    arcus_markets_body: dict[str, Any] | None = None
    if VenueId.ARCUS in venues:
        if fetch_books:
            native_guess = "BTC-USD" if args.symbol.upper() == "BTC" else args.symbol
            arcus_markets_body = fetch_markets(guard, ARCUS_REST, native_guess)
            arcus_markets_src = ARCUS_REST.rstrip("/") + "/v1/markets"
        else:
            arcus_markets_body = dec_loads(Path(args.arcus_markets_fixture).read_text())
            arcus_markets_src = str(Path(args.arcus_markets_fixture))
        config_doc = overlay_arcus_specs(config_doc, arcus_markets_body, [args.symbol])
    registry = registry_from_config(config_doc, symbols=[args.symbol])
    adapters: dict[VenueId, Any] = {}
    windows: dict[VenueId, int] = {}
    natives: dict[VenueId, str] = {}
    for v in venues:
        listing = registry.listing(v, args.symbol)
        if listing is None:
            raise SystemExit(f"{args.symbol} is not listed on {v.value}")
        natives[v] = listing.native_symbol
        if v is VenueId.ARCUS:
            sk = env("ARCUS_TESTNET_SK") if not dry or os.environ.get("ARCUS_TESTNET_SK") else None
            if dry and not sk:
                # generate a throwaway in-memory key so dry-run works without a filled .env
                from nacl.signing import SigningKey
                tmp = SigningKey.generate()
                sk, api = bytes(tmp).hex(), bytes(tmp.verify_key).hex()
                addr = "0x" + "11" * 20
            else:
                api = env("ARCUS_TESTNET_API_KEY")
                addr = env("ARCUS_TESTNET_ADDRESS")
            adapters[v] = ArcusExecution(guard, clock, registry, secret_hex=sk, api_key_hex=api,
                                         address=addr, account_index=int(os.environ.get("ARCUS_TESTNET_ACCOUNT_INDEX", "0")),
                                         rest_url=ARCUS_REST, ws_url=ARCUS_WS, dry_run=dry)
            windows[v] = DmsVenueConfig(v).window_ms
        elif v is VenueId.HYPERLIQUID:
            sk = os.environ.get("HL_TESTNET_AGENT_SK")
            if dry and not sk:
                from eth_account import Account
                acct = Account.create()
                sk, acc = acct.key.hex(), acct.address
            else:
                acc = env("HL_TESTNET_ACCOUNT_ADDRESS")
                sk = env("HL_TESTNET_AGENT_SK")
            listing_h = listing
            szd = lot_decimals(listing_h.lot_size)
            asset = parse_asset_index(os.environ.get("HL_TESTNET_ASSET_INDEX", ""))
            if dry and listing_h.native_symbol not in asset:
                # dry-run has no exchange asset map; 0 is only used to exercise the local signer
                asset = {listing_h.native_symbol: 0, **asset}
            adapters[v] = HyperliquidExecution(
                guard, clock, secret_hex=sk, account_address=acc,
                asset_index=asset,
                sz_decimals={listing_h.native_symbol: szd},
                rest_url=HL_REST, ws_url=HL_WS, dry_run=dry)
            windows[v] = DmsVenueConfig(v).window_ms
        else:
            trade_idx = int(os.environ.get("LIGHTER_TESTNET_API_KEY_INDEX", "4"))
            dms_raw = os.environ.get("LIGHTER_TESTNET_DMS_KEY_INDEX", "").strip()
            # Unset DMS index defaults to the trade index (single-key mode).
            dms_idx = int(dms_raw) if dms_raw else trade_idx
            cfg = lighter_dms_config(dms_key_slot=dms_idx, order_key_slot=trade_idx)
            signer: Any
            if dry:
                signer = RecordingSigner()
            else:
                signer_url = os.environ.get("LIGHTER_SIGNER_URL", "").strip()
                signer = LocalHttpLighterSigner(signer_url) if signer_url else OfficialLighterSigner()
            adapters[v] = LighterExecution(
                guard, clock, registry, signer=signer,
                account_index=int(os.environ.get("LIGHTER_TESTNET_ACCOUNT_INDEX", "0")),
                api_key_index=cfg.order_key_slot or 0, dms_key_index=cfg.dms_key_slot or 1,
                rest_url=L_REST, ws_url=L_WS, chain_id=TESTNET_CHAIN_ID, dry_run=dry,
            )
            windows[v] = cfg.window_ms

    notes = [f"dry_run={dry} fetch_public_books={fetch_books} venues={[v.value for v in venues]} "
             f"symbol={args.symbol} q_usd={args.q_usd} slippage_bps={slippage_bps}",
             f"DecisionLoopConfig close_mode default={DecisionLoopConfig().close_mode}",
             f"Lighter deployment default={DEFAULT_LIGHTER_PROFILE.name} rest={L_REST}"]
    now = clock.now_ms()
    # Per-venue TESTNET mids and book specs. Never use a hardcoded mainnet mid / market_id.
    mids: dict[VenueId, Decimal] = {}
    book_specs: dict[VenueId, dict[str, Decimal]] = {}
    tops: dict[VenueId, tuple[Decimal | None, Decimal | None]] = {}
    l_mid: Decimal | None = None
    if details_body is not None:
        l_specs = parse_order_book_details(details_body)
        try:
            l_spec = market_spec_for_symbol(l_specs, args.symbol)
        except KeyError as exc:
            raise SystemExit(str(exc)) from exc
        listing_l = registry.listing(VenueId.LIGHTER, args.symbol)
        if listing_l is not None:
            notes.append(f"Lighter RH specs from {lighter_src}: {args.symbol} market_id={listing_l.market_id} "
                         f"tick={listing_l.tick_size} lot={listing_l.lot_size} (not a mainnet id)")
            if listing_l.market_id in (0, 1) and args.symbol == "BTC":
                raise SystemExit("refusing hardcoded-looking Lighter mainnet market_id for BTC; expected RH testnet id")
        l_mid = l_spec.mark_price
        if fetch_books and VenueId.LIGHTER in venues and l_spec.market_id is not None:
            book_url = (DEFAULT_LIGHTER_PROFILE.rest_url.rstrip("/")
                        + f"/api/v1/orderBookOrders?market_id={l_spec.market_id}&limit=1")
            try:
                top = parse_order_book_top(fetch_public_json(book_url, guard=guard))
                tops[VenueId.LIGHTER] = top
                book_mid = mid_from_top(*top)
                if book_mid is not None:
                    l_mid = book_mid
                    notes.append(f"Lighter RH live book mid={l_mid} (best bid/ask)")
            except Exception as exc:  # noqa: BLE001
                notes.append(f"Lighter orderBookOrders unavailable ({type(exc).__name__}); using mark_price={l_mid}")
        elif not fetch_books and DEFAULT_LIGHTER_BOOK_FIXTURE.is_file() and args.symbol == "BTC":
            top = parse_order_book_top(dec_loads(DEFAULT_LIGHTER_BOOK_FIXTURE.read_text()))
            tops[VenueId.LIGHTER] = top
            book_mid = mid_from_top(*top)
            if book_mid is not None:
                l_mid = book_mid
                notes.append(f"Lighter RH fixture book mid={l_mid} (sanitized orderBookOrders)")
        if VenueId.LIGHTER in venues:
            if l_mid is None:
                raise SystemExit(f"no Lighter testnet mid for {args.symbol} (mark_price missing)")
            mids[VenueId.LIGHTER] = l_mid
            if listing_l is not None:
                book_specs[VenueId.LIGHTER] = book_spec(listing_l, min_base=extra_min_base(l_spec))
    if VenueId.HYPERLIQUID in venues:
        listing_h = registry.listing(VenueId.HYPERLIQUID, args.symbol)
        if fetch_books:
            hl_all = fetch_all_mids(guard, HL_REST)
            coin = natives[VenueId.HYPERLIQUID]
            if coin not in hl_all:
                raise SystemExit(f"HL testnet allMids has no mid for {coin!r}")
            mids[VenueId.HYPERLIQUID] = hl_all[coin]
            notes.append(f"HL testnet allMids {coin}={mids[VenueId.HYPERLIQUID]}")
        else:
            if l_mid is None:
                raise SystemExit("dry-run Hyperliquid mid requires the Lighter RH fixture (no mainnet fallback)")
            mids[VenueId.HYPERLIQUID] = l_mid
            notes.append("dry-run (no fetch): Hyperliquid mid not pulled; using Lighter RH testnet mid "
                         "for signing geometry only (not a mainnet book)")
        if listing_h is not None:
            book_specs[VenueId.HYPERLIQUID] = book_spec(listing_h)
    if VenueId.ARCUS in venues:
        listing_a = registry.listing(VenueId.ARCUS, args.symbol)
        native_a = natives[VenueId.ARCUS]
        if listing_a is not None:
            notes.append(f"Arcus testnet specs from {arcus_markets_src}: {native_a} "
                         f"market_id={listing_a.market_id} tick={listing_a.tick_size} lot={listing_a.lot_size}")
        min_base_a = ZERO
        if arcus_markets_body is not None:
            a_specs = parse_arcus_specs(arcus_markets_body)
            live_a = a_specs.get(native_a) or a_specs.get(f"{args.symbol.upper()}-USD")
            if live_a is not None:
                min_base_a = extra_min_base(live_a)
        if fetch_books:
            mid_a: Decimal | None = None
            try:
                mid_a, top_a = fetch_ws_baseline(guard, ARCUS_WS, native_a)
                notes.append(f"Arcus testnet WS first-frame baseline mid={mid_a} "
                             f"bid={top_a[0]} ask={top_a[1]} (official l2OrderbookUpdates)")
            except Exception as exc:  # noqa: BLE001
                notes.append(f"Arcus public WS baseline unavailable ({type(exc).__name__}: {exc}); "
                             f"falling back to official GET /v1/bbo/{{market}}")
                mid_a, top_a = fetch_bbo(guard, ARCUS_REST, native_a)
                notes.append(f"Arcus testnet official BBO mid={mid_a} bid={top_a[0]} ask={top_a[1]}")
            mids[VenueId.ARCUS] = mid_a
            tops[VenueId.ARCUS] = top_a
        else:
            bbo = dec_loads(Path(args.arcus_bbo_fixture).read_text())
            mid_a = parse_bbo_mid(bbo)
            mids[VenueId.ARCUS] = mid_a
            try:
                tops[VenueId.ARCUS] = parse_bbo_top(bbo)
            except (KeyError, TypeError, ValueError, Exception):  # noqa: BLE001
                pass
            notes.append(f"Arcus testnet fixture BBO mid={mid_a} (sanitized official shape; not a mainnet book)")
        if listing_a is not None:
            book_specs[VenueId.ARCUS] = book_spec(listing_a, min_base=min_base_a)
    q_usd = Decimal(args.q_usd)

    phases = {"1", "2", "3"} if args.phase == "all" else {args.phase}

    async def _aclose_all() -> None:
        for ad in adapters.values():
            close = getattr(ad, "aclose", None)
            if close is not None:
                await close()

    async def _run_live() -> None:
        """Single event loop for every live phase so aiohttp sessions stay on one loop."""
        try:
            if "1" in phases:
                for v, ad in adapters.items():
                    bals = await ad.query_balances()
                    poss = await ad.query_positions()
                    ack = await ad.set_dead_man_switch(clock.now_ms() + windows[v])
                    notes.append(f"  {v.value}: balances={bals} positions={poss} dms={ack}")
            if "2" in phases and not args.test_dms_kill:
                notes.extend(await phase2_place(adapters, args.symbol, natives, q_usd, mids, book_specs, now,
                                                dry=False))
            if args.test_dms_kill:
                notes.extend(await run_dms_kill(adapters, args.symbol, natives, q_usd, mids, book_specs,
                                                windows, clock, dry=False))
            if "3" in phases:
                notes.extend(await run_phase3_roundtrip(adapters, args.symbol, natives, q_usd, mids, book_specs,
                                                        tops, clock, dry=False, slippage_bps=slippage_bps))
        finally:
            await _aclose_all()

    if dry:
        if "1" in phases:
            notes += phase1_dry(adapters, windows, now)
        if "2" in phases and not args.test_dms_kill:
            notes += _run(phase2_place(adapters, args.symbol, natives, q_usd, mids, book_specs, now, dry=True))
        if args.test_dms_kill:
            notes += _run(run_dms_kill(adapters, args.symbol, natives, q_usd, mids, book_specs,
                                       windows, clock, dry=True))
        if "3" in phases:
            notes += phase3_note()
            notes += _run(run_phase3_roundtrip(adapters, args.symbol, natives, q_usd, mids, book_specs,
                                               tops, clock, dry=True, slippage_bps=slippage_bps))
    else:
        try:
            asyncio.run(_run_live())
        except OfficialSignerNotAvailable as exc:
            notes.append(f"Lighter official signer unavailable: {exc}")
            for line in notes:
                print(line)
            return 2
        except SmokeCheckError as exc:
            notes.append(f"smoke check failed: {exc}")
            for line in notes:
                print(line)
            return 1

    for line in notes:
        print(line)
    print("ok" if dry else "live-path-recorded")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
