"""Sprint 4B coordinator: risk gate is mandatory, dual flow + repair, close flow, never-over-hedge property. PAPER."""
from __future__ import annotations

import random
from decimal import Decimal

import pytest

from paper_harness import A, H, Rig
from trader_core.coordinator import GroupStatus, HedgeInvariantViolation
from trader_core.models import PAIR_ARCUS_HL, PAIR_ARCUS_LIGHTER, ExecutionMode
from trader_core.oms import LegRole, OrderStatus
from trader_core.risk import RejectCode

D = Decimal
MT_A = ExecutionMode.MAKER_A_TAKER_B


def _g(r: Rig):  # noqa: ANN202
    return list(r.co.groups.values())[-1]


def _role(r: Rig, g, role: LegRole):  # noqa: ANN001, ANN202
    return [o for o in r.oms.orders_for_group(g.group_id) if o.request.role is role]


def test_open_always_calls_risk_evaluate_first_and_rejection_reserves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    r = Rig()
    calls = []
    real = r.risk.evaluate
    monkeypatch.setattr(r.risk, "evaluate", lambda *a, **k: calls.append(a[0].intent_id) or real(*a, **k))
    r.risk.kill_switch.engage("operator test")
    res = r.co.open(r.opp("BTC", PAIR_ARCUS_HL, H))
    assert not res.approved and RejectCode.KILL_SWITCH.value in res.reason and len(calls) == 1
    assert r.oms.orders() == () and r.store.orders == {} and sum(r.ex.received.values()) == 0


def test_open_is_blocked_by_pair_pause() -> None:
    r = Rig()
    r.risk.pause_pair(PAIR_ARCUS_HL, "test")
    res = r.co.open(r.opp("BTC", PAIR_ARCUS_HL, H))
    assert not res.approved and RejectCode.PAIR_PAUSED.value in res.reason


def test_dual_ioc_open_then_close_round_trip_is_flat() -> None:
    r = Rig()
    opp = r.opp("BTC", PAIR_ARCUS_HL, H)
    gid = r.co.open(opp).group_id
    r.run(2_000)
    g = r.co.groups[gid]
    assert g.status is GroupStatus.OPEN and r.co.exposure(g) == 0
    assert r.co.close(gid)
    r.run(3_000)
    assert g.status is GroupStatus.CLOSED
    assert r.oms.positions.qty(A, "BTC") == 0 and r.oms.positions.qty(H, "BTC") == 0
    closes = _role(r, g, LegRole.CLOSE)
    assert len(closes) == 2 and all(o.request.reduce_only for o in closes)
    # SIMULATED, single group: Σ cash − fees == average-cost realised − fees
    assert r.co.group_realized_pnl(g) == r.oms.positions.realized_pnl_usd - r.oms.positions.fees_usd


def test_dual_rejected_leg_is_repaired_once() -> None:
    r = Rig()
    r.ex.reject_next(A, "INSUFFICIENT_MARGIN")
    opp = r.opp("BTC", PAIR_ARCUS_HL, H)
    gid = r.co.open(opp).group_id
    r.run(3_000)
    g = r.co.groups[gid]
    reps = _role(r, g, LegRole.REPAIR)
    assert len(reps) == 1 and reps[0].venue is A and reps[0].status is OrderStatus.FILLED
    assert g.status is GroupStatus.OPEN and r.co.exposure(g) == 0


def test_hedges_are_risk_reducing_and_pass_even_with_kill_switch() -> None:
    r = Rig()
    opp = r.opp("NVDA", PAIR_ARCUS_LIGHTER, A, MT_A)
    gid = r.co.open(opp).group_id
    r.run(50)
    prim = _role(r, r.co.groups[gid], LegRole.PRIMARY)[0]
    r.risk.kill_switch.engage("test: engaged after the maker filled")
    r.ex.force_fill(prim.client_order_id, opp.base_qty)
    r.run(2_000)
    g = r.co.groups[gid]
    hedges = _role(r, g, LegRole.HEDGE)
    assert len(hedges) == 1 and hedges[0].filled_qty == opp.base_qty and r.co.exposure(g) == 0


def test_maker_timeout_unfilled_cancels_and_aborts_without_hedge() -> None:
    r = Rig()
    gid = r.co.open(r.opp("NVDA", PAIR_ARCUS_LIGHTER, A, MT_A)).group_id
    r.run(r.co.config.maker_timeout_ms + 1_000)
    g = r.co.groups[gid]
    assert g.status is GroupStatus.ABORTED and not _role(r, g, LegRole.HEDGE)
    assert _role(r, g, LegRole.PRIMARY)[0].status is OrderStatus.CANCELED


def test_invariant_rejects_an_over_hedging_order() -> None:
    r = Rig()
    gid = r.co.open(r.opp("NVDA", PAIR_ARCUS_LIGHTER, A, MT_A)).group_id
    g = r.co.groups[gid]
    with pytest.raises(HedgeInvariantViolation):
        r.co._check_invariant(g, D(0), D("-1"))           # nothing confirmed yet -> any hedge over-hedges
    with pytest.raises(HedgeInvariantViolation):
        r.co._check_invariant(g, D("0.2"), D("-0.3"))     # would flip the sign


@pytest.mark.parametrize("seed", range(8))
def test_never_over_hedge_property_random_partial_fills(seed: int) -> None:
    """Random partial maker fills at random times (incl. inside the cancel window): at every step the hedged quantity
    (filled + in flight) never exceeds the confirmed primary fills, and the group ends flat."""
    rng = random.Random(seed)
    r = Rig(lighter_tier=rng.choice(["standard", "premium"]))
    opp = r.opp("NVDA", PAIR_ARCUS_LIGHTER, A, MT_A)
    gid = r.co.open(opp).group_id
    g = r.co.groups[gid]
    prim = _role(r, g, LegRole.PRIMARY)[0]
    lot = D("0.001")
    r.run(30)
    for _ in range(rng.randint(1, 5)):
        r.run(rng.randint(1, 400), step=1)
        po = r.ex.venue_order(prim.client_order_id)
        if po is not None and po.state == "resting" and po.remaining > 0:
            q = min(po.remaining, lot * rng.randint(1, int(opp.base_qty / lot)))
            r.ex.force_fill(prim.client_order_id, q)
        for _ in range(50):
            r.run(5, step=1)
            p, hedged = r.co.hedge_accounting(g)
            assert hedged <= p
    r.run(r.co.config.maker_timeout_ms + 3_000)
    p, hedged = r.co.hedge_accounting(g)
    assert hedged == p and r.co.exposure(g) == 0
    assert g.status in (GroupStatus.OPEN, GroupStatus.ABORTED)
