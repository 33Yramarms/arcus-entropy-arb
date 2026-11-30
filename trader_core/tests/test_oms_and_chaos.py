"""Sprint 4B chaos / fault-injection suite — 7 scenarios, all deterministic on FakeClock (no sleep, no network).

Everything here is PAPER (simulated) execution against the visible test books."""
from __future__ import annotations

from decimal import Decimal

import pytest

from conftest import T0, lighter_upd
from paper_harness import A, H, L, Rig
from trader_core.coordinator import CoordinatorConfig, GroupStatus
from trader_core.models import PAIR_ARCUS_HL, PAIR_ARCUS_LIGHTER, PAIR_HL_LIGHTER, ExecutionMode, VenueHealth
from trader_core.oms import (CURSOR_LIGHTER_COI, CURSOR_LIGHTER_NONCE, FillReport, LegRole, OrderManager, OrderStatus)
from trader_core.oms_store import SqliteOmsStore
from trader_core.coordinator import PairCoordinator

D = Decimal
MT_A = ExecutionMode.MAKER_A_TAKER_B           # ARCUS↔LIGHTER: Arcus post-only maker, Lighter taker hedge
MT_B = ExecutionMode.MAKER_B_TAKER_A           # ARCUS↔LIGHTER: Lighter post-only maker, Arcus taker hedge


def _group(r: Rig):  # noqa: ANN202
    return list(r.co.groups.values())[-1]


def _role(r: Rig, g, role: LegRole):  # noqa: ANN001, ANN202
    return [o for o in r.oms.orders_for_group(g.group_id) if o.request.role is role]


def _lighter_nvda(r: Rig, bids=None, asks=None) -> None:  # noqa: ANN001
    n = r.w.lighter_nonce[110]
    r.w.lighter_nonce[110] = n + 3
    r.w.agg.on_message(L, lighter_upd(110, n, n + 3, bids, asks))


# ------------------------------------------------------------------------------------------------ 1
def test_chaos_1_duplicate_fill_reports_replayed_3x_count_once() -> None:
    r = Rig()
    r.ex.duplicate_fill_reports = 3                       # every fill report delivered three times
    opp = r.opp("BTC", PAIR_ARCUS_HL, H)
    assert r.co.open(opp).approved
    r.run(2_000)
    g = _group(r)
    legs = _role(r, g, LegRole.PRIMARY)
    assert g.status is GroupStatus.OPEN and all(o.status is OrderStatus.FILLED for o in legs)
    assert all(o.filled_qty == opp.base_qty for o in legs)
    assert r.oms.positions.qty(H, "BTC") == opp.base_qty and r.oms.positions.qty(A, "BTC") == -opp.base_qty
    assert len(r.store.fills) == len(r.ex.all_fills)       # unique (venue, trade_id) rows only
    # direct replay of an already-applied fill at the OMS boundary: no double count
    f = r.ex.all_fills[0]
    for _ in range(3):
        u = r.oms.apply_fill(f)
        assert u is not None and u.duplicate_fill
    assert r.oms.positions.qty(H, "BTC") == opp.base_qty
    assert sum(1 for p in r.oms.positions.views() if p.fills) == 2 and all(p.fills == 1 for p in r.oms.positions.views())


# ------------------------------------------------------------------------------------------------ 2
def test_chaos_2a_ack_timeout_query_first_found_filled_no_resend() -> None:
    r = Rig()
    r.ex.drop_reports_next(A)                             # Arcus leg executes, every report is lost
    opp = r.opp("BTC", PAIR_ARCUS_HL, H)
    r.co.open(opp)
    r.run(2_100)                                          # > ack timeout 2 000 ms
    g = _group(r)
    arcus = [o for o in _role(r, g, LegRole.PRIMARY) if o.venue is A][0]
    assert r.ex.queries >= 1                              # it asked the venue first
    assert arcus.status is OrderStatus.FILLED and arcus.filled_qty == opp.base_qty    # fills recovered by query
    trail = [(f, t) for c, _ts, f, t, _d in r.store.events if c == arcus.client_order_id]
    assert ("SUBMITTING", "UNKNOWN_RECONCILING") in trail and ("UNKNOWN_RECONCILING", "FILLED") in trail
    r.run(3_000)
    assert r.ex.received[A] == 1 and r.ex.accepted[A] == 1  # zero duplicate orders
    assert g.status is GroupStatus.OPEN and r.co.exposure(g) == 0
    assert not _role(r, g, LegRole.REPAIR)


