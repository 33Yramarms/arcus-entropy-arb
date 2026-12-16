"""Phase 20 admission gate: each blocker, and a fully clear simulated GO."""
from __future__ import annotations

from decimal import Decimal

import trader_core.live_readiness as gate
import trader_core.risk_state_machine as risk
from trader_core.live_readiness import (
    ENABLE_LIVE_TRADING, GO, NO_GO, evaluate, select_target,
)
from trader_core.pilot_reconciliation import (
    RECONCILIATION_MAX_AGE_MS, build_snapshot, parse_arcus_venue, parse_entropy_venue,
)

NOW_MS = 1_765_749_600_000


def _codes(report: dict) -> list[str]:
    return [item["code"] for item in report["blockers"]]


def _green() -> tuple[dict, dict, dict, dict]:
    phase13 = {"hedge_pairs": {"arcus_entropy": {"pairs": [
        {"underlying": "NVDA", "eligibility": "ELIGIBLE"},
    ]}}}
    phase15 = {
        "notional_usd": "10",
        "opportunities": [{
            "pair": "arcus_entropy", "underlying": "NVDA", "status": "ACTIONABLE", "reject_reasons": [],
            "fees": {"long": {"maker_bps": "0", "taker_bps": "2.25"},
                     "short": {"maker_bps": "0.300", "taker_bps": "0.900"}},
        }],
        "top_candidates": [{"pair": "arcus_entropy", "underlying": "NVDA"}],
    }
    phase18 = {
        "is_simulated": False, "mode": "LIVE_POSTURE", "enable_live_trading": True,
        "global_state": "NORMAL",
        "venue_states": {"arcus": "NORMAL", "entropy": "NORMAL", "lighter": "NORMAL"},
    }
    phase19 = {"mainnet": False, "venues": [
        {"venue": "arcus", "status": "PASSED"},
        {"venue": "entropy", "status": "PASSED"},
    ]}
    return phase13, phase15, phase18, phase19


def _run(**kwargs: object) -> dict:
    phase13, phase15, phase18, phase19 = _green()
    overrides = kwargs.get("cap_overrides")
    return evaluate(
        kwargs["phase13"] if "phase13" in kwargs else phase13,  # type: ignore[arg-type]
        kwargs["phase15"] if "phase15" in kwargs else phase15,  # type: ignore[arg-type]
        kwargs["phase18"] if "phase18" in kwargs else phase18,  # type: ignore[arg-type]
        kwargs["phase19"] if "phase19" in kwargs else phase19,  # type: ignore[arg-type]
        pair=str(kwargs.get("pair", "arcus_entropy")),
        underlying=str(kwargs.get("underlying", "NVDA")),
        notional_usd=kwargs.get("notional_usd", Decimal(10)),
        total_exposure_usd=kwargs.get("total_exposure_usd", Decimal(10)),
        daily_loss_usd=kwargs.get("daily_loss_usd", Decimal(0)),
        cap_overrides=overrides if isinstance(overrides, dict) else None,
    )


def test_module_switch_stays_false_and_is_not_written() -> None:
    assert ENABLE_LIVE_TRADING is False
    assert risk.ENABLE_LIVE_TRADING is False
    report = _run()
    assert report["decision"] == GO
    assert report["enable_live_trading"] is False
    assert report["orders_sent"] is False
    assert gate.ENABLE_LIVE_TRADING is False
    assert risk.ENABLE_LIVE_TRADING is False


def test_full_green_snapshot_is_go() -> None:
    report = _run()
    assert report["decision"] == GO
    assert report["blockers"] == []
    assert [row["status"] for row in report["gates"]] == ["PASS", "PASS", "PASS", "PASS", "PASS"]


def test_gate1_blocks_watch_only_and_incompatible() -> None:
    phase13, phase15, phase18, phase19 = _green()
    phase13["hedge_pairs"]["arcus_entropy"]["pairs"] = [
        {"underlying": "NVDA", "eligibility": "WATCH_ONLY"},
        {"underlying": "NVDA", "eligibility": "INCOMPATIBLE"},
    ]
    report = evaluate(phase13, phase15, phase18, phase19, pair="arcus_entropy", underlying="NVDA",
                      notional_usd=Decimal(10), total_exposure_usd=Decimal(10), daily_loss_usd=Decimal(0))
    assert report["decision"] == NO_GO
    assert _codes(report) == ["WATCH_ONLY", "INCOMPATIBLE"]


