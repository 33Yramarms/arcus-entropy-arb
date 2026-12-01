"""Sprint 4B OMS unit tests: transition table, write-ahead, rollback-and-refuse, risk gate, ids, nonces, SQLite."""
from __future__ import annotations

import sqlite3
import threading
from decimal import Decimal
from pathlib import Path

import pytest

from trader_core.clock import FakeClock
from trader_core.models import RiskDecision, Side, VenueId
from trader_core.oms import (CURSOR_LIGHTER_COI, CURSOR_LIGHTER_NONCE, LEGAL_TRANSITIONS, LIGHTER_MAX_CLIENT_ORDER_INDEX,
                             PERSISTED_STATES, TERMINAL, EventKind, ExchangeEvent, FillReport, IllegalTransition,
                             LegRole, MemoryOmsStore, NonceAllocator, OrderManager, OrderRequest, OrderStatus,
                             OrderType, QueryResult, RiskNotApproved, SingleWriterViolation, TimeInForce,
                             VenueOrderState, lighter_order_expiry, make_client_order_id)
from trader_core.oms_store import OmsSchemaError, SqliteOmsStore

D = Decimal
T0 = 1_800_000_000_000
S = OrderStatus
A, H, L = VenueId.ARCUS, VenueId.HYPERLIQUID, VenueId.LIGHTER


class RecGateway:
    """Records submits / cancels together with what the store held at that instant (write-ahead proof)."""

    def __init__(self, store) -> None:  # noqa: ANN001
        self.store = store
        self.submitted: list[tuple[str, OrderStatus | None]] = []
        self.canceled: list[str] = []
        self.answer: QueryResult = QueryResult(None)
        self.events: list[ExchangeEvent] = []

    def _stored(self, coid: str) -> OrderStatus | None:
        return next((o.status for o in self.store.load().orders if o.client_order_id == coid), None)

    def submit(self, order) -> None:  # noqa: ANN001
        self.submitted.append((order.client_order_id, self._stored(order.client_order_id)))

    def cancel(self, order) -> None:  # noqa: ANN001
        self.canceled.append(order.client_order_id)

    def query(self, venue, coid):  # noqa: ANN001, ANN201
        return self.answer

    def poll(self, now_ms):  # noqa: ANN001, ANN201
        out, self.events = self.events, []
        return out


def req(venue: VenueId = A, intent: str = "i1", leg: int = 0, qty: str = "1", tif: TimeInForce = TimeInForce.IOC,
        role: LegRole = LegRole.PRIMARY) -> OrderRequest:
    return OrderRequest(intent, f"g-{intent}", role, leg, 0, venue, "NVDA", "NVDA", Side.BUY, D(qty), D("100"),
                        OrderType.LIMIT, tif, risk_ref=intent)


def ok(intent: str = "i1", ts: int = T0) -> RiskDecision:
    return RiskDecision(intent, True, (), ts)


def rig(store=None):  # noqa: ANN001, ANN201
    store = store if store is not None else MemoryOmsStore()
    clock = FakeClock(T0)
    gw = RecGateway(store)
    return OrderManager(store, clock, gw), store, gw, clock


# ------------------------------------------------------------------ transition table
def test_ten_persisted_states_and_terminal_states_have_no_exit() -> None:
    assert len(PERSISTED_STATES) == 10 and S.PENDING_RESERVE not in PERSISTED_STATES
    assert set(LEGAL_TRANSITIONS) == set(OrderStatus)
    for t in TERMINAL:
        assert LEGAL_TRANSITIONS[t] == frozenset()


def test_check_transition_matches_the_table_exhaustively() -> None:
    for src in OrderStatus:
        for dst in OrderStatus:
            if dst in LEGAL_TRANSITIONS[src]:
                OrderManager.check_transition(src, dst)
            else:
                with pytest.raises(IllegalTransition):
                    OrderManager.check_transition(src, dst)