def test_chaos_2b_request_lost_proven_absent_then_single_repair() -> None:
    r = Rig()
    r.ex.drop_next_requests(A)                            # the Arcus leg never reaches the venue
    opp = r.opp("BTC", PAIR_ARCUS_HL, H)
    r.co.open(opp)
    r.run(4_000)
    g = _group(r)
    arcus = [o for o in _role(r, g, LegRole.PRIMARY) if o.venue is A][0]
    assert arcus.status is OrderStatus.UNKNOWN_RECONCILING   # inside the not-found grace: still asking, not resending
    assert r.ex.received[A] == 1 and r.ex.accepted[A] == 0
    r.run(3_000)
    assert arcus.status is not OrderStatus.REJECTED
    arcus = r.oms.get(arcus.client_order_id)
    assert arcus.status is OrderStatus.REJECTED and arcus.reason.startswith("not found")
    rep = _role(r, g, LegRole.REPAIR)
    assert len(rep) == 1 and rep[0].venue is A and rep[0].status is OrderStatus.FILLED
    assert r.ex.accepted[A] == 1                          # exactly one Arcus order ever executed
    assert g.status is GroupStatus.OPEN and r.co.exposure(g) == 0


# ------------------------------------------------------------------------------------------------ 3
def test_chaos_3_primary_40pct_then_cancel_hedge_exactly_40pct() -> None:
    r = Rig(cfg=CoordinatorConfig(maker_timeout_ms=3_000))
    opp = r.opp("NVDA", PAIR_ARCUS_LIGHTER, A, MT_A)
    assert opp.base_qty == D("0.500")
    r.co.open(opp)
    r.run(50)
    prim = r.ex.resting()[0]
    r.ex.force_fill(prim, D("0.2"))                       # 40 %
    r.run(5_000)                                          # hedge + maker timeout cancel + settle
    g = _group(r)
    p = _role(r, g, LegRole.PRIMARY)[0]
    hedges = _role(r, g, LegRole.HEDGE)
    assert p.status is OrderStatus.CANCELED and p.filled_qty == D("0.2")
    assert len(hedges) == 1 and hedges[0].request.qty == D("0.2") and hedges[0].filled_qty == D("0.2")
    assert r.co.hedge_accounting(g) == (D("0.2"), D("0.2"))
    assert r.oms.positions.net_base("NVDA") == 0 and r.co.exposure(g) == 0
    assert g.status is GroupStatus.OPEN


# ------------------------------------------------------------------------------------------------ 4
def test_chaos_4a_hedge_rejected_emergency_flatten_and_pair_pause() -> None:
    r = Rig()
    r.ex.reject_next(L, "21120 not enough margin")
    opp = r.opp("NVDA", PAIR_ARCUS_LIGHTER, A, MT_A)
    r.co.open(opp)
    r.run(50)
    r.ex.force_fill(r.ex.resting()[0], D("0.3"))
    r.run(3_000)
    g = _group(r)
    hedge = _role(r, g, LegRole.HEDGE)[0]
    emerg = _role(r, g, LegRole.EMERGENCY)
    assert hedge.status is OrderStatus.REJECTED
    assert len(emerg) == 1 and emerg[0].venue is A and emerg[0].request.reduce_only
    assert emerg[0].request.side.value == "SELL" and emerg[0].filled_qty == D("0.3")
    assert r.oms.positions.qty(A, "NVDA") == 0 and r.co.exposure(g) == 0
    assert _role(r, g, LegRole.PRIMARY)[0].status is OrderStatus.CANCELED     # primary pulled
    assert g.status is GroupStatus.FLATTENED and r.co.hedge_failures == 1
    assert not r.risk.kill_switch.engaged
    again = r.co.open(r.opp("NVDA", PAIR_ARCUS_LIGHTER, A, MT_A))
    assert not again.approved and "PAIR_PAUSED" in again.decision.reject_reasons
    assert r.co.open(r.opp("NVDA", PAIR_ARCUS_HL, A)).approved                  # other pairs unaffected


def test_chaos_4b_hedge_slippage_bound_exceeded_emergency_flatten() -> None:
    r = Rig()
    opp = r.opp("NVDA", PAIR_ARCUS_LIGHTER, A, MT_A)
    r.co.open(opp)
    r.run(50)
    # Lighter bids collapse 30 bps below the opportunity's hedge price before the maker fill arrives
    _lighter_nvda(r, bids=[(f"{D('999.99') - D('0.01') * i}", "0") for i in range(5)] + [("997.00", "50")])
    r.ex.force_fill(r.ex.resting()[0], D("0.5"))
    r.run(2_000)
    g = _group(r)
    assert not _role(r, g, LegRole.HEDGE)                 # no hedge sent through a 30 bps hole
    emerg = _role(r, g, LegRole.EMERGENCY)
    assert len(emerg) == 1 and emerg[0].filled_qty == D("0.5") and r.co.exposure(g) == 0
    assert any("slippage" in e[3] for e in r.co.events if e[2] == "one_leg_failure")
    assert r.risk.pair_pause_reason("NVDA", PAIR_ARCUS_LIGHTER) is not None


