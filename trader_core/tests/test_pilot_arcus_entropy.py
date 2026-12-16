"""Phase 21 Arcus x Entropy pilot: locks, caps, admission, and cancel policy. No sockets."""
from __future__ import annotations

import importlib.util
import threading
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import trader_core.live_readiness as gate
from trader_core.exec_base import (
    ENTROPY_PUBLIC_INFO, BusinessRejectError, EnvironmentGuard, EnvironmentViolation,
)
from trader_core.exec_hyperliquid import post_entropy_mainnet, sign_l1_action
from trader_core.exec_entropy_pilot import post_entropy_info
from trader_core.live_readiness import ENABLE_LIVE_TRADING, evaluate
from trader_core.models import VenueId
from trader_core.pilot_arcus_entropy import (
    ALLOWED_SYMBOLS, CREDENTIAL_NAMES, LONG_ARCUS, MAX_CYCLES_MAX, Q_USD_DEFAULT, Q_USD_MAX, SHORT_ARCUS,
    actionable_direction, admission_blockers, arcus_residual_rows, build_plan, entropy_cancel_targets,
    entropy_residual_rows, parse_limits, pilot_mode, render_residuals, resolve_entropy_asset,
)
from trader_core.pilot_reconciliation import (
    RECONCILIATION_MAX_AGE_MS, build_snapshot, parse_arcus_venue, parse_entropy_venue,
)

ROOT = Path(__file__).resolve().parents[1]
NOW_MS = 1_765_749_600_000
LIVE = ["--live", "--i-understand-mainnet-live"]
SK = "0x" + "11" * 32
EXCHANGE = "https://api.hyperliquid.xyz/exchange"


def _load(name: str) -> Any:
    path = ROOT / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.replace(".py", ""), path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _env(*, enabled: str | None = "true") -> dict[str, str]:
    values = {name: "set" for name in CREDENTIAL_NAMES}
    values["ARCUS_MAINNET_ACCOUNT_INDEX"] = "0"
    if enabled is not None:
        values["ENABLE_LIVE_TRADING"] = enabled
    return values


def _spec() -> dict[str, Any]:
    return {
        "native": "MU-USD", "status": "ONLINE", "tick": Decimal("0.01"), "lot": Decimal("0.01"),
        "market_id": 42, "min_notional": Decimal("5"), "min_size": Decimal("0.01"), "tiers": [],
    }


def _books() -> dict[str, Any]:
    return {
        "arcus_bid": Decimal("100"), "arcus_ask": Decimal("100.10"), "spec": _spec(),
        "entropy_bid": Decimal("100"), "entropy_ask": Decimal("100.20"),
        "entropy": {"coin": "io:MU", "sz_decimals": 2, "asset": 110000},
    }


def _phase15() -> dict[str, Any]:
    return {"opportunities": [{
        "pair": "arcus_entropy", "underlying": "MU", "status": "ACTIONABLE",
        "direction": LONG_ARCUS, "reject_reasons": [],
        "fees": {"long": {"maker_bps": "0", "taker_bps": "2.25"},
                 "short": {"maker_bps": "0.300", "taker_bps": "0.900"}},
    }]}


def _docs() -> tuple[dict, dict, dict, dict]:
    phase13 = {"hedge_pairs": {"arcus_entropy": {"pairs": [{"underlying": "MU", "eligibility": "ELIGIBLE"}]}}}
    phase18 = {
        "is_simulated": True, "mode": "RISK_SIM", "enable_live_trading": False,
        "global_state": "NORMAL", "venue_states": {"arcus": "NORMAL", "entropy": "NORMAL"},
    }
    phase19 = {"mainnet": False, "venues": [
        {"venue": "arcus", "status": "PASSED"}, {"venue": "entropy", "status": "PASSED"},
    ]}
    return phase13, _phase15(), phase18, phase19


def _fresh(now_ms: int = NOW_MS) -> dict:
    arcus = parse_arcus_venue(
        {"positions": {}, "total": 0}, {"fills": [], "total": 0}, now_ms=now_ms, markets_ok=True)
    entropy = parse_entropy_venue(
        {"marginSummary": {"totalNtlPos": "0"}, "assetPositions": []},
        {"marginSummary": {"totalNtlPos": "0"}, "assetPositions": []},
        [["perpDay", {"pnlHistory": [[now_ms, "0"]]}]],
        now_ms=now_ms, mids_ok=True)
    return build_snapshot(arcus, entropy, now_ms=now_ms)


