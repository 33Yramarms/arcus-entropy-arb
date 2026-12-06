#!/usr/bin/env python3
"""Sprint 6A: Arcus + Lighter (RH) TESTNET continuous runner (BTC only).

Modes
* ``--shadow`` (default): real testnet public websockets (Arcus ``l2OrderbookUpdates``, Lighter RH
  ``order_book/4096`` on the ``?readonly=true`` stream) + the full DecisionLoop / RiskEngine / PairCoordinator /
  OrderManager. ZERO venue orders: the OMS gateway is ``ShadowGateway`` (holds no execution adapter) and any adapter is
  wrapped in ``ShadowExecution`` (order verbs raise). Without ``--arm-dms`` no credential is read at all.
* ``--shadow --arm-dms``: same, plus real testnet dead man's switch arm / renew / disarm (needs .env credentials).
* ``--live --i-understand-testnet-live``: real TESTNET orders, hard caps q_usd <= 50, max_cycles, duration,
  slippage <= 500 bps. The DMS is always armed in live mode; a failed arm sends nothing.

Shutdown (SIGINT / SIGTERM / --duration-s / --max-cycles / DMS breaker): stop opens -> cancel every open order ->
reduce-only IOC flatten of any residual venue position + verify zero -> disarm_all -> write ``live_report.json``,
``live_report.md``, ``orders.jsonl`` and ``oms.sqlite`` into ``--out-dir``. Exit 2 = flatten verification FAILED,
3 = halted by the DMS breaker (flatten ok), 1 = refused configuration.

Every URL goes through ``EnvironmentGuard("testnet")`` (mainnet hosts and Lighter chain 304 refused); the registry is
built from the public testnet spec endpoints (Arcus ``/v1/markets``, Lighter RH ``/api/v1/orderBookDetails``) and must
carry Lighter BTC market_id 4096. Credentials come from the environment only (see .env.example).

Examples::

    uv run python scripts/run_testnet_live.py --shadow --duration-s 300
    uv run python scripts/run_testnet_live.py --shadow --arm-dms --duration-s 600
    uv run python scripts/run_testnet_live.py --live --i-understand-testnet-live --q-usd 20 --max-cycles 2
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from trader_core.adapters import ArcusAdapter, LighterAdapter  # noqa: E402
from trader_core.aggregator import MultiVenueAggregator, VenueRuntimeConfig  # noqa: E402
from trader_core.clock import Clock, SystemClock  # noqa: E402
from trader_core.dead_man_switch import DeadManSwitchManager, DmsVenueConfig, lighter_dms_config  # noqa: E402
from trader_core.dec import dstr  # noqa: E402
from trader_core.decision_loop import DecisionLoopConfig  # noqa: E402
from trader_core.evaluator import EvaluatorConfig  # noqa: E402
from trader_core.exec_arcus import (TESTNET_REST as ARCUS_REST, TESTNET_WS as ARCUS_WS,  # noqa: E402
                                    ArcusExecution, fetch_markets)
from trader_core.exec_base import (DEFAULT_LIGHTER_PROFILE, EnvironmentGuard, EnvironmentViolation,  # noqa: E402
                                   install_redaction)
from trader_core.exec_lighter import (TESTNET_CHAIN_ID, LighterExecution, LocalHttpLighterSigner,  # noqa: E402
                                      OfficialLighterSigner, fetch_public_json)
from trader_core.lighter_rest import parse_trades  # noqa: E402
from trader_core.live_testnet import (DURATION_S_DEFAULT, MAX_CYCLES_DEFAULT, Q_USD_DEFAULT,  # noqa: E402
                                      RECONCILE_MS_DEFAULT, SLIPPAGE_BPS_DEFAULT, STEP_MS_DEFAULT, LiveConfigError,
                                      SessionLimits, ShadowExecution, TestnetLiveSession, check_mode_flags,
                                      check_positive_int, check_q_usd, check_registry_testnet, check_slippage_bps,
                                      check_testnet_urls, to_markdown)
from trader_core.models import PAIR_ARCUS_LIGHTER, VenueId  # noqa: E402
from trader_core.oms_store import SqliteOmsStore  # noqa: E402
from trader_core.registry import InstrumentRegistry  # noqa: E402
from trader_core.registry_sync import load_config, registry_from_config  # noqa: E402
from trader_core.risk import RiskLimits  # noqa: E402
from run_testnet_smoke import env, load_dotenv, overlay_arcus_specs, overlay_lighter_specs  # noqa: E402

A, L = VenueId.ARCUS, VenueId.LIGHTER
DEFAULT_CONFIG = ROOT / "config" / "instruments.json"
ARCUS_NATIVE = {"BTC": "BTC-USD"}
LIGHTER_TESTNET_WS = DEFAULT_LIGHTER_PROFILE.ws_url + "?readonly=true"   # documented read-only stream
MAX_STALENESS_MS_DEFAULT = 10_000


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--shadow", action="store_true", help="default: zero venue orders")
    mode.add_argument("--live", action="store_true", help="real TESTNET orders (needs --i-understand-testnet-live)")
    ap.add_argument("--i-understand-testnet-live", action="store_true")
    ap.add_argument("--arm-dms", action="store_true", help="shadow: also arm / renew / disarm the real testnet DMS")
    ap.add_argument("--symbol", default="BTC")
    ap.add_argument("--q-usd", default=str(Q_USD_DEFAULT))
    ap.add_argument("--max-cycles", type=int, default=MAX_CYCLES_DEFAULT)
    ap.add_argument("--duration-s", type=int, default=DURATION_S_DEFAULT)
    ap.add_argument("--slippage-bps", default=str(SLIPPAGE_BPS_DEFAULT))
    ap.add_argument("--hold-s", type=int, default=20)
    ap.add_argument("--every-s", type=int, default=30)
    ap.add_argument("--warmup-s", type=int, default=5)
    ap.add_argument("--decide-ms", type=int, default=1_000)
    ap.add_argument("--reconcile-ms", type=int, default=RECONCILE_MS_DEFAULT)
    ap.add_argument("--step-ms", type=int, default=STEP_MS_DEFAULT)
    ap.add_argument("--max-staleness-ms", type=int, default=MAX_STALENESS_MS_DEFAULT,
                    help="aggregator + risk staleness bound (testnet books are quieter than mainnet)")
    ap.add_argument("--lighter-tier", default="standard")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--out-dir", default=str(ROOT / "reports" / "testnet_live"))
    return ap.parse_args(argv)


def validate(args: argparse.Namespace) -> tuple[str, SessionLimits]:
    """Every refusal happens here, before any socket or credential is touched."""
    mode = check_mode_flags(live=bool(args.live), i_understand=bool(args.i_understand_testnet_live))
    if args.symbol.upper() not in ARCUS_NATIVE:
        raise LiveConfigError(f"only {sorted(ARCUS_NATIVE)} is supported on the testnet runner")
    for n in ("max_cycles", "duration_s", "hold_s", "every_s", "decide_ms", "reconcile_ms", "step_ms",
              "max_staleness_ms"):
        check_positive_int(f"--{n.replace('_', '-')}", getattr(args, n))
    lim = SessionLimits(q_usd=check_q_usd(args.q_usd), max_cycles=args.max_cycles,
                        duration_ms=args.duration_s * 1000, slippage_bps=check_slippage_bps(args.slippage_bps),
                        reconcile_ms=args.reconcile_ms, step_ms=args.step_ms)
    return mode, lim


def testnet_urls(guard: EnvironmentGuard) -> dict[VenueId, str]:
    return check_testnet_urls(guard, {A: ARCUS_WS, L: LIGHTER_TESTNET_WS}, lighter_chain_id=TESTNET_CHAIN_ID)


def build_registry(guard: EnvironmentGuard, args: argparse.Namespace) -> tuple[InstrumentRegistry, list[str]]:
    """Public, unauthenticated, guard-checked spec GETs (testnet hosts only)."""
    sym = args.symbol.upper()
    doc = load_config(args.config)
    details = fetch_public_json(DEFAULT_LIGHTER_PROFILE.rest_url.rstrip("/") + "/api/v1/orderBookDetails",
                                guard=guard)
    doc = overlay_lighter_specs(doc, details, [sym])
    markets = fetch_markets(guard, ARCUS_REST, ARCUS_NATIVE[sym])
    doc = overlay_arcus_specs(doc, markets, [sym])
    reg = registry_from_config(doc, lighter_tier=args.lighter_tier, symbols=[sym])
    check_registry_testnet(reg, sym)
    la, aa = reg.listing(L, sym), reg.listing(A, sym)
    notes = [f"Lighter RH specs (orderBookDetails): {sym} market_id={la.market_id} tick={la.tick_size} "
             f"lot={la.lot_size} min_notional={la.min_notional}",
             f"Arcus testnet specs (/v1/markets): {aa.native_symbol} market_id={aa.market_id} tick={aa.tick_size} "
             f"lot={aa.lot_size} min_notional={aa.min_notional}"]
    return reg, notes


def build_execution(guard: EnvironmentGuard, clock: Clock, registry: InstrumentRegistry) -> tuple[
        dict[VenueId, Any], dict[VenueId, DmsVenueConfig]]:
    """Real testnet execution adapters from the environment (never from files in the repo)."""
    load_dotenv(ROOT / ".env")
    load_dotenv(Path.cwd() / ".env")
    arcus = ArcusExecution(guard, clock, registry, secret_hex=env("ARCUS_TESTNET_SK"),
                           api_key_hex=env("ARCUS_TESTNET_API_KEY"), address=env("ARCUS_TESTNET_ADDRESS"),
                           account_index=int(os.environ.get("ARCUS_TESTNET_ACCOUNT_INDEX", "0")),
                           rest_url=ARCUS_REST, ws_url=ARCUS_WS)
    trade_idx = int(os.environ.get("LIGHTER_TESTNET_API_KEY_INDEX", "4"))
    dms_raw = os.environ.get("LIGHTER_TESTNET_DMS_KEY_INDEX", "").strip()
    dms_idx = int(dms_raw) if dms_raw else trade_idx          # single-key mode by default
    l_cfg = lighter_dms_config(dms_key_slot=dms_idx, order_key_slot=trade_idx)
    signer_url = os.environ.get("LIGHTER_SIGNER_URL", "").strip()
    signer = LocalHttpLighterSigner(signer_url) if signer_url else OfficialLighterSigner()
    lighter = LighterExecution(guard, clock, registry, signer=signer,
                               account_index=int(env("LIGHTER_TESTNET_ACCOUNT_INDEX")),
                               api_key_index=trade_idx, dms_key_index=dms_idx, chain_id=TESTNET_CHAIN_ID)
    return {A: arcus, L: lighter}, {A: DmsVenueConfig(A), L: l_cfg}


def fill_sources(adapters: dict[VenueId, Any], registry: InstrumentRegistry, symbol: str) -> dict[VenueId, Any]:
    la, aa = registry.listing(L, symbol), registry.listing(A, symbol)
    lighter, arcus = adapters[L], adapters[A]

    async def lighter_fills() -> Any:
        body = await lighter.query_account_trades(market_id=la.market_id, limit=50)
        return parse_trades(body, account_index=lighter.account_index)      # 1e-6 fee scale

    async def arcus_fills() -> Any:
        return await arcus.query_fills(market=aa.native_symbol, limit=100)
    return {L: lighter_fills, A: arcus_fills}


def open_store(out: Path, created_ms: int) -> SqliteOmsStore:
    out.mkdir(parents=True, exist_ok=True)
    db = out / "oms.sqlite"
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    return SqliteOmsStore(db, created_ms=created_ms).open()


def write_outputs(out: Path, session: TestnetLiveSession, rep: dict) -> None:
    (out / "live_report.json").write_text(json.dumps(rep, indent=2, default=dstr))
    (out / "live_report.md").write_text(to_markdown(rep))
    with open(out / "orders.jsonl", "w") as fh:
        for row in session.order_rows():
            fh.write(json.dumps(row, default=dstr) + "\n")


async def run(args: argparse.Namespace, mode: str, lim: SessionLimits, guard: EnvironmentGuard,
              registry: InstrumentRegistry, urls: dict[VenueId, str], notes: list[str]) -> int:
    from trader_core.live_transport import LiveTransport     # network module, imported only when running
    clock = SystemClock()
    sym = args.symbol.upper()
    out = Path(args.out_dir)
    la, aa = registry.listing(L, sym), registry.listing(A, sym)
    feeds = {A: ArcusAdapter([aa.native_symbol]), L: LighterAdapter({la.market_id: la.native_symbol})}
    runtime = {v: VenueRuntimeConfig(max_staleness_ms=args.max_staleness_ms) for v in (A, L)}
    agg = MultiVenueAggregator(clock, registry, feeds, runtime)
    adapters: dict[VenueId, Any] = {}
    dms = None
    sources: dict[VenueId, Any] = {}
    risk_limits = RiskLimits(max_staleness_ms=args.max_staleness_ms)
    if mode == "live" or args.arm_dms:
        real, cfgs = build_execution(guard, clock, registry)
        if mode == "live":
            adapters = real
            sources = fill_sources(real, registry, sym)
        else:
            adapters = {v: ShadowExecution(v, a, allow_dms=True) for v, a in real.items()}
        from trader_core.risk import RiskEngine
        risk = RiskEngine(risk_limits, registry)
        dms = DeadManSwitchManager(clock, adapters, risk, cfgs)
    else:
        risk = None
        notes.append("shadow without --arm-dms: no credential read, no execution adapter built")
    store = open_store(out, clock.now_ms())
    loop_cfg = DecisionLoopConfig(policy="low-wear", q_usd=lim.q_usd, hold_ms=args.hold_s * 1000,
                                  every_ms=args.every_s * 1000, decide_ms=args.decide_ms,
                                  warmup_ms=args.warmup_s * 1000, pairs=(PAIR_ARCUS_LIGHTER,))
    session = TestnetLiveSession(clock, registry, agg, store, mode=mode, symbol=sym, limits=lim, adapters=adapters,
                                 fill_sources=sources, dms=dms, evaluator=EvaluatorConfig(), risk_limits=risk_limits,
                                 loop_cfg=loop_cfg, risk=risk)
    feed_events: Counter = Counter()
    transport = LiveTransport(agg, clock, urls=urls, venues=(A, L),
                              event_tap=lambda v, kind, _d: feed_events.update([f"{v.value}.{kind}"]))
    stop, tstop = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
    except (NotImplementedError, RuntimeError):
        pass

    async def sleep(ms: int) -> None:
        await asyncio.sleep(ms / 1000)

    ttask = asyncio.create_task(transport.run(tstop))
    try:
        reason = await session.run(stop, sleep)
    finally:
        tstop.set()
        await asyncio.gather(ttask, return_exceptions=True)
        for a in adapters.values():
            close = getattr(a, "aclose", None)
            if close is not None:
                await close()
    stats = {v.value: {k: getattr(s.stats, k) for k in ("connects", "disconnects", "frames", "sent", "conn_errors",
                                                         "last_error")}
             for v, s in transport.sessions.items()}
    rep = session.report(notes=notes, extra={"ws_urls": {v.value: u for v, u in urls.items()},
                                             "feed_stats": stats, "feed_events": dict(feed_events),
                                             "arm_dms": bool(args.arm_dms or mode == "live")})
    write_outputs(out, session, rep)
    store.close()
    code = session.exit_code if session.exit_code is not None else 1
    fl = rep.get("flatten") or {}
    print(f"[testnet-live] mode={mode} stop={reason} exit={code} cycles={rep['cycles']} "
          f"venue_orders_submitted={rep['venue_orders_submitted']} intended={len(rep['intended_orders'])} "
          f"flatten_ok={fl.get('ok')} out={out}")
    if fl and not fl.get("ok"):
        print("!!! FLATTEN VERIFICATION FAILED: residual TESTNET position, see live_report.md !!!", file=sys.stderr)
    return code


def main(argv: list[str] | None = None) -> int:
    install_redaction()
    args = parse_args(argv)
    try:
        mode, lim = validate(args)
        guard = EnvironmentGuard("testnet")
        urls = testnet_urls(guard)
        registry, notes = build_registry(guard, args)
    except (LiveConfigError, EnvironmentViolation) as exc:
        print(f"[testnet-live] refused: {exc}", file=sys.stderr)
        return 1
    notes.insert(0, f"mode={mode} symbol={args.symbol.upper()} q_usd={lim.q_usd} max_cycles={lim.max_cycles} "
                    f"duration_s={args.duration_s} slippage_bps={lim.slippage_bps} arm_dms={args.arm_dms}")
    return asyncio.run(run(args, mode, lim, guard, registry, urls, notes))


if __name__ == "__main__":
    sys.exit(main())