def test_gate1_missing_snapshot_is_a_blocker() -> None:
    report = _run(phase13=None)
    assert "SNAPSHOT_MISSING" in _codes(report)
    assert report["decision"] == NO_GO


def test_gate2_blocks_unknown_fee_mismatch_and_no_actionable_row() -> None:
    phase13, phase15, phase18, phase19 = _green()
    phase15["opportunities"] = [
        {"pair": "arcus_entropy", "underlying": "NVDA", "status": "FILTERED",
         "reject_reasons": ["FEE_UNKNOWN", "SUSPECTED_ASSET_MISMATCH"],
         "fees": {"long": {"maker_bps": None, "taker_bps": None}, "short": {"maker_bps": "1", "taker_bps": "1"}}},
    ]
    report = evaluate(phase13, phase15, phase18, phase19, pair="arcus_entropy", underlying="NVDA",
                      notional_usd=Decimal(10), total_exposure_usd=Decimal(10), daily_loss_usd=Decimal(0))
    assert report["decision"] == NO_GO
    assert _codes(report) == ["FEE_UNKNOWN", "SUSPECTED_ASSET_MISMATCH", "NO_ACTIONABLE"]


def test_gate3_false_switch_is_live_trading_disabled() -> None:
    phase13, phase15, _phase18, phase19 = _green()
    phase18 = {
        "is_simulated": False, "mode": "LIVE_POSTURE", "enable_live_trading": False,
        "global_state": "NORMAL", "venue_states": {"arcus": "NORMAL", "entropy": "NORMAL"},
    }
    report = evaluate(phase13, phase15, phase18, phase19, pair="arcus_entropy", underlying="NVDA",
                      notional_usd=Decimal(10), total_exposure_usd=Decimal(10), daily_loss_usd=Decimal(0))
    assert "LIVE_TRADING_DISABLED" in _codes(report)
    assert report["decision"] == NO_GO
    assert ENABLE_LIVE_TRADING is False


def test_gate3_blocks_non_normal_and_simulated_posture() -> None:
    phase13, phase15, _phase18, phase19 = _green()
    halted = {
        "is_simulated": False, "mode": "LIVE_POSTURE", "enable_live_trading": True,
        "global_state": "HALT_NEW_OPENS", "venue_states": {"arcus": "NORMAL", "entropy": "HALT_NEW_OPENS"},
    }
    halted_report = evaluate(phase13, phase15, halted, phase19, pair="arcus_entropy", underlying="NVDA",
                             notional_usd=Decimal(10), total_exposure_usd=Decimal(10), daily_loss_usd=Decimal(0))
    assert _codes(halted_report) == ["RISK_NOT_NORMAL", "RISK_NOT_NORMAL"]
    simulated = {
        "is_simulated": True, "mode": "RISK_SIM", "enable_live_trading": True,
        "global_state": "NORMAL", "venue_states": {"arcus": "NORMAL", "entropy": "NORMAL"},
    }
    simulated_report = evaluate(phase13, phase15, simulated, phase19, pair="arcus_entropy", underlying="NVDA",
                                notional_usd=Decimal(10), total_exposure_usd=Decimal(10), daily_loss_usd=Decimal(0))
    assert _codes(simulated_report) == ["RISK_POSTURE_NOT_LIVE"]


def test_gate4_requires_both_venues_passed_and_mainnet_false() -> None:
    phase13, phase15, phase18, phase19 = _green()
    phase19 = {"mainnet": True, "venues": [
        {"venue": "arcus", "status": "FAILED"},
        {"venue": "lighter", "status": "PASSED"},
    ]}
    report = evaluate(phase13, phase15, phase18, phase19, pair="arcus_entropy", underlying="NVDA",
                      notional_usd=Decimal(10), total_exposure_usd=Decimal(10), daily_loss_usd=Decimal(0))
    assert _codes(report) == ["MAINNET_NOT_FALSE", "TESTNET_NOT_PASSED", "TESTNET_NOT_PASSED"]
    missing = evaluate(phase13, phase15, phase18, None, pair="arcus_entropy", underlying="NVDA",
                       notional_usd=Decimal(10), total_exposure_usd=Decimal(10), daily_loss_usd=Decimal(0))
    assert _codes(missing) == ["SNAPSHOT_MISSING"]


