"""Sprint 6B: mainnet read-only shadow runner, OFFLINE (FakeClock, sanitized public bodies, scripted books).
Nothing here touches the network, a credential or a venue."""
from __future__ import annotations

import ast
import asyncio
import json
import os
import pathlib
import subprocess
import sys
from decimal import Decimal
from typing import Any

import pytest

from conftest import A, H, L, World
from trader_core.dec import loads
from trader_core.decision_loop import DecisionLoopConfig
from trader_core.exec_base import EnvironmentGuard, EnvironmentViolation
from trader_core.live_testnet import SessionLimits, ShadowGateway
from trader_core.mainnet_shadow import (MainnetShadowError, build_shadow_session, check_registry_mainnet,
                                        live_market_ids, mainnet_guard, mainnet_report, mid_snapshot, overlay_specs,
                                        spec_urls, to_markdown, ws_urls)
from trader_core.models import PAIR_ARCUS_LIGHTER
from trader_core.oms import MemoryOmsStore
from trader_core.registry_sync import load_config, registry_from_config
from trader_core.risk import RiskLimits

D = Decimal
ROOT = pathlib.Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"
SCRIPT = ROOT / "scripts" / "run_mainnet_shadow.py"
MODULE = ROOT / "src" / "trader_core" / "mainnet_shadow.py"
sys.path.insert(0, str(ROOT / "scripts"))
import run_mainnet_shadow as script  # noqa: E402


def _bodies() -> tuple[Any, Any]:
    return (loads((FIX / "arcus_mainnet_markets_BTC-USD_sanitized.json").read_text()),
            loads((FIX / "lighter_mainnet_orderBookDetails_BTC_sanitized.json").read_text()))


def _fetch(url: str) -> Any:
    a, lt = _bodies()
    return a if url.endswith("/v1/markets") else lt


# ------------------------------------------------------------------ static: zero credentials, zero adapters
def _tree(path: pathlib.Path) -> ast.AST:
    return ast.parse(path.read_text())


def test_script_imports_no_execution_module_and_no_credential_source() -> None:
    tree = _tree(SCRIPT)
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            mods.add(n.module or "")
    assert not [m for m in mods if "exec_" in m], mods
    assert "os" not in {m.split(".")[0] for m in mods} and not [m for m in mods if "dotenv" in m]
    assert "run_testnet_smoke" not in mods and "run_testnet_live" not in mods      # they read .env / build adapters


def test_script_and_module_never_read_env_or_name_secrets() -> None:
    for path in (SCRIPT, MODULE):
        for n in ast.walk(_tree(path)):
            if isinstance(n, ast.Attribute):
                assert n.attr not in ("environ", "getenv", "environb"), f"{path.name}:{n.lineno}"
            if isinstance(n, ast.Name):
                assert n.id not in ("getenv", "environ", "load_dotenv", "env"), f"{path.name}:{n.lineno}"
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and len(n.value) < 80:
                assert "_SK" not in n.value and "_API_KEY" not in n.value and ".env" not in n.value, (
                    f"{path.name}:{n.lineno}: {n.value!r}")
        for n in ast.walk(_tree(path)):
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in n.names] + [getattr(n, "module", None) or ""]
                assert not [x for x in names if x.endswith(("Execution", "exec_arcus", "exec_lighter",
                                                                                "exec_hyperliquid"))]


def test_module_only_uses_exec_base_for_the_guard() -> None:
    mods = {n.module for n in ast.walk(_tree(MODULE)) if isinstance(n, ast.ImportFrom)}
    assert [m for m in mods if m and "exec_" in m] == ["exec_base"]


def test_importing_the_script_loads_no_execution_adapter_module() -> None:
    code = ("import sys; sys.path[:0] = [%r, %r]; import run_mainnet_shadow; "
            "bad = [m for m in sys.modules if m.startswith('trader_core.exec_') and m != 'trader_core.exec_base']; "
            "print('BAD', bad)" % (str(ROOT / "src"), str(ROOT / "scripts")))
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "BAD []"


# ------------------------------------------------------------------ mainnet isolation
def test_urls_are_mainnet_public_and_keep_the_full_url() -> None:
    g = mainnet_guard()
    assert spec_urls(g) == {A: "https://api.arcus.xyz/v1/markets",
                            L: "https://mainnet.zklighter.elliot.ai/api/v1/orderBookDetails"}
    assert ws_urls(g) == {A: "wss://api.arcus.xyz/v1/ws",
                          L: "wss://mainnet.zklighter.elliot.ai/stream?readonly=true"}