def test_chaos_4c_flatten_also_rejected_engages_global_kill_switch() -> None:
    r = Rig()
    r.ex.reject_next(L, "rejected")
    opp = r.opp("NVDA", PAIR_ARCUS_LIGHTER, A, MT_A)
    r.co.open(opp)
    r.run(50)
    r.ex.reject_next(A, "rejected")                       # the emergency flatten on Arcus fails too
    r.ex.force_fill(r.ex.resting()[0], D("0.5"))
    r.run(3_000)
    assert r.risk.kill_switch.engaged
    res = r.co.open(r.opp("BTC", PAIR_ARCUS_HL, H))
    assert not res.approved and res.decision.reject_reasons[0] == "KILL_SWITCH"


def test_chaos_4d_second_one_leg_failure_trips_kill_switch() -> None:
    r = Rig(cfg=CoordinatorConfig(max_hedge_failures=2))
    for sym, pair, buy in (("NVDA", PAIR_ARCUS_LIGHTER, A), ("BTC", PAIR_ARCUS_LIGHTER, A)):
        r.ex.reject_next(L, "rejected")
        r.co.open(r.opp(sym, pair, buy, MT_A))
        r.run(50)
        r.ex.force_fill(r.ex.resting()[0], D("0.004") if sym == "BTC" else D("0.5"))
        r.run(2_000)
    assert r.co.hedge_failures == 2 and r.risk.kill_switch.engaged
    assert r.oms.positions.net_base("NVDA") == 0 and r.oms.positions.qty(A, "BTC") == 0


# ------------------------------------------------------------------------------------------------ 5
def test_chaos_5_kill_restart_recovers_orders_positions_nonce_no_double_hedge(tmp_path) -> None:  # noqa: ANN001
    path = tmp_path / "oms.sqlite"
    store = SqliteOmsStore(path).open()
    r = Rig(store=store)
    opp = r.opp("NVDA", PAIR_ARCUS_LIGHTER, A, MT_A)
    r.co.open(opp)
    r.run(50)
    r.ex.force_fill(r.ex.resting()[0], D("0.2"))
    r.run(15)                                             # fill report (10 ms) -> hedge SUBMITTING to Lighter
    g = _group(r)
    hedge = _role(r, g, LegRole.HEDGE)[0]
    assert hedge.status is OrderStatus.SUBMITTING and hedge.nonce == 1 and hedge.client_order_index == 1
    assert r.ex.received[L] == 1
    store.kill()                                          # process killed: no close, no checkpoint
    del r.oms, r.co

    store2 = SqliteOmsStore(path).open()                  # restart: SQLite recovers committed txs from the WAL
    oms2 = OrderManager.recover_from_store(store2, r.w.clock, r.ex)
    co2 = PairCoordinator(oms2, r.risk, r.w.registry, r.w.clock, r.w.agg.state)
    co2.recover()
    h2 = oms2.get(hedge.client_order_id)
    assert h2.status is OrderStatus.UNKNOWN_RECONCILING and "recovered from SUBMITTING" in h2.reason
    assert oms2.positions.qty(A, "NVDA") == D("0.2")       # rebuilt from the fills table
    assert oms2.nonce.last == 1 and oms2.coi.last == 1
    assert store2.load().cursors[CURSOR_LIGHTER_NONCE] == 1 and store2.load().cursors[CURSOR_LIGHTER_COI] == 1
    r.oms, r.co = oms2, co2
    r.run(3_000)
    g2 = co2.groups[g.group_id]
    hedges = [o for o in oms2.orders_for_group(g.group_id) if o.request.role is LegRole.HEDGE]
    assert len(hedges) == 1 and hedges[0].filled_qty == D("0.2")      # no duplicate hedge
    assert r.ex.received[L] == 1
    assert oms2.positions.net_base("NVDA") == 0 and co2.exposure(g2) == 0
    # the next Lighter order continues both cursors (never re-uses a nonce / client_order_index)
    res = co2.open(r.opp("NVDA", PAIR_HL_LIGHTER, H))
    assert res.approved
    lt = [o for o in oms2.orders_for_group(res.group_id) if o.venue is L][0]
    assert lt.nonce == 2 and lt.client_order_index == 2
    store2.close()