def test_gate5_blocks_each_cap_and_a_looser_override() -> None:
    over_notional = _run(notional_usd=Decimal(51))
    assert _codes(over_notional) == ["PILOT_NOTIONAL_EXCEEDED"]
    over_book = _run(total_exposure_usd=Decimal(101))
    assert _codes(over_book) == ["PILOT_EXPOSURE_EXCEEDED"]
    over_loss = _run(daily_loss_usd=Decimal(21))
    assert _codes(over_loss) == ["PILOT_DAILY_LOSS_EXCEEDED"]
    unknown = _run(underlying="DOGE")
    assert "UNDERLYING_NOT_ALLOWED" in _codes(unknown)
    unverified = _run(total_exposure_usd=None, daily_loss_usd=None)
    assert _codes(unverified) == ["PILOT_EXPOSURE_UNVERIFIED", "PILOT_DAILY_LOSS_UNVERIFIED"]
    at_cap = _run(notional_usd=Decimal(50), total_exposure_usd=Decimal(100), daily_loss_usd=Decimal(20))
    assert at_cap["decision"] == GO
    loosened = _run(cap_overrides={"max_notional_per_trade_usd": "80"})
    assert _codes(loosened) == ["PILOT_LIMIT_OVERRIDE"]
    assert loosened["pilot_caps"]["max_notional_per_trade_usd"] == "50"


def test_one_run_keeps_every_blocker() -> None:
    report = evaluate(
        None, None, None, None,
        pair="arcus_entropy", underlying="DOGE",
        notional_usd=Decimal(80), total_exposure_usd=Decimal(200), daily_loss_usd=Decimal(30))
    assert report["decision"] == NO_GO
    assert _codes(report) == [
        "SNAPSHOT_MISSING", "SNAPSHOT_MISSING", "SNAPSHOT_MISSING", "SNAPSHOT_MISSING",
        "PILOT_NOTIONAL_EXCEEDED", "PILOT_EXPOSURE_EXCEEDED", "PILOT_DAILY_LOSS_EXCEEDED",
        "UNDERLYING_NOT_ALLOWED",
    ]


def test_select_target_uses_the_ranker_candidate() -> None:
    _phase13, phase15, _phase18, _phase19 = _green()
    assert select_target(phase15, None) == ("arcus_entropy", "NVDA")
    assert select_target(None, None) is None


def _sim_phase18() -> dict:
    return {
        "is_simulated": True, "mode": "RISK_SIM", "enable_live_trading": False,
        "global_state": "NORMAL", "venue_states": {"arcus": "NORMAL", "entropy": "NORMAL"},
    }


def _flat_arcus() -> dict:
    return parse_arcus_venue(
        {"positions": {}, "total": 0}, {"fills": [], "total": 0}, now_ms=NOW_MS, markets_ok=True)


def _flat_entropy(core: dict | None = None) -> dict:
    book = core or {"marginSummary": {"totalNtlPos": "0"}, "assetPositions": []}
    hip3 = {"marginSummary": {"totalNtlPos": "0"}, "assetPositions": []}
    portfolio = [["perpDay", {"pnlHistory": [[NOW_MS, "0"]]}]]
    return parse_entropy_venue(book, hip3, portfolio, now_ms=NOW_MS, mids_ok=True)


def _fresh_recon(core: dict | None = None) -> dict:
    return build_snapshot(_flat_arcus(), _flat_entropy(core), now_ms=NOW_MS)