@pytest.mark.parametrize("src,dst", [(S.FILLED, S.ACKED), (S.RESERVED, S.FILLED), (S.CANCELED, S.CANCELING),
                                     (S.PENDING_RESERVE, S.SUBMITTING), (S.REJECTED, S.UNKNOWN_RECONCILING),
                                     (S.PARTIALLY_FILLED, S.ACKED)])
def test_illegal_examples(src: OrderStatus, dst: OrderStatus) -> None:
    with pytest.raises(IllegalTransition):
        OrderManager.check_transition(src, dst)


# ------------------------------------------------------------------ write-ahead + rollback
@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_write_ahead_reserved_then_submitting_before_any_send(kind: str, tmp_path: Path) -> None:
    store = MemoryOmsStore() if kind == "memory" else SqliteOmsStore(tmp_path / "oms.sqlite").open()
    oms, store, gw, _ = rig(store)
    r = oms.reserve(req(L), ok())
    assert r.ok and gw.submitted == []
    assert [o.status for o in store.load().orders] == [S.RESERVED]           # durable before anything is sent
    assert store.load().cursors[CURSOR_LIGHTER_COI] == 1
    assert oms.submit(r.order.client_order_id)
    assert gw.submitted == [(r.order.client_order_id, S.SUBMITTING)]          # gateway saw SUBMITTING already on disk
    assert store.load().cursors[CURSOR_LIGHTER_NONCE] == 1


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_persist_failure_rolls_back_and_refuses_to_send(kind: str, tmp_path: Path) -> None:
    store = MemoryOmsStore() if kind == "memory" else SqliteOmsStore(tmp_path / "oms.sqlite").open()
    oms, store, gw, _ = rig(store)
    store.fail_next = 1
    r = oms.reserve(req(L), ok())
    assert not r.ok and "persist_failed" in r.reason and "NOT sent" in r.reason
    assert oms.orders() == () and store.load().orders == () and gw.submitted == []
    assert CURSOR_LIGHTER_COI not in store.load().cursors and oms.coi.last == 0   # cursor untouched
    r = oms.reserve(req(L), ok())                                              # retry works, same coi
    assert r.ok and r.order.client_order_index == 1
    store.fail_next = 1
    assert oms.submit(r.order.client_order_id) is False                       # SUBMITTING not durable -> not sent
    assert gw.submitted == [] and oms.get(r.order.client_order_id).status is S.RESERVED
    assert oms.nonce.last == 0 and CURSOR_LIGHTER_NONCE not in store.load().cursors
    assert oms.submit(r.order.client_order_id) and oms.get(r.order.client_order_id).nonce == 1


# ------------------------------------------------------------------ risk gate
def test_reserve_requires_a_fresh_matching_approved_decision() -> None:
    oms, store, gw, clock = rig()
    with pytest.raises(RiskNotApproved):
        oms.reserve(req(), None)  # type: ignore[arg-type]
    with pytest.raises(RiskNotApproved):
        oms.reserve(req(), RiskDecision("i1", False, ("KILL_SWITCH",), T0))
    with pytest.raises(RiskNotApproved):
        oms.reserve(req(), ok("other"))
    clock.advance(1_001)
    with pytest.raises(RiskNotApproved):
        oms.reserve(req(), ok(ts=T0))                                          # stale (> max_decision_age 1 s)
    with pytest.raises(RiskNotApproved):
        oms.reserve(req(), ok(ts=clock.now_ms() + 5))                          # from the future
    assert store.load().orders == () and gw.submitted == []


# ------------------------------------------------------------------ ids
def test_client_order_id_deterministic_idempotent_and_venue_formatted() -> None:
    oms, store, _, _ = rig()
    a = make_client_order_id(req(A))
    assert a == make_client_order_id(req(A)) and a != make_client_order_id(req(A, leg=1))
    assert a.startswith("tc") and len(a) <= 36                                 # Arcus clientId maxLength 36
    h = make_client_order_id(req(H))
    assert h.startswith("0x") and len(h) == 34 and int(h, 16) < 2 ** 128      # HL cloid: 128-bit hex
    r1, r2 = oms.reserve(req(A), ok()), oms.reserve(req(A), ok())
    assert r1.order.client_order_id == r2.order.client_order_id and r2.existing
    assert len(store.load().orders) == 1