def test_testnet_guard_cannot_run_the_mainnet_shadow() -> None:
    tg = EnvironmentGuard()
    for fn in (spec_urls, ws_urls):
        with pytest.raises(MainnetShadowError):
            fn(tg)
    w = World()
    with pytest.raises(MainnetShadowError):
        build_shadow_session(w.clock, w.registry, w.agg, MemoryOmsStore(), guard=tg)
    for url, v in (("https://api.arcus.xyz/v1/markets", A), ("wss://mainnet.zklighter.elliot.ai/stream", L)):
        with pytest.raises(EnvironmentViolation):
            tg.check_market_data_endpoint(url, v)


def test_mainnet_guard_refuses_testnet_and_rh_hosts() -> None:
    g = mainnet_guard()
    for url, v in (("https://api.testnet.arcus.xyz/v1/markets", A), ("wss://api.rh-testnet.lighter.xyz/stream", L),
                   ("https://api.rh.lighter.xyz/api/v1/orderBookDetails", L)):
        with pytest.raises(EnvironmentViolation):
            g.check_market_data_endpoint(url, v)
    for chain in (300, 466324):
        with pytest.raises(EnvironmentViolation):
            g.check_chain_id(L, chain)


def test_main_refuses_bad_config_before_any_fetch() -> None:
    def boom(url: str) -> Any:
        raise AssertionError("network touched")
    for argv in (["--q-usd", "60"], ["--duration-s", "0"], ["--max-mid-diff-bps", "0"],
                 ["--max-mid-diff-bps", "x"], ["--symbol", "ETH"]):
        assert script.main(argv, boom) == 1


# ------------------------------------------------------------------ dynamic specs, never a hard-coded id
def test_registry_ids_come_from_the_mainnet_bodies() -> None:
    args = script.parse_args([])
    reg, notes, meta = script.build_registry(mainnet_guard(), args, _fetch)
    a, lt = _bodies()
    assert meta["market_ids"] == {"arcus": str(a["markets"][0]["marketId"]), "lighter": str(lt["order_book_details"][0]["market_id"])}
    assert reg.listing(L, "BTC").market_id == lt["order_book_details"][0]["market_id"] != 4096
    assert reg.listing(A, "BTC").tick_size == D(a["markets"][0]["tickSize"])
    assert any("Lighter mainnet specs" in n for n in notes)


def test_changed_body_ids_flow_through_and_testnet_id_is_refused() -> None:
    a, lt = _bodies()
    lt2 = json.loads(json.dumps(lt, default=str))
    lt2["order_book_details"][0]["market_id"] = 77
    reg = registry_from_config(overlay_specs(load_config(script.DEFAULT_CONFIG), a, lt2, ["BTC"]), symbols=["BTC"])
    assert reg.listing(L, "BTC").market_id == 77
    check_registry_mainnet(reg, "BTC", live_market_ids(a, lt2, "BTC"))
    with pytest.raises(MainnetShadowError):                                  # registry != body ids
        check_registry_mainnet(reg, "BTC", {A: 1, L: 1})
    lt3 = json.loads(json.dumps(lt, default=str))
    lt3["order_book_details"][0]["market_id"] = 4096
    with pytest.raises(MainnetShadowError, match="TESTNET"):
        script.build_registry(mainnet_guard(), script.parse_args([]), lambda u: a if u.endswith("/v1/markets") else lt3)


def test_symbol_missing_from_a_body_is_refused() -> None:
    a, lt = _bodies()
    with pytest.raises(MainnetShadowError):
        live_market_ids(a, {"order_book_details": []}, "BTC")


# ------------------------------------------------------------------ shadow run (zero credentials, zero orders)
class _EnvSpy(dict):
    def __init__(self, *a: Any, **k: Any) -> None:
        super().__init__(*a, **k)
        self.touched: list[str] = []

    def get(self, key: Any, default: Any = None) -> Any:
        self.touched.append(str(key))
        return super().get(key, default)

    def __getitem__(self, key: Any) -> Any:
        self.touched.append(str(key))
        return super().__getitem__(key)

    def __contains__(self, key: Any) -> bool:
        self.touched.append(str(key))
        return super().__contains__(key)


def _session(w: World, **limits: Any):
    risk = RiskLimits(max_staleness_ms=60_000, max_single_round_trip_wear_bps=D(10_000),
                      max_daily_wear_budget_usd=D(1_000))
    lc = DecisionLoopConfig(q_usd=D(20), hold_ms=4_000, every_ms=6_000, warmup_ms=1_000, basis_min_samples=1,
                            pairs=(PAIR_ARCUS_LIGHTER,))
    return build_shadow_session(w.clock, w.registry, w.agg, MemoryOmsStore(), guard=mainnet_guard(), limits=SessionLimits(
        duration_ms=15_000, reconcile_ms=500, terminal_poll_ms=2_000, **limits), risk_limits=risk, loop_cfg=lc)