# ------------------------------------------------------------------------------------------------ 6
@pytest.mark.parametrize("tier", ["standard", "premium"])
def test_chaos_6_lighter_cancel_speed_bump_race_fill_then_immediate_hedge(tier: str) -> None:
    r = Rig(lighter_tier=tier, cfg=CoordinatorConfig(maker_timeout_ms=1_000))
    opp = r.opp("NVDA", PAIR_ARCUS_LIGHTER, L, MT_B)     # Lighter post-only buy @ 999.99, Arcus taker hedge
    r.co.open(opp)
    r.run(1_000)                                          # maker timeout -> cancel sent at T0 + 1000
    g = _group(r)
    prim = _role(r, g, LegRole.PRIMARY)[0]
    assert prim.status is OrderStatus.CANCELING and prim.cancel_nonce == 2
    r.run(200)                                            # T0 + 1200: inside Standard's 300 ms cancel bump
    _lighter_nvda(r, bids=[("999.99", "0")], asks=[("999.99", "5")])   # someone sells through our bid
    r.run(1_500)
    prim = r.oms.get(prim.client_order_id)
    hedges = _role(r, g, LegRole.HEDGE)
    if tier == "standard":                                # cancel executes at 1000+153+300 = 1453 > 1200: too late
        assert prim.status is OrderStatus.FILLED and prim.filled_qty == opp.base_qty
        assert r.ex.cancels_lost_race == 1
        assert len(hedges) == 1 and hedges[0].venue is A and hedges[0].filled_qty == opp.base_qty
        assert hedges[0].submitted_ms is not None and hedges[0].submitted_ms < T0 + 1_453   # hedged immediately
        assert g.status is GroupStatus.OPEN and r.co.exposure(g) == 0
    else:                                                 # Premium cancel bump 0 ms: cancelled at 1153 < 1200
        assert prim.status is OrderStatus.CANCELED and prim.filled_qty == 0
        assert not hedges and g.status is GroupStatus.ABORTED
    assert r.oms.positions.net_base("NVDA") == 0


# ------------------------------------------------------------------------------------------------ 7
def test_chaos_7_lighter_disconnect_isolates_lighter_pairs_only() -> None:
    r = Rig()
    hedged = r.opp("BTC", PAIR_ARCUS_LIGHTER, A)          # an already open (hedged) Arcus↔Lighter pair
    r.co.open(hedged)
    r.run(1_500)
    g_open = _group(r)
    assert g_open.status is GroupStatus.OPEN
    pending = r.opp("NVDA", PAIR_ARCUS_LIGHTER, A, MT_A)  # resting Arcus maker waiting for a Lighter hedge
    r.co.open(pending)
    r.run(50)
    g_mt = _group(r)
    later_al = r.opp("NVDA", PAIR_ARCUS_LIGHTER, A)       # intents prepared before the disconnect
    later_hl = r.opp("NVDA", PAIR_HL_LIGHTER, H)
    r.ex.force_fill(r.ex.resting()[0], D("0.1"))          # a maker fill is on its way when Lighter drops
    r.w.agg.on_disconnected(L, "socket closed")
    r.ex.set_down(L)
    r.run(3_000, skip={L})
    st = r.w.agg.state()
    assert st.leg_health(L, "NVDA") is VenueHealth.UNHEALTHY
    for opp in (later_al, later_hl):                      # new opens on both Lighter pairs refused
        res = r.co.open(opp)
        assert not res.approved and "VENUE_UNHEALTHY" in res.decision.reject_reasons
    # open-position risk keeps running: the pending maker was pulled and its unhedged fill flattened on Arcus
    p = _role(r, g_mt, LegRole.PRIMARY)[0]
    assert p.status is OrderStatus.CANCELED and p.filled_qty == D("0.1")
    assert _role(r, g_mt, LegRole.EMERGENCY)[0].filled_qty == D("0.1") and r.co.exposure(g_mt) == 0
    assert g_open.status is GroupStatus.OPEN and r.co.exposure(g_open) == 0
    pf = r.co.portfolio()                                 # still computed (cached Lighter mark)
    assert pf.venue_gross_usd[L] > 0
    # Arcus↔HL unaffected: evaluates, passes risk, fills
    ok = r.co.open(r.opp("BTC", PAIR_ARCUS_HL, H))
    assert ok.approved
    r.run(2_000, skip={L})
    assert r.co.groups[ok.group_id].status is GroupStatus.OPEN
    from trader_core.evaluator import evaluate_all
    res = evaluate_all(r.w.agg.state(), r.w.registry, [D(500)])
    assert {p for _s, p, _w in res.masked} == {PAIR_ARCUS_LIGHTER, PAIR_HL_LIGHTER}
    assert res.pairs_with_output("BTC") == frozenset({PAIR_ARCUS_HL})


def test_fill_report_model_is_decimal() -> None:
    with pytest.raises(TypeError):
        FillReport(A, "t", "c", 1.0, D(1), D(0), "taker", 0)          # type: ignore[arg-type]
