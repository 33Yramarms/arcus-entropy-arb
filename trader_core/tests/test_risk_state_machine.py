"""Phase 18: graded risk postures, venue isolation, and a hard-false live switch."""
from __future__ import annotations

from decimal import Decimal

import pytest

import trader_core.risk_state_machine as risk_mod
from trader_core.risk_state_machine import (
    CANCEL_OPEN_ORDERS, HALT_NEW_OPENS, HEDGE_UNHEDGED, MANUAL_INTERVENTION, NORMAL, RISK_SIM, VENUES,
    RiskStateMachine, SimPosition, simulation_limits, run_api_streak, run_daily_loss, run_manual_ack,
    run_simulation, run_stale_recovery, run_unhedged,
)


def _hedge(position_id: str, venue_long: str = "arcus", venue_short: str = "entropy",
           qty_long: str = "1", qty_short: str = "1") -> SimPosition:
    return SimPosition(
        position_id, position_id.upper(), venue_long, venue_short, Decimal(qty_long), Decimal(qty_short),
        Decimal(100), Decimal(100))


def _assert_audit(machine: RiskStateMachine) -> None:
    events = machine.audit()
    assert [event.seq for event in events] == list(range(1, len(events) + 1))
    global_steps = [event.after for event in events if event.kind == "TRANSITION" and event.scope == "global"]
    assert global_steps == list(machine.global_path)
    for venue in VENUES:
        steps = [event.after for event in events if event.kind == "TRANSITION" and event.scope == venue]
        assert steps == list(machine.venue_path(venue))
    assert events[0].before == "" and events[0].after == NORMAL


def test_api_streak_freezes_the_healthy_leg() -> None:
    run = run_api_streak()
    machine = run.machine
    assert run.summary["passed"] is True
    assert machine.venue_state("arcus") == MANUAL_INTERVENTION
    assert machine.venue_state("entropy") == NORMAL
    assert machine.venue_state("lighter") == NORMAL
    assert machine.global_state == MANUAL_INTERVENTION
    position = machine.position("nvda")
    assert position.qty_long == Decimal(1) and position.qty_short == Decimal(1)
    kinds = {command.kind for command in machine.commands()}
    assert "HEDGE_EXCESS" not in kinds and "CLOSE_LEG" not in kinds and "FLATTEN_LEG" not in kinds
    assert any(command.kind == "PRESERVE_HEDGED" and command.venue == "entropy" for command in machine.commands())
    assert any(command.kind == "REJECT_NEW_OPENS" for command in machine.commands())
    assert machine.enable_live_trading is False
    _assert_audit(machine)


def test_unhedged_plan_touches_only_the_excess() -> None:
    run = run_unhedged()
    assert run.summary["passed"] is True
    hedges = [row for row in run.summary["commands"] if row["kind"] == "HEDGE_EXCESS"]
    assert hedges == [{
        "kind": "HEDGE_EXCESS", "venue": "arcus", "position_id": "aapl", "qty": "0.6", "notional": "60.0",
        "reason": "UNHEDGED_LIMIT", "is_simulated": True,
    }]
    position = run.machine.position("aapl")
    assert position.qty_long == Decimal("0.4") and position.qty_short == Decimal("0.4")
    assert run.machine.global_path[1] == HEDGE_UNHEDGED
    assert all(run.machine.venue_state(venue) == NORMAL for venue in VENUES)


def test_daily_loss_halts_opens_and_keeps_the_hedge() -> None:
    run = run_daily_loss()
    machine = run.machine
    assert run.summary["passed"] is True
    assert machine.global_state == HALT_NEW_OPENS
    assert machine.global_path == (NORMAL, HALT_NEW_OPENS)
    position = machine.position("mu")
    assert position.qty_long == Decimal(1) and position.qty_short == Decimal(1)
    assert "intc" not in {item.position_id for item in machine.positions()}
    assert all(machine.venue_state(venue) == NORMAL for venue in VENUES)
    _assert_audit(machine)


def test_stale_book_recovers_only_after_probes_and_cooldown() -> None:
    run = run_stale_recovery()
    machine = run.machine
    assert run.summary["passed"] is True
    assert machine.global_path == (NORMAL, HALT_NEW_OPENS, NORMAL)
    assert machine.venue_path("lighter") == (NORMAL, HALT_NEW_OPENS, NORMAL)
    assert machine.venue_path("arcus") == (NORMAL,)
    assert machine.venue_path("entropy") == (NORMAL,)
    assert machine.global_state == NORMAL
    assert not any(event.kind == "MANUAL_ACK" for event in machine.audit())
    _assert_audit(machine)


def test_manual_recovery_requires_ack_and_cannot_enable_live() -> None:
    run = run_manual_ack()
    machine = run.machine
    assert run.summary["passed"] is True
    assert machine.global_path == (NORMAL, MANUAL_INTERVENTION, NORMAL)
    assert machine.venue_path("entropy") == (NORMAL, MANUAL_INTERVENTION, NORMAL)
    assert machine.venue_path("arcus") == (NORMAL,)
    kinds = [event.kind for event in machine.audit()]
    assert "AUTO_RECOVERY_REJECTED" in kinds
    assert kinds.index("AUTO_RECOVERY_REJECTED") < kinds.index("MANUAL_ACK")
    assert "LIVE_SWITCH_REFUSED" in kinds
    assert machine.enable_live_trading is False
    assert machine.position("tsla").qty_long == Decimal(1)
    assert machine.position("tsla").qty_short == Decimal(1)
    _assert_audit(machine)


