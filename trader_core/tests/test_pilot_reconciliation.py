"""Read-only reconciliation: verified figures, and no zero substituted for a missing field."""
from __future__ import annotations

import importlib.util
from decimal import Decimal
from pathlib import Path

import pytest

from trader_core.exec_base import BusinessRejectError, EnvironmentGuard, EnvironmentViolation
from trader_core.exec_hyperliquid import fetch_info_read, fetch_public_mainnet_info
from trader_core.live_readiness import (
    MAX_DAILY_LOSS_USD, MAX_TOTAL_PILOT_EXPOSURE_USD,
)
from trader_core.pilot_reconciliation import (
    BREACH, DEGRADED, ENABLE_LIVE_TRADING, INFO_SOURCE_MAINNET_PUBLIC, INFO_SOURCE_TESTNET, MODE, NORMAL,
    RECONCILIATION_MAX_AGE_MS, UNVERIFIED, VERIFIED, build_snapshot, parse_arcus_venue, parse_entropy_venue,
)
from trader_core.pilot_reconciliation import (
    MAX_DAILY_LOSS_USD as RECON_LOSS_CAP,
    MAX_TOTAL_PILOT_EXPOSURE_USD as RECON_EXPOSURE_CAP,
)

NOW_MS = 1_765_749_600_000


def _arcus(positions: dict | None = None, fills: dict | None = None, *, markets_ok: bool = True,
           error: str | None = None) -> dict:
    if positions is None:
        positions = {"positions": {}, "total": 0}
    if fills is None:
        fills = {"fills": [], "total": 0}
    return parse_arcus_venue(positions, fills, now_ms=NOW_MS, markets_ok=markets_ok, error=error)


def _entropy(core: dict | None = None, hip3: dict | None = None, pnl: str = "0", *,
             mids_ok: bool = True, core_error: str | None = None, hip3_error: str | None = None,
             portfolio_error: str | None = None, portfolio: object | None = None) -> dict:
    if core is None:
        core = {"marginSummary": {"totalNtlPos": "0"}, "assetPositions": []}
    if hip3 is None:
        hip3 = {"marginSummary": {"totalNtlPos": "0"}, "assetPositions": []}
    if portfolio is None:
        portfolio = [["perpDay", {"pnlHistory": [[NOW_MS, pnl]]}]]
    return parse_entropy_venue(
        core, hip3, portfolio, now_ms=NOW_MS, mids_ok=mids_ok,
        core_error=core_error, hip3_error=hip3_error, portfolio_error=portfolio_error)


def test_caps_match_the_admission_gate() -> None:
    assert RECON_EXPOSURE_CAP == MAX_TOTAL_PILOT_EXPOSURE_USD == Decimal(100)
    assert RECON_LOSS_CAP == MAX_DAILY_LOSS_USD == Decimal(20)
    assert ENABLE_LIVE_TRADING is False


def test_flat_books_are_a_verified_zero_and_stay_offline() -> None:
    snapshot = build_snapshot(_arcus(), _entropy(), now_ms=NOW_MS)
    assert snapshot["mode"] == MODE
    assert snapshot["is_simulated"] is False
    assert snapshot["enable_live_trading"] is False
    assert snapshot["orders_sent"] is False
    assert snapshot["current_pilot_exposure_usd"] == "0"
    assert snapshot["current_daily_loss_usd"] == "0"
    assert snapshot["exposure_status"] == VERIFIED
    assert snapshot["daily_loss_status"] == VERIFIED
    assert snapshot["risk_posture"] == NORMAL
    assert snapshot["venues"]["arcus"]["venue_health"] == NORMAL
    assert snapshot["venues"]["entropy"]["venue_health"] == NORMAL
    assert ENABLE_LIVE_TRADING is False


def test_arcus_sums_notional_and_todays_pnl_without_dropping_a_bad_row() -> None:
    positions = {"positions": {"1": {"positionValueNotional": "-40", "unrealizedPnl": "-1.5"}}, "total": 1}
    fills = {"fills": [
        {"createdAt": NOW_MS * 1000, "closedPnl": "-0.5"},
        {"createdAt": (NOW_MS - 86_400_000) * 1000, "closedPnl": "-9"},
    ], "total": 2}
    venue = _arcus(positions, fills)
    assert Decimal(venue["exposure_usd"]) == Decimal(40)
    assert Decimal(venue["daily_loss_usd"]) == Decimal(2)
    assert venue["venue_health"] == NORMAL