def _run(s: Any, w: World) -> str:
    async def sleep(ms: int) -> None:
        w.clock.advance(ms)
        w.tick_arcus()
        w.tick_hl()
        w.tick_lighter()

    async def go() -> str:
        return await s.run(asyncio.Event(), sleep)
    return asyncio.run(go())


def test_shadow_session_has_no_adapter_no_dms_and_no_venue_orders(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = _EnvSpy({"ARCUS_MAINNET_SK": "x" * 8, "LIGHTER_MAINNET_TRADE_SK": "y" * 8})
    monkeypatch.setattr(os, "environ", spy)
    w = World()
    s = _session(w)
    assert isinstance(s.gateway, ShadowGateway) and s.adapters == {} and s.dms is None and s.fill_sources == {}
    _run(s, w)
    rep = mainnet_report(s, mainnet_guard(), notes=["t"])
    assert rep["venue_orders_submitted"] == 0 and rep["credentials_read"] == 0 and rep["execution_adapters"] == 0
    assert rep["environment"] == "mainnet" and rep["guard_env"] == "mainnet"
    assert len(rep["intended_orders"]) >= 2                                   # the loop did decide to trade (shadow)
    assert not [k for k in spy.touched if k.endswith(("_SK", "_API_KEY", "_ADDRESS"))], spy.touched
    text = json.dumps(rep, default=str) + to_markdown(rep)
    assert "x" * 8 not in text and "y" * 8 not in text


def test_divergence_breaker_blocks_shadow_opens_when_one_leg_is_frozen() -> None:
    w = World(px={A: "60000", H: "60000", L: "60800"})                         # 133 bps apart: frozen / halted leg
    s = _session(w)
    _run(s, w)
    rep = mainnet_report(s, mainnet_guard())
    assert rep["reject_codes"].get("CROSS_VENUE_MID_DIVERGENCE", 0) > 0, rep["reject_codes"]
    assert rep["venue_orders_submitted"] == 0 and rep["intended_orders"] == []
    cm = rep["cross_venue_mid"]
    assert cm["breaker_would_reject"] is True and D(cm["diff_bps"]) > 100


def test_mid_snapshot_math_and_missing_book() -> None:
    w = World(px={A: "60000", H: "60000", L: "60300"})
    snap = mid_snapshot(w.agg, "BTC", D(100))
    assert snap["breaker_would_reject"] is False and D(snap["diff_bps"]) == D("49.88")
    assert mid_snapshot(w.agg, "NOPE", D(100))["diff_bps"] is None


def test_report_files_are_written(tmp_path: pathlib.Path) -> None:
    w = World()
    s = _session(w)
    _run(s, w)
    rep = mainnet_report(s, mainnet_guard(), notes=["n"], extra={"ws_urls": {}, "spec_urls": {}, "market_ids": {}})
    script.write_outputs(tmp_path, rep)
    j = json.loads((tmp_path / "mainnet_shadow_report.json").read_text())
    assert j["environment"] == "mainnet" and j["venue_orders_submitted"] == 0
    md = (tmp_path / "mainnet_shadow_report.md").read_text()
    assert "Mainnet read-only shadow report" in md and "credentials read: **0**" in md
    assert (tmp_path / "intended_orders.jsonl").exists()


# ------------------------------------------------------------------ Sprint 6C: --modes, run stats, maker assumption
from trader_core.mainnet_shadow import MAKER_SHADOW_ASSUMPTION, RunStats, parse_modes  # noqa: E402
from trader_core.models import ExecutionMode as EM  # noqa: E402
from trader_core.presets import mainnet_evaluator  # noqa: E402


def test_parse_modes() -> None:
    assert parse_modes("dual_taker") == (EM.DUAL_TAKER,)
    assert parse_modes("maker_a_taker_b") == (EM.MAKER_A_TAKER_B,)
    assert parse_modes("all") == (EM.DUAL_TAKER, EM.MAKER_A_TAKER_B)
    for bad in ("", "maker", "MAKER_B_TAKER_A", "dual"):
        with pytest.raises(ValueError):
            parse_modes(bad)
    assert script.parse_args([]).modes == "maker_a_taker_b"
    assert script.main(["--modes", "nope"], lambda u: (_ for _ in ()).throw(AssertionError("net"))) == 1


def test_mainnet_evaluator_uses_user_fees() -> None:
    ev = mainnet_evaluator((EM.MAKER_A_TAKER_B,))
    assert ev.maker_fee_bps[A] == D("1.5") and ev.taker_fee_bps[L] == D(0)
    assert ev.execution_modes == (EM.MAKER_A_TAKER_B,)


def _mode_session(w: World, modes: tuple) -> Any:
    risk = RiskLimits(max_staleness_ms=60_000, max_single_round_trip_wear_bps=D(10_000),
                      max_daily_wear_budget_usd=D(1_000))
    lc = DecisionLoopConfig(q_usd=D(15), hold_ms=4_000, every_ms=6_000, warmup_ms=1_000, basis_min_samples=1,
                            pairs=(PAIR_ARCUS_LIGHTER,))
    return build_shadow_session(w.clock, w.registry, w.agg, MemoryOmsStore(), guard=mainnet_guard(),
                                limits=SessionLimits(q_usd=D(15), duration_ms=15_000, reconcile_ms=500,
                                                     terminal_poll_ms=2_000),
                                risk_limits=risk, loop_cfg=lc, evaluator=mainnet_evaluator(modes))


def _run_sampled(s: Any, w: World, stats: RunStats) -> None:
    async def sleep(ms: int) -> None:
        w.clock.advance(ms)
        w.tick_arcus()
        w.tick_hl()
        w.tick_lighter()
        stats.sample(s)

    async def go() -> None:
        await s.run(asyncio.Event(), sleep)
    asyncio.run(go())


def test_modes_all_reports_wear_for_both_modes_and_max_mid_diff() -> None:
    w = World(px={A: "60000", H: "60000", L: "60030"})
    modes = parse_modes("all")
    s = _mode_session(w, modes)
    stats = RunStats(modes, D(100), sample_ms=1_000, q_usd=D(15))
    _run_sampled(s, w, stats)
    rep = mainnet_report(s, mainnet_guard(), stats=stats, modes=modes)
    wm = rep["wear_by_mode"]
    assert set(wm) == {"DUAL_TAKER", "MAKER_A_TAKER_B"}
    for m in wm.values():
        assert m["samples"] > 0 and D(m["min_wear_bps"]) <= D(m["avg_wear_bps"]) <= D(m["max_wear_bps"])
    assert D(wm["MAKER_A_TAKER_B"]["avg_wear_bps"]) < D(wm["DUAL_TAKER"]["avg_wear_bps"])   # maker 1.5 vs taker 4.5
    assert D(rep["max_mid_diff_bps"]) == D("5.00") or D("4.9") < D(rep["max_mid_diff_bps"]) < D("5.1")
    assert rep["cross_venue_mid_divergence_rejects"] == 0 and rep["venue_orders_submitted"] == 0
    md = to_markdown(rep)
    assert "max_wear_bps" in md and "Maker-leg assumption" in md and MAKER_SHADOW_ASSUMPTION in md


def test_maker_mode_shadow_rests_post_only_at_the_arcus_touch_and_never_hedges() -> None:
    w = World()
    modes = parse_modes("maker_a_taker_b")
    s = _mode_session(w, modes)
    stats = RunStats(modes, D(100))
    _run_sampled(s, w, stats)
    rep = mainnet_report(s, mainnet_guard(), stats=stats, modes=modes)
    rows = rep["intended_orders"]
    assert rows, "the maker intent must be logged"
    makers = [r for r in rows if r["tif"] == "POST_ONLY"]
    assert makers and all(r["venue"] == "arcus" for r in makers)
    book = w.agg.state().book(A, "BTC")
    for r in makers:                                   # at the touch: buy at best bid / sell at best ask
        assert D(r["price"]) in (book.best_bid, book.best_ask)
    assert not [r for r in rows if r["venue"] == "lighter" and not r["reduce_only"]]   # no hedge without a fill
    assert rep["venue_orders_submitted"] == 0 and rep["maker_shadow_assumption"] == MAKER_SHADOW_ASSUMPTION
    assert rep["wear_by_mode"]["MAKER_A_TAKER_B"]["samples"] > 0


def test_divergence_rejects_are_counted_in_the_report() -> None:
    w = World(px={A: "60000", H: "60000", L: "60800"})
    modes = parse_modes("all")
    s = _mode_session(w, modes)
    stats = RunStats(modes, D(100))
    _run_sampled(s, w, stats)
    rep = mainnet_report(s, mainnet_guard(), stats=stats, modes=modes)
    assert rep["cross_venue_mid_divergence_rejects"] > 0
    assert rep["run_stats"]["breaker_would_reject_samples"] == rep["run_stats"]["mid_samples"] > 0
    assert D(rep["max_mid_diff_bps"]) > 100 and rep["intended_orders"] == []