def test_lighter_client_order_index_strictly_increasing_and_capped() -> None:
    oms, _, _, _ = rig()
    idx = [oms.reserve(req(L, leg=i), ok()).order.client_order_index for i in range(5)]
    assert idx == [1, 2, 3, 4, 5]
    store = MemoryOmsStore()
    store.cursors[CURSOR_LIGHTER_COI] = LIGHTER_MAX_CLIENT_ORDER_INDEX
    oms2, store2, gw2, _ = rig(store)
    r = oms2.reserve(req(L), ok())
    assert not r.ok and "exhausted" in r.reason and store2.load().orders == ()
    assert oms2.reserve(req(A), ok()).ok                                      # other venues unaffected


def test_nonce_allocator_monotonic_and_rewind_guard() -> None:
    n = NonceAllocator(10)
    assert n.peek_next() == 11 and n.peek_next() == 11                         # peek does not consume
    n.confirm(11)
    with pytest.raises(ValueError):
        n.confirm(11)
    assert n.rewind_to(12, in_flight_nonces=[11]) is True and n.last == 11
    assert n.rewind_to(11, in_flight_nonces=[11]) is False and n.last == 11   # 11 may still execute: never reuse
    with pytest.raises(OverflowError):
        NonceAllocator(2 ** 48 - 1).peek_next()


def test_create_and_cancel_share_one_strictly_increasing_lighter_nonce_stream() -> None:
    oms, _, gw, clock = rig()
    a = oms.reserve(req(L, tif=TimeInForce.POST_ONLY), ok()).order.client_order_id
    b = oms.reserve(req(L, leg=1, tif=TimeInForce.POST_ONLY), ok()).order.client_order_id
    oms.submit(a)
    oms.submit(b)
    for c in (a, b):
        oms.on_event(ExchangeEvent(EventKind.ACK, L, c, clock.now_ms()))
    assert oms.request_cancel(a)
    nonces = [oms.get(a).nonce, oms.get(b).nonce, oms.get(a).cancel_nonce]
    assert nonces == [1, 2, 3]


# ------------------------------------------------------------------ fills
def test_overfill_is_refused_and_fill_after_terminal_flagged() -> None:
    oms, store, _, clock = rig()
    c = oms.reserve(req(A), ok()).order.client_order_id
    oms.submit(c)
    oms.apply_fill(FillReport(A, "t1", c, D("1"), D("100"), D("0"), "taker", clock.now_ms()))
    assert oms.get(c).status is S.FILLED
    with pytest.raises(IllegalTransition):
        oms.apply_fill(FillReport(A, "t2", c, D("0.5"), D("100"), D("0"), "taker", clock.now_ms()))
    assert len(store.load().fills) == 1 and any("overfills" in a for a in oms.anomalies)


def test_reconcile_never_invents_filled_without_the_fills() -> None:
    oms, _, gw, clock = rig()
    c = oms.reserve(req(A), ok()).order.client_order_id
    oms.submit(c)
    clock.advance(2_001)
    oms.check_timeouts()
    assert oms.get(c).status is S.UNKNOWN_RECONCILING
    gw.answer = QueryResult(VenueOrderState(c, S.FILLED, D("1"), (), "x1", "filled"))
    assert oms.reconcile(c).status is S.UNKNOWN_RECONCILING and any("venue FILLED" in a for a in oms.anomalies)
    fill = FillReport(A, "t1", c, D("1"), D("100"), D("0"), "taker", clock.now_ms())
    gw.answer = QueryResult(VenueOrderState(c, S.FILLED, D("1"), (fill,), "x1", "filled"))
    assert oms.reconcile(c).status is S.FILLED and gw.submitted == [(c, S.SUBMITTING)]   # never re-sent