def _report(**kwargs: object) -> dict:
    phase13, phase15, phase18, phase19 = _docs()
    recon = kwargs.get("reconciliation", _fresh())
    return evaluate(
        phase13, phase15, phase18, phase19,
        pair="arcus_entropy", underlying="MU", notional_usd=kwargs.get("notional_usd", Decimal(25)),
        reconciliation=None if recon is None else recon,  # type: ignore[arg-type]
        now_ms=NOW_MS)


def _plan(**overrides: object) -> dict:
    books = _books()
    args: dict[str, Any] = {
        "symbol": "MU", "q_usd": Decimal(25), "direction": LONG_ARCUS,
        "arcus_bid": books["arcus_bid"], "arcus_ask": books["arcus_ask"], "arcus_spec": books["spec"],
        "entropy_bid": books["entropy_bid"], "entropy_ask": books["entropy_ask"],
        "sz_decimals": 2, "coin": "io:MU", "asset": 110000,
    }
    args.update(overrides)
    return build_plan(**args)


class _Body:
    def __init__(self, raw: bytes) -> None:
        self.raw = raw

    def read(self) -> bytes:
        return self.raw

    def __enter__(self) -> "_Body":
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def test_caps_are_hard_and_mu_only() -> None:
    assert ALLOWED_SYMBOLS == frozenset({"MU"})
    assert (Q_USD_DEFAULT, Q_USD_MAX, MAX_CYCLES_MAX) == (Decimal(25), Decimal(50), 1)
    assert parse_limits("mu", "50", 1) == ("MU", Decimal(50), 1)
    with pytest.raises(Exception, match="whitelist"):
        parse_limits("BTC", "25", 1)
    with pytest.raises(Exception, match="q-usd"):
        parse_limits("MU", "50.01", 1)
    with pytest.raises(Exception, match="q-usd"):
        parse_limits("MU", "0", 1)
    with pytest.raises(Exception, match="max-cycles"):
        parse_limits("MU", "25", 2)


def test_each_missing_lock_is_a_refusal_and_the_default_is_dry_run() -> None:
    assert pilot_mode(live=False, understand=False, dry_run=False, enable_env=None) == "DRY_RUN"
    assert pilot_mode(live=False, understand=False, dry_run=True, enable_env="true") == "DRY_RUN"
    assert pilot_mode(live=True, understand=True, dry_run=False, enable_env="true") == "LIVE"
    with pytest.raises(Exception, match="ENABLE_LIVE_TRADING"):
        pilot_mode(live=True, understand=False, dry_run=False, enable_env="true")
    with pytest.raises(Exception, match="ENABLE_LIVE_TRADING"):
        pilot_mode(live=False, understand=True, dry_run=False, enable_env="true")
    with pytest.raises(Exception, match="ENABLE_LIVE_TRADING"):
        pilot_mode(live=True, understand=True, dry_run=False, enable_env="false")
    with pytest.raises(Exception, match="ENABLE_LIVE_TRADING"):
        pilot_mode(live=True, understand=True, dry_run=False, enable_env="True")
    with pytest.raises(Exception, match="dry-run"):
        pilot_mode(live=True, understand=True, dry_run=True, enable_env="true")


def test_fresh_manual_switch_is_the_only_allowed_blocker() -> None:
    clear = _report()
    assert [item["code"] for item in clear["blockers"]] == ["LIVE_TRADING_DISABLED"]
    assert admission_blockers(clear) == []
    assert clear["reconciliation"]["fresh"] is True
    stale_doc = _fresh()
    stale_doc["collected_at_ms"] = NOW_MS - RECONCILIATION_MAX_AGE_MS - 1
    stale = _report(reconciliation=stale_doc)
    assert "RECONCILIATION_STALE" in admission_blockers(stale)
    missing = _report(reconciliation=None)
    assert admission_blockers(missing)
    assert ENABLE_LIVE_TRADING is False
    assert gate.ENABLE_LIVE_TRADING is False


def test_plan_is_post_only_and_inside_the_notional() -> None:
    plan = _plan()
    assert plan["sendable"] is True
    assert plan["arcus_side"] == "BUY" and plan["entropy_side"] == "SELL"
    assert Decimal(plan["arcus_qty"]) == Decimal("0.24")
    assert Decimal(plan["arcus_price"]) == Decimal("100")
    assert Decimal(plan["entropy_price"]) == Decimal("100.2")
    assert Decimal(plan["notional_arcus"]) <= Decimal(25)
    assert Decimal(plan["notional_entropy"]) <= Decimal(25)
    short = _plan(direction=SHORT_ARCUS)
    assert short["arcus_side"] == "SELL" and short["entropy_side"] == "BUY"
    crossed = _plan(arcus_bid=Decimal("100"), arcus_ask=Decimal("100"))
    assert crossed["sendable"] is False
    tiny = _plan(q_usd=Decimal("1"))
    assert tiny["sendable"] is False
    assert actionable_direction(_phase15(), "MU") == LONG_ARCUS
    assert actionable_direction(_phase15(), "NVDA") is None


