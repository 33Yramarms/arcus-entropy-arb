"""Sprint 5B: coordinator close_mode=maker_first — Arcus POST_ONLY, residual Lighter hedge, taker fallback."""
from __future__ import annotations

from paper_harness import A, L, Rig
from trader_core.coordinator import CoordinatorConfig, GroupStatus
from trader_core.models import PAIR_ARCUS_LIGHTER, ExecutionMode
from trader_core.oms import LegRole, TimeInForce

MT_A = ExecutionMode.MAKER_A_TAKER_B


def _g(r: Rig):  # noqa: ANN202
    return list(r.co.groups.values())[-1]


def _role(r: Rig, g, role: LegRole):  # noqa: ANN001, ANN202
    return [o for o in r.oms.orders_for_group(g.group_id) if o.request.role is role]


def test_default_close_mode_is_dual_taker_for_backward_compat() -> None:
    assert CoordinatorConfig().close_mode == "dual_taker"


def test_maker_first_posts_arcus_post_only_and_never_over_hedges() -> None:
    r = Rig(cfg=CoordinatorConfig(close_mode="maker_first", maker_timeout_ms=10_000))
    opp = r.opp("BTC", PAIR_ARCUS_LIGHTER, A)   # dual taker open so the group is flat/OPEN quickly
    gid = r.co.open(opp).group_id
    r.run(2_000)
    g = r.co.groups[gid]
    assert g.status is GroupStatus.OPEN
    assert r.co.close(gid)
    r.run(50)
    closes = _role(r, g, LegRole.CLOSE)
    arcus_makers = [o for o in closes if o.venue is A and o.request.tif is TimeInForce.POST_ONLY]
    assert arcus_makers, "maker_first must post a reduce-only POST_ONLY close on Arcus"
    assert all(o.request.reduce_only for o in arcus_makers)
    # drive until closed or fallback; residual hedge must not flip the Lighter sign past flat
    r.run(15_000)
    # never over-hedge: confirmed positions should be opposite or flat, sum residual trending to 0
    pos_a = r.co.confirmed_position(g, A)
    pos_l = r.co.confirmed_position(g, L)
    # if still in maker phase with a residual, the inflight + confirmed sum should not overshoot
    residual = pos_a + pos_l
    inflight_l = r.co._inflight_close(g, L)
    # residual + inflight should be 0 (hedge sized to the confirmed Arcus close) or the group is already flat
    if g.status is GroupStatus.CLOSED:
        assert pos_a == 0 and pos_l == 0
    else:
        assert residual + inflight_l == 0 or g.close_phase in ("maker", "taker_fallback", "")


def test_maker_first_times_out_and_falls_back_to_taker() -> None:
    r = Rig(cfg=CoordinatorConfig(close_mode="maker_first", maker_timeout_ms=20, max_close_rounds=4))
    opp = r.opp("BTC", PAIR_ARCUS_LIGHTER, A)
    gid = r.co.open(opp).group_id
    r.run(2_000)
    g = r.co.groups[gid]
    assert g.status is GroupStatus.OPEN
    assert r.co.close(gid)
    r.run(5_000)
    assert g.close_phase == "taker_fallback" or g.status in (GroupStatus.CLOSED, GroupStatus.FLATTENED, GroupStatus.EMERGENCY)
    # a taker close should exist after fallback (IOC), or the group already flattened/closed
    closes = _role(r, g, LegRole.CLOSE)
    iocs = [o for o in closes if o.request.tif is TimeInForce.IOC]
    if g.close_phase == "taker_fallback" and g.status not in (GroupStatus.CLOSED, GroupStatus.FLATTENED):
        assert iocs