def test_missing_position_field_is_unverified_not_zero() -> None:
    positions = {"positions": {"1": {"unrealizedPnl": "0"}}, "total": 1}
    venue = _arcus(positions)
    assert venue["venue_health"] == DEGRADED
    assert venue["exposure_status"] == UNVERIFIED
    assert venue["exposure_usd"] is None
    assert venue["reason"] == "position_field_missing"
    snapshot = build_snapshot(venue, _entropy(), now_ms=NOW_MS)
    assert snapshot["current_pilot_exposure_usd"] is None
    assert snapshot["exposure_status"] == UNVERIFIED
    assert snapshot["risk_posture"] == UNVERIFIED


def test_api_error_and_missing_pnl_block_the_book() -> None:
    failed = _arcus(error="HTTPError")
    assert failed["venue_health"] == DEGRADED
    assert failed["exposure_usd"] is None
    assert failed["daily_loss_usd"] is None
    assert failed["reason"] == "HTTPError"
    missing_fill = _arcus(fills={"fills": [{"createdAt": NOW_MS * 1000}], "total": 1})
    assert missing_fill["reason"] == "fill_field_missing"
    assert missing_fill["daily_loss_usd"] is None
    broken_book = {"marginSummary": {"accountValue": "1"}, "assetPositions": []}
    entropy = _entropy(core=broken_book)
    assert entropy["reason"] == "clearinghouse_field_missing"
    assert entropy["exposure_usd"] is None
    io_down = _entropy(hip3_error="HTTPError")
    assert io_down["venue_health"] == DEGRADED
    assert io_down["reason"] == "hip3_io_unavailable"
    assert io_down["exposure_usd"] is None
    combined = build_snapshot(_arcus(), io_down, now_ms=NOW_MS)
    assert combined["current_pilot_exposure_usd"] is None
    assert combined["current_daily_loss_usd"] is None


def test_entropy_adds_both_books_and_uses_only_todays_perp_pnl() -> None:
    core = {"marginSummary": {"totalNtlPos": "25"}, "assetPositions": [
        {"position": {"szi": "1", "positionValue": "25"}},
    ]}
    hip3 = {"marginSummary": {"totalNtlPos": "10"}, "assetPositions": [
        {"position": {"szi": "-1", "positionValue": "10"}},
    ]}
    venue = _entropy(core, hip3, pnl="-0.04")
    assert venue["exposure_usd"] == "35"
    assert venue["daily_loss_usd"] == "0.04"
    stale_pnl = _entropy(portfolio=[["perpDay", {"pnlHistory": [[NOW_MS - 86_400_000, "-4"]]}]])
    assert stale_pnl["reason"] == "perp_day_pnl_missing"
    assert stale_pnl["daily_loss_usd"] is None
    disagreed = _entropy(core={"marginSummary": {"totalNtlPos": "5"}, "assetPositions": []})
    assert disagreed["exposure_usd"] is None


def test_over_the_cap_is_a_breach_with_the_real_figure() -> None:
    core = {"marginSummary": {"totalNtlPos": "101"}, "assetPositions": [
        {"position": {"szi": "1", "positionValue": "101"}},
    ]}
    snapshot = build_snapshot(_arcus(), _entropy(core), now_ms=NOW_MS)
    assert snapshot["current_pilot_exposure_usd"] == "101"
    assert snapshot["current_daily_loss_usd"] == "0"
    assert snapshot["risk_posture"] == BREACH
    assert snapshot["venues"]["entropy"]["venue_health"] == NORMAL
    assert snapshot["is_simulated"] is False


def test_info_read_rejects_a_non_account_query_before_any_socket() -> None:
    with pytest.raises(BusinessRejectError):
        fetch_info_read(None, "meta", "0x" + "ab" * 20)  # type: ignore[arg-type]
    with pytest.raises(BusinessRejectError):
        fetch_info_read(None, "clearinghouseState", "0x" + "ab" * 20, dex="spot")  # type: ignore[arg-type]
    with pytest.raises(EnvironmentViolation):
        fetch_info_read(
            EnvironmentGuard("testnet"), "clearinghouseState", "0x" + "ab" * 20,
            "https://api.hyperliquid.xyz", dex="io")