def test_entropy_asset_id_and_cancel_targets_do_not_guess() -> None:
    dexs = [None, {"name": "io", "fullName": "EntropyIO"}]
    meta = [{"universe": [{"name": "io:MU", "szDecimals": 2}, {"name": "io:NVDA", "szDecimals": 2}]}]
    asset = resolve_entropy_asset(dexs, meta, "MU")
    assert asset == {"coin": "io:MU", "sz_decimals": 2, "asset": 110000}
    targets, skipped = entropy_cancel_targets(
        [{"coin": "io:MU", "oid": 9}, {"coin": "io:NOPE", "oid": 3}, {"coin": "io:MU"}],
        {"io:MU": 110000})
    assert targets == [{"a": 110000, "o": 9}]
    assert skipped == 2
    with pytest.raises(Exception, match="perpDexs"):
        resolve_entropy_asset([], meta, "MU")


def test_residual_quantity_is_printed_and_a_missing_size_is_not_flat() -> None:
    entropy_rows, entropy_problem = entropy_residual_rows({"assetPositions": [
        {"position": {"coin": "io:MU", "szi": "-0.02"}},
        {"position": {"coin": "io:NVDA", "szi": "0"}},
    ]})
    assert entropy_problem is None
    text = render_residuals([], None, entropy_rows, None)
    assert "manual close required" in text and "entropy io:MU qty=-0.02" in text
    assert "flat" in render_residuals([], None, [], None)
    _rows, problem = arcus_residual_rows(
        {"positions": {"1": {"marketDisplayName": "MU-USD"}}, "total": 1})
    assert problem == "positions unverified"
    unverified = render_residuals([], problem, [], None)
    assert "do not assume flat" in unverified