# ------------------------------------------------------------------ SQLite store
def test_sqlite_pragmas_and_busy_timeout_cap(tmp_path: Path) -> None:
    st = SqliteOmsStore(tmp_path / "o.sqlite").open()
    p = st.pragmas()
    assert p["journal_mode"] == "wal" and p["synchronous"] == 2 and p["foreign_keys"] == 1
    assert p["busy_timeout"] <= 2000
    with pytest.raises(ValueError):
        SqliteOmsStore(tmp_path / "x.sqlite", busy_timeout_ms=2001)
    st.close()


def test_sqlite_schema_version_mismatch_refuses_to_open(tmp_path: Path) -> None:
    path = tmp_path / "o.sqlite"
    SqliteOmsStore(path).open().close()
    c = sqlite3.connect(path)
    c.execute("UPDATE oms_meta SET value='99' WHERE key='schema_version'")
    c.commit()
    c.close()
    with pytest.raises(OmsSchemaError):
        SqliteOmsStore(path).open()


def test_single_writer_guard() -> None:
    oms, _, _, _ = rig()
    err: list[BaseException] = []

    def other() -> None:
        try:
            oms.reserve(req(), ok())
        except BaseException as exc:  # noqa: BLE001
            err.append(exc)

    t = threading.Thread(target=other)
    t.start()
    t.join()
    assert len(err) == 1 and isinstance(err[0], SingleWriterViolation)


def test_lighter_order_expiry_rules() -> None:
    from trader_core.oms import (LIGHTER_MAX_ORDER_EXPIRY_PERIOD_MS, LIGHTER_MIN_ORDER_EXPIRY_PERIOD_MS,
                                 LIGHTER_SAFE_ORDER_EXPIRY_PERIOD_MS)
    assert lighter_order_expiry(TimeInForce.IOC, T0) == 0
    assert lighter_order_expiry(TimeInForce.GTT, T0) == T0 + 600_000
    assert lighter_order_expiry(TimeInForce.POST_ONLY, T0, ahead_ms=LIGHTER_MIN_ORDER_EXPIRY_PERIOD_MS) == T0 + 300_000
    assert lighter_order_expiry(TimeInForce.GTT, T0, ahead_ms=LIGHTER_SAFE_ORDER_EXPIRY_PERIOD_MS) == T0 + 28 * 86_400_000
    assert lighter_order_expiry(TimeInForce.GTT, T0, ahead_ms=LIGHTER_MAX_ORDER_EXPIRY_PERIOD_MS) == T0 + 30 * 86_400_000
    with pytest.raises(ValueError):
        lighter_order_expiry(TimeInForce.POST_ONLY, T0, ahead_ms=299_999)
    with pytest.raises(ValueError):
        lighter_order_expiry(TimeInForce.GTT, T0, ahead_ms=30 * 86_400_000 + 1)


def test_coordinator_lighter_expiry_ahead_stays_in_safe_window() -> None:
    from trader_core.coordinator import CoordinatorConfig
    from trader_core.oms import LIGHTER_MIN_ORDER_EXPIRY_PERIOD_MS, LIGHTER_SAFE_ORDER_EXPIRY_PERIOD_MS
    assert CoordinatorConfig().lighter_expiry_ahead_ms == 600_000
    CoordinatorConfig(lighter_expiry_ahead_ms=LIGHTER_MIN_ORDER_EXPIRY_PERIOD_MS)
    CoordinatorConfig(lighter_expiry_ahead_ms=LIGHTER_SAFE_ORDER_EXPIRY_PERIOD_MS)
    with pytest.raises(ValueError, match="28 days"):
        CoordinatorConfig(lighter_expiry_ahead_ms=299_999)
    with pytest.raises(ValueError, match="28 days"):
        CoordinatorConfig(lighter_expiry_ahead_ms=LIGHTER_SAFE_ORDER_EXPIRY_PERIOD_MS + 1)
    with pytest.raises(ValueError, match="28 days"):
        CoordinatorConfig(lighter_expiry_ahead_ms=40 * 86_400_000)