def test_public_mainnet_info_rejects_anything_outside_the_io_read() -> None:
    address = "0x" + "ab" * 20
    with pytest.raises(BusinessRejectError):
        fetch_public_mainnet_info("meta", user=address)
    with pytest.raises(BusinessRejectError):
        fetch_public_mainnet_info("clearinghouseState", user=address)
    with pytest.raises(BusinessRejectError):
        fetch_public_mainnet_info("clearinghouseState", user=address, dex="spot")
    with pytest.raises(BusinessRejectError):
        fetch_public_mainnet_info("portfolio", user="not-an-address")
    with pytest.raises(BusinessRejectError):
        fetch_public_mainnet_info("allMids", user=address)
    assert ENABLE_LIVE_TRADING is False


def _io_book(notional: str) -> dict:
    return {"marginSummary": {"totalNtlPos": notional}, "assetPositions": [
        {"position": {"szi": "1", "positionValue": notional}},
    ]} if Decimal(notional) != 0 else {"marginSummary": {"totalNtlPos": "0"}, "assetPositions": []}


def test_public_io_book_is_recorded_without_inventing_a_core_balance() -> None:
    hip3 = _io_book("12")
    portfolio = [["perpDay", {"pnlHistory": [[NOW_MS, "-1.5"]]}]]
    core = _io_book("50")
    venue = parse_entropy_venue(
        core, hip3, portfolio, now_ms=NOW_MS, mids_ok=True, info_source=INFO_SOURCE_MAINNET_PUBLIC)
    assert venue["venue_health"] == NORMAL
    assert Decimal(venue["exposure_usd"]) == Decimal(12)
    assert Decimal(venue["daily_loss_usd"]) == Decimal("1.5")
    assert venue["info_source"] == INFO_SOURCE_MAINNET_PUBLIC
    snapshot = build_snapshot(_arcus(), venue, now_ms=NOW_MS)
    assert snapshot["mode"] == MODE
    assert snapshot["is_simulated"] is False
    assert snapshot["orders_sent"] is False
    assert snapshot["mainnet"] is False
    assert snapshot["entropy_info_source"] == INFO_SOURCE_MAINNET_PUBLIC
    assert Decimal(snapshot["current_pilot_exposure_usd"]) == Decimal(12)
    assert snapshot["risk_posture"] == NORMAL


def test_public_io_failure_stays_unverified() -> None:
    venue = parse_entropy_venue(
        None, None, None, now_ms=NOW_MS, mids_ok=True, hip3_error="HTTPError",
        info_source=INFO_SOURCE_MAINNET_PUBLIC)
    assert venue["venue_health"] == DEGRADED
    assert venue["exposure_usd"] is None
    assert venue["daily_loss_usd"] is None
    assert venue["reason"] == "hip3_io_unavailable"
    missing = parse_entropy_venue(
        None, {"marginSummary": {}, "assetPositions": []},
        [["perpDay", {"pnlHistory": [[NOW_MS, "0"]]}]],
        now_ms=NOW_MS, mids_ok=True, info_source=INFO_SOURCE_MAINNET_PUBLIC)
    assert missing["exposure_usd"] is None
    assert missing["reason"] == "hip3_field_missing"
    snapshot = build_snapshot(_arcus(), venue, now_ms=NOW_MS)
    assert snapshot["entropy_info_source"] == INFO_SOURCE_MAINNET_PUBLIC
    assert snapshot["current_pilot_exposure_usd"] is None
    assert snapshot["current_daily_loss_usd"] is None
    assert snapshot["exposure_status"] == UNVERIFIED
    assert snapshot["is_simulated"] is False
    assert snapshot["orders_sent"] is False
    assert ENABLE_LIVE_TRADING is False


def test_default_entropy_source_stays_testnet() -> None:
    snapshot = build_snapshot(_arcus(), _entropy(), now_ms=NOW_MS)
    assert snapshot["entropy_info_source"] == INFO_SOURCE_TESTNET


def test_public_flag_without_an_address_does_not_query() -> None:
    path = Path(__file__).resolve().parents[1] / "scripts" / "run_pilot_reconciliation.py"
    spec = importlib.util.spec_from_file_location("run_pilot_reconciliation", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main(["--entropy-info-env", "mainnet_public"]) == 1
    assert module.main(["--entropy-public-address", "0x" + "ab" * 20]) == 1
    assert module.ENABLE_LIVE_TRADING is False