def test_mainnet_exchange_post_is_not_on_the_general_or_testnet_path() -> None:
    mainnet = EnvironmentGuard("mainnet")
    with pytest.raises(EnvironmentViolation):
        mainnet.check_endpoint(VenueId.HYPERLIQUID, EXCHANGE)
    assert mainnet.check_entropy_pilot_exchange(EXCHANGE) == "api.hyperliquid.xyz"
    with pytest.raises(EnvironmentViolation):
        mainnet.check_entropy_pilot_exchange(ENTROPY_PUBLIC_INFO)
    with pytest.raises(EnvironmentViolation):
        EnvironmentGuard("testnet").check_entropy_pilot_exchange(EXCHANGE)
    with pytest.raises(BusinessRejectError):
        sign_l1_action(SK, {"type": "cancel", "cancels": []}, 1, is_mainnet=True)

    def refuse_socket(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("socket")

    with pytest.raises(EnvironmentViolation):
        post_entropy_mainnet(
            EnvironmentGuard("testnet"), SK, {"type": "cancel", "cancels": []}, 1, opener=refuse_socket)
    seen: list[str] = []

    def opener(req: Any, timeout: int = 10) -> _Body:
        seen.append(req.full_url)
        return _Body(b'{"status":"ok","response":{"type":"cancel","data":{"statuses":["success"]}}}')

    body = post_entropy_mainnet(
        mainnet, SK, {"type": "cancel", "cancels": []}, 1, opener=opener)
    assert body["status"] == "ok" and seen == [EXCHANGE]
    with pytest.raises(BusinessRejectError):
        post_entropy_info({"type": "order"}, opener=refuse_socket)


def test_dry_run_prints_the_plan_and_does_not_send(capsys: pytest.CaptureFixture[str]) -> None:
    script = _load("run_pilot_arcus_entropy.py")
    called: list[str] = []

    def place() -> None:
        called.append("place")

    def cancel() -> tuple[int, str]:
        called.append("cancel")
        return 0, "residual:\n  flat"

    assert script.main(
        ["--dry-run", "--symbol", "MU", "--q-usd", "25"],
        environ={}, books=_books(), report=_report(), phase15=_phase15(),
        place=place, cancel=cancel, install_signals=False) == 0
    out = capsys.readouterr().out
    assert "mode=DRY_RUN" in out and "orders_sent=false" in out
    assert "orders_sent=true" not in out
    assert "arcus BUY post-only" in out and "entropy SELL post-only" in out
    assert "live_admission=CLEAR" in out
    assert called == []
    assert script.ENABLE_LIVE_TRADING is False


@pytest.mark.parametrize("argv,env_flag", [
    (["--live"], "true"),
    (["--i-understand-mainnet-live"], "true"),
    (LIVE, None),
    (LIVE, "false"),
    (LIVE, "True"),
    (LIVE + ["--dry-run"], "true"),
])
def test_a_missing_lock_never_reaches_books_or_orders(
        argv: list[str], env_flag: str | None, capsys: pytest.CaptureFixture[str]) -> None:
    script = _load("run_pilot_arcus_entropy.py")

    def boom(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("locked run reached books or orders")

    assert script.main(
        argv, environ=_env(enabled=env_flag), books=boom, place=boom, cancel=boom,
        install_signals=False) == 1
    assert "refused" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [
    ["--q-usd", "50.01"],
    ["--q-usd", "0"],
    ["--symbol", "BTC"],
    ["--max-cycles", "2"],
])
def test_cap_violations_never_reach_books_or_orders(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    script = _load("run_pilot_arcus_entropy.py")

    def boom(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("cap refusal reached books or orders")

    assert script.main(argv, environ={}, books=boom, place=boom, cancel=boom, install_signals=False) == 1
    assert "refused" in capsys.readouterr().err


def test_live_is_refused_when_admission_is_not_clear(capsys: pytest.CaptureFixture[str]) -> None:
    script = _load("run_pilot_arcus_entropy.py")

    def boom(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("blocked admission reached books or orders")

    assert script.main(
        LIVE, environ=_env(), books=boom, report=_report(reconciliation=None), phase15=_phase15(),
        place=boom, cancel=boom, install_signals=False) == 1
    err = capsys.readouterr().err
    assert "admission" in err


def test_live_cycle_places_once_and_cancels_on_stop(capsys: pytest.CaptureFixture[str]) -> None:
    script = _load("run_pilot_arcus_entropy.py")
    stop = threading.Event()
    called: list[str] = []

    def place() -> None:
        called.append("place")
        stop.set()

    def cancel() -> tuple[int, str]:
        called.append("cancel")
        return 0, "residual:\n  flat"

    assert script.main(
        LIVE + ["--q-usd", "25", "--max-cycles", "1"],
        environ=_env(), books=_books(), report=_report(), phase15=_phase15(),
        place=place, cancel=cancel, stop=stop, install_signals=False) == 0
    assert called == ["place", "cancel"]
    out = capsys.readouterr().out
    assert "orders_sent=true" in out and "residual:" in out and "flat" in out


def test_stop_before_the_cycle_does_not_place(capsys: pytest.CaptureFixture[str]) -> None:
    script = _load("run_pilot_arcus_entropy.py")
    stop = threading.Event()
    stop.set()

    def place() -> None:
        raise AssertionError("stop was already set")

    assert script.main(
        LIVE, environ=_env(), books=_books(), report=_report(), phase15=_phase15(),
        place=place, cancel=lambda: (0, "residual:\n  flat"), stop=stop, install_signals=False) == 0
    assert "no order was sent" in capsys.readouterr().out


def test_emergency_dry_run_does_not_cancel_and_execute_prints_the_residual(
        capsys: pytest.CaptureFixture[str]) -> None:
    script = _load("emergency_cancel_arcus_entropy.py")
    called: list[str] = []

    def cancel() -> tuple[int, str]:
        called.append("cancel")
        return 2, "residual:\n  manual close required\n  entropy io:MU qty=-0.02"

    assert script.main(["--dry-run"], environ={}, cancel=cancel) == 0
    dry = capsys.readouterr().out
    assert "mode=DRY_RUN" in dry and "orders_sent=false" in dry and "cancel: not sent" in dry
    assert called == []
    assert script.main(["--execute"], environ={}, cancel=cancel) == 1
    assert called == []
    assert "missing" in capsys.readouterr().err
    assert script.main(["--execute", "--dry-run"], environ=_env(), cancel=cancel) == 1
    assert called == []
    assert script.main(["--execute"], environ=_env(), cancel=cancel) == 2
    assert called == ["cancel"]
    assert "entropy io:MU qty=-0.02" in capsys.readouterr().out
    assert script.ENABLE_LIVE_TRADING is False


def test_pilot_scripts_do_not_read_an_env_file_or_the_lighter_runner() -> None:
    for name in ("run_pilot_arcus_entropy.py", "emergency_cancel_arcus_entropy.py"):
        text = (ROOT / "scripts" / name).read_text()
        assert ".env.mainnet" not in text
        assert "load_dotenv" not in text
        assert "run_mainnet_live" not in text
    lighter = (ROOT / "scripts" / "run_mainnet_live.py").read_text()
    assert "exec_entropy_pilot" not in lighter
    assert "run_pilot_arcus_entropy" not in lighter
    assert "emergency_cancel_arcus_entropy" not in lighter