def test_live_switch_is_false_on_every_public_path() -> None:
    machine = RiskStateMachine(simulation_limits())
    assert risk_mod.ENABLE_LIVE_TRADING is False
    assert machine.enable_live_trading is False
    assert machine.request_live_trading(True, 10, source="test") is False
    machine.update_limits(simulation_limits(), 11, enable_live_trading=True)
    ignored = machine.acknowledge_manual_reset("arcus", "risk-operator", 12, enable_live_trading=True)
    assert ignored is False
    assert machine.enable_live_trading is False
    reasons = [event.reason for event in machine.audit() if event.kind == "LIVE_SWITCH_REFUSED"]
    assert reasons == ["test", "update_limits", "acknowledge_manual_reset"]
    with pytest.raises(AttributeError):
        machine.enable_live_trading = True
    risk_mod.ENABLE_LIVE_TRADING = True
    try:
        assert machine.enable_live_trading is False
    finally:
        risk_mod.ENABLE_LIVE_TRADING = False
    assert machine.is_simulated is True and machine.mode == RISK_SIM


def test_order_failures_cancel_resting_orders_without_flattening() -> None:
    machine = RiskStateMachine(simulation_limits())
    assert machine.request_open(_hedge("nvda"), 1000).allowed is True
    for stamp in (1100, 1200, 1300, 1400):
        machine.record_order_result("arcus", False, stamp)
    assert machine.venue_state("arcus") == CANCEL_OPEN_ORDERS
    assert machine.venue_state("entropy") == NORMAL
    assert machine.global_state == CANCEL_OPEN_ORDERS
    assert machine.request_flatten("nvda", 1500).allowed is False
    assert machine.position("nvda").qty_short == Decimal(1)
    resting = [command for command in machine.commands() if command.kind == "CANCEL_RESTING"]
    assert [command.venue for command in resting] == ["arcus"]
    for stamp in (2000, 2100, 2200, 2300):
        machine.record_order_result("arcus", True, stamp)
    for stamp in (3000, 4000, 5000):
        machine.note_health_probe("arcus", True, stamp)
    assert machine.try_auto_recover(11000) is False
    assert machine.try_auto_recover(11400) is True
    assert machine.global_state == NORMAL
    assert machine.position("nvda").qty_long == Decimal(1)


def test_ws_and_balance_mismatch_are_isolated_to_the_broken_venue() -> None:
    disconnected = RiskStateMachine(simulation_limits())
    disconnected.observe_position(_hedge("nvda"), 0)
    disconnected.record_ws_disconnect("entropy", 0)
    disconnected.tick(4999)
    assert disconnected.venue_state("entropy") == NORMAL
    disconnected.tick(5000)
    assert disconnected.venue_state("entropy") == MANUAL_INTERVENTION
    assert disconnected.venue_state("arcus") == NORMAL
    assert disconnected.request_flatten("nvda", 5001).allowed is False
    assert disconnected.position("nvda").qty_long == Decimal(1)

    mismatch = RiskStateMachine(simulation_limits())
    mismatch.observe_position(_hedge("aapl", "lighter", "arcus"), 10)
    mismatch.record_reconciliation("lighter", False, 11)
    assert mismatch.venue_state("lighter") == MANUAL_INTERVENTION
    assert mismatch.venue_state("arcus") == NORMAL
    assert mismatch.venue_state("entropy") == NORMAL
    assert mismatch.request_flatten("aapl", 12).allowed is False


def test_drawdown_concurrent_cap_and_exact_unhedged_boundary() -> None:
    drawdown = RiskStateMachine(simulation_limits())
    assert drawdown.request_open(_hedge("mu"), 1000).allowed is True
    drawdown.note_equity(Decimal(1000), 1100)
    drawdown.note_equity(Decimal(851), 1200)
    assert drawdown.global_state == NORMAL
    drawdown.note_equity(Decimal(850), 1300)
    assert drawdown.global_state == HALT_NEW_OPENS
    assert drawdown.request_flatten("mu", 1400).allowed is False
    assert drawdown.position("mu").qty_short == Decimal(1)

    capped = RiskStateMachine(simulation_limits())
    for index in range(4):
        assert capped.request_open(_hedge(f"p{index}"), 2000 + index).allowed is True
    blocked = capped.request_open(_hedge("p4"), 3000)
    assert blocked.allowed is False and "MAX_CONCURRENT_POSITIONS" in blocked.reasons
    assert capped.global_state == NORMAL
    assert len(capped.positions()) == 4

    at_cap = RiskStateMachine(simulation_limits())
    at_cap.observe_position(_hedge("qqq", qty_long="0.5", qty_short="0"), 1000)
    assert at_cap.unhedged_notional() == Decimal(50)
    assert at_cap.global_state == NORMAL
    assert not any(command.kind == "HEDGE_EXCESS" for command in at_cap.commands())


def test_api_errors_without_inventory_halt_only_that_venue() -> None:
    machine = RiskStateMachine(simulation_limits())
    machine.record_api_result("lighter", False, 1)
    machine.record_api_result("lighter", False, 2)
    machine.record_api_result("lighter", False, 3)
    assert machine.venue_state("lighter") == HALT_NEW_OPENS
    assert machine.venue_state("arcus") == NORMAL
    assert machine.global_state == HALT_NEW_OPENS
    assert machine.venue_state("lighter") != MANUAL_INTERVENTION


def test_suite_report_is_simulated_and_passes() -> None:
    report = run_simulation()
    assert report["is_simulated"] is True
    assert report["mode"] == RISK_SIM
    assert report["enable_live_trading"] is False
    assert report["all_passed"] is True
    assert [scenario["name"] for scenario in report["scenarios"]] == [
        "api_streak_hedged_position", "unhedged_exposure", "daily_loss_halt", "stale_book_recovery",
        "manual_reset_requires_ack",
    ]
    for scenario in report["scenarios"]:
        assert scenario["enable_live_trading"] is False and scenario["is_simulated"] is True
        assert scenario["passed"] is True