def test_fresh_reconciliation_clears_posture_and_passes_gate5_while_the_switch_stays_off() -> None:
    phase13, phase15, _phase18, phase19 = _green()
    report = evaluate(
        phase13, phase15, _sim_phase18(), phase19,
        pair="arcus_entropy", underlying="NVDA", notional_usd=Decimal(10),
        total_exposure_usd=Decimal(0), daily_loss_usd=Decimal(0),
        reconciliation=_fresh_recon(), now_ms=NOW_MS)
    assert report["decision"] == NO_GO
    assert _codes(report) == ["LIVE_TRADING_DISABLED"]
    assert report["enable_live_trading"] is False
    assert report["reconciliation"]["applied"] is True
    assert report["reconciliation"]["risk_posture"] == "NORMAL"
    assert report["target"]["total_exposure_usd"] == "0"
    assert report["target"]["daily_loss_usd"] == "0"
    gate3, gate5 = report["gates"][2], report["gates"][4]
    assert gate3["status"] == "FAIL"
    assert [item["code"] for item in gate3["blockers"]] == ["LIVE_TRADING_DISABLED"]
    assert gate5["status"] == "PASS"
    assert ENABLE_LIVE_TRADING is False


def test_reconciliation_error_and_stale_snapshot_do_not_supply_figures() -> None:
    phase13, phase15, _phase18, phase19 = _green()
    broken = build_snapshot(
        parse_arcus_venue(None, None, now_ms=NOW_MS, markets_ok=True, error="HTTPError"),
        _flat_entropy(), now_ms=NOW_MS)
    failed = evaluate(
        phase13, phase15, _sim_phase18(), phase19,
        pair="arcus_entropy", underlying="NVDA", notional_usd=Decimal(10),
        total_exposure_usd=Decimal(1), daily_loss_usd=Decimal(1),
        reconciliation=broken, now_ms=NOW_MS)
    assert "RECONCILIATION_UNVERIFIED" in _codes(failed)
    assert "RISK_POSTURE_NOT_LIVE" in _codes(failed)
    assert "PILOT_EXPOSURE_UNVERIFIED" in _codes(failed)
    assert "PILOT_DAILY_LOSS_UNVERIFIED" in _codes(failed)
    assert failed["target"]["total_exposure_usd"] is None
    stale_doc = _fresh_recon()
    stale_doc["collected_at_ms"] = NOW_MS - RECONCILIATION_MAX_AGE_MS - 1
    stale = evaluate(
        phase13, phase15, _sim_phase18(), phase19,
        pair="arcus_entropy", underlying="NVDA", notional_usd=Decimal(10),
        total_exposure_usd=Decimal(1), daily_loss_usd=Decimal(1),
        reconciliation=stale_doc, now_ms=NOW_MS)
    assert "RECONCILIATION_STALE" in _codes(stale)
    assert "RISK_POSTURE_NOT_LIVE" in _codes(stale)
    assert "PILOT_EXPOSURE_UNVERIFIED" in _codes(stale)
    assert stale["reconciliation"]["applied"] is False
    simulated = dict(_fresh_recon())
    simulated["is_simulated"] = True
    pretend = evaluate(
        phase13, phase15, _sim_phase18(), phase19,
        pair="arcus_entropy", underlying="NVDA", notional_usd=Decimal(10),
        reconciliation=simulated, now_ms=NOW_MS)
    assert "RECONCILIATION_UNVERIFIED" in _codes(pretend)
    assert "RISK_POSTURE_NOT_LIVE" in _codes(pretend)


def test_reconciliation_over_the_cap_blocks_gate5_only() -> None:
    phase13, phase15, _phase18, phase19 = _green()
    core = {"marginSummary": {"totalNtlPos": "101"}, "assetPositions": [
        {"position": {"szi": "1", "positionValue": "101"}},
    ]}
    report = evaluate(
        phase13, phase15, _sim_phase18(), phase19,
        pair="arcus_entropy", underlying="NVDA", notional_usd=Decimal(10),
        reconciliation=_fresh_recon(core), now_ms=NOW_MS)
    assert report["decision"] == NO_GO
    assert "PILOT_EXPOSURE_EXCEEDED" in _codes(report)
    assert "LIVE_TRADING_DISABLED" in _codes(report)
    assert "RISK_POSTURE_NOT_LIVE" not in _codes(report)
    assert report["target"]["total_exposure_usd"] == "101"
    assert report["enable_live_trading"] is False
    assert ENABLE_LIVE_TRADING is False
