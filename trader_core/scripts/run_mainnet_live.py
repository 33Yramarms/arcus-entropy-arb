#!/usr/bin/env python3
"""Sprint 6C: Arcus + Lighter MAINNET controlled small-size live runner (BTC only).

REAL ORDERS WITH REAL FUNDS. Refuses (exit 1, zero order calls) unless ALL of:

* ``--live`` AND ``--i-understand-mainnet-live``;
* caps: ``--q-usd`` <= 30 (default 15), ``--max-cycles`` <= 3 (default 1), ``--duration-s`` <= 600 (default 180);
* ``EnvironmentGuard("mainnet")`` (ARCUS_MAINNET / LIGHTER_MAINNET hosts only; testnet hosts and chain 300 /
  466324 refused), registry ids read this run from the public mainnet spec endpoints;
* pre-flight gate (trader_core.live_mainnet.preflight): Go signer ``/health`` (ok, env mainnet, chainId 304,
  singleKeyMode false, distinct key indexes), all positions 0 on both venues, available collateral >= 3 x q_usd on
  both, dead man's switch armed on both (Arcus 60 s, Lighter 360 s).

Credentials come from the process environment ONLY (no file is read): ``ARCUS_MAINNET_SK``,
``ARCUS_MAINNET_API_KEY``, ``ARCUS_MAINNET_ADDRESS``, ``ARCUS_MAINNET_ACCOUNT_INDEX``,
``LIGHTER_MAINNET_ACCOUNT_INDEX``, ``LIGHTER_MAINNET_TRADE_KEY_INDEX``, ``LIGHTER_MAINNET_DMS_KEY_INDEX`` and
``LIGHTER_SIGNER_URL`` (loopback Go signer started with ``LIGHTER_SIGNER_ENV=mainnet``; the Lighter keys live only in
that process). Values are never logged (install_redaction).

Outputs in ``--out-dir``: ``mainnet_live_report.json``, ``mainnet_live_report.md``, ``orders.jsonl``, ``oms.sqlite``.
Exit codes: 0 ok, 1 refused (flags / caps / environment / pre-flight), 2 flatten verification FAILED, 3 DMS halt.

Example (operator only; never run from CI or the dev box)::

    uv run python scripts/run_mainnet_live.py --live --i-understand-mainnet-live --q-usd 15 --max-cycles 1
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from trader_core.adapters import ArcusAdapter, LighterAdapter  # noqa: E402
from trader_core.aggregator import MultiVenueAggregator, VenueRuntimeConfig  # noqa: E402
from trader_core.clock import Clock, SystemClock  # noqa: E402
from trader_core.dead_man_switch import DeadManSwitchManager  # noqa: E402
from trader_core.dec import dstr  # noqa: E402
from trader_core.decision_loop import DecisionLoopConfig  # noqa: E402
from trader_core.exec_base import ARCUS_MAINNET, EnvironmentViolation, install_redaction  # noqa: E402
from trader_core.lighter_rest import parse_trades  # noqa: E402
from trader_core.live_mainnet import (DURATION_S_DEFAULT, EXIT_REFUSED, MAX_CYCLES_DEFAULT,  # noqa: E402
                                      MODES_DEFAULT, Q_USD_DEFAULT, MainnetLiveLimits, PreflightResult,
                                      build_live_session, check_live_flags, mainnet_dms_configs, mainnet_live_report,
                                      parse_modes, preflight, to_markdown)
from trader_core.live_testnet import LiveConfigError, check_positive_int  # noqa: E402
from trader_core.mainnet_shadow import MainnetShadowError, mainnet_guard, ws_urls  # noqa: E402
from trader_core.models import PAIR_ARCUS_LIGHTER, VenueId  # noqa: E402
from trader_core.oms_store import SqliteOmsStore  # noqa: E402
from trader_core.presets import mainnet_evaluator  # noqa: E402
from trader_core.registry import InstrumentRegistry  # noqa: E402
from trader_core.risk import RiskEngine, RiskLimits  # noqa: E402
from run_mainnet_shadow import DEFAULT_CONFIG, build_registry, public_get_json  # noqa: E402

A, L = VenueId.ARCUS, VenueId.LIGHTER
MAINNET_CHAIN_ID = 304
CRED_VARS = ("ARCUS_MAINNET_SK", "ARCUS_MAINNET_API_KEY", "ARCUS_MAINNET_ADDRESS", "ARCUS_MAINNET_ACCOUNT_INDEX",
             "LIGHTER_MAINNET_ACCOUNT_INDEX", "LIGHTER_MAINNET_TRADE_KEY_INDEX", "LIGHTER_MAINNET_DMS_KEY_INDEX",
             "LIGHTER_SIGNER_URL")
Fetch = Callable[[str], Any]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true", help="required (with --i-understand-mainnet-live)")
    ap.add_argument("--i-understand-mainnet-live", action="store_true")
    ap.add_argument("--symbol", default="BTC")
    ap.add_argument("--modes", default=MODES_DEFAULT, help="dual_taker | maker_a_taker_b | all")
    ap.add_argument("--q-usd", default=str(Q_USD_DEFAULT), help="per-leg notional, hard max 30")
    ap.add_argument("--max-cycles", type=int, default=MAX_CYCLES_DEFAULT, help="hard max 3")
    ap.add_argument("--max-attempts", type=int, default=None,
                    help="max open attempts incl. ABORTED cancels (1..30); max-cycles then counts non-ABORTED only")
    ap.add_argument("--duration-s", type=int, default=DURATION_S_DEFAULT, help="hard max 600")
    ap.add_argument("--slippage-bps", default="50")
    ap.add_argument("--hedge-slippage-bps", default=None,
                    help="max hedge slippage bps vs ref (default CoordinatorConfig 10)")
    ap.add_argument("--maker-cancel-drift-bps", default=None,
                    help="cancel resting maker if hedge leg drifts adversely beyond bps")
    ap.add_argument("--maker-min-keep-net-bps", default=None,
                    help="cancel resting maker if live net (theoretical_net - drift) drops below bps")
    ap.add_argument("--open-confirm-ticks", type=int, default=1,
                    help="consecutive qualifying arbitrage decision ticks in same direction before opening")
    ap.add_argument("--maker-timeout-s", type=int, default=10)
    ap.add_argument("--close-mode", default="dual_taker", help="dual_taker | maker_first")
    ap.add_argument("--policy", default="low-wear", help="low-wear | arbitrage")
    ap.add_argument("--min-net-bps", default="0", help="arbitrage policy threshold (risk-adjusted net bps)")
    ap.add_argument("--hold-s", type=int, default=20)
    ap.add_argument("--take-profit-bps", default=None,
                    help="early close OPEN group when live mark-to-market close bps >= threshold")
    ap.add_argument("--every-s", type=int, default=30)
    ap.add_argument("--warmup-s", type=int, default=5)
    ap.add_argument("--decide-ms", type=int, default=1_000)
    ap.add_argument("--reconcile-ms", type=int, default=3_000)
    ap.add_argument("--step-ms", type=int, default=250)
    ap.add_argument("--max-staleness-ms", type=int, default=5_000)
    ap.add_argument("--max-mid-diff-bps", default="100")
    ap.add_argument("--lighter-tier", default="standard")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--out-dir", default=str(ROOT / "reports" / "mainnet_live"))
    return ap.parse_args(argv)


def validate(args: argparse.Namespace) -> tuple[MainnetLiveLimits, RiskLimits, tuple]:
    """Every refusal happens here, before any socket, credential or adapter."""
    check_live_flags(live=bool(args.live), i_understand=bool(args.i_understand_mainnet_live))
    if args.symbol.upper() not in ("BTC", "ETH", "SOL", "NVDA", "SNDK", "CRCL", "MU"):
        raise LiveConfigError("only BTC, ETH, SOL, NVDA, SNDK, CRCL, MU are supported on the mainnet live runner")
    try:
        modes = parse_modes(args.modes)
    except ValueError as exc:
        raise LiveConfigError(str(exc)) from exc
    for n in ("hold_s", "every_s", "warmup_s", "decide_ms", "reconcile_ms", "step_ms", "max_staleness_ms",
              "maker_timeout_s", "open_confirm_ticks"):
        check_positive_int(f"--{n.replace('_', '-')}", getattr(args, n))
    lim = MainnetLiveLimits(q_usd=args.q_usd, max_cycles=args.max_cycles, duration_s=args.duration_s,
                            slippage_bps=args.slippage_bps, reconcile_ms=args.reconcile_ms, step_ms=args.step_ms,
                            maker_timeout_ms=args.maker_timeout_s * 1000, close_mode=args.close_mode,
                            hedge_slippage_bps=args.hedge_slippage_bps,
                            maker_cancel_drift_bps=args.maker_cancel_drift_bps,
                            maker_min_keep_net_bps=args.maker_min_keep_net_bps,
                            max_attempts=args.max_attempts)
    try:
        rl = RiskLimits(max_staleness_ms=args.max_staleness_ms,
                        max_cross_venue_mid_diff_bps=Decimal(str(args.max_mid_diff_bps)))
    except (ValueError, InvalidOperation) as exc:
        raise LiveConfigError(f"--max-mid-diff-bps: {exc}") from exc
    return lim, rl, modes


def _env(name: str) -> str:
    v = os.environ.get(name, "").strip()
    if not v:
        raise LiveConfigError(f"missing required environment variable {name}")
    return v


def _env_int(name: str) -> int:
    raw = _env(name)
    try:
        return int(raw)
    except ValueError as exc:
        raise LiveConfigError(f"{name} must be an integer") from exc


def build_execution(guard: Any, clock: Clock, registry: InstrumentRegistry) -> tuple[dict[VenueId, Any], Any, int, int]:
    """Mainnet execution adapters from the process environment only. Returns (adapters, health_fn, trade, dms)."""
    from trader_core.exec_arcus import ArcusExecution
    from trader_core.exec_lighter import LighterExecution, LocalHttpLighterSigner
    trade_idx = _env_int("LIGHTER_MAINNET_TRADE_KEY_INDEX")
    dms_idx = _env_int("LIGHTER_MAINNET_DMS_KEY_INDEX")
    arcus = ArcusExecution(guard, clock, registry, secret_hex=_env("ARCUS_MAINNET_SK"),
                           api_key_hex=_env("ARCUS_MAINNET_API_KEY"), address=_env("ARCUS_MAINNET_ADDRESS"),
                           account_index=_env_int("ARCUS_MAINNET_ACCOUNT_INDEX"),
                           rest_url=ARCUS_MAINNET.rest_url, ws_url=ARCUS_MAINNET.ws_url)
    lighter = LighterExecution(guard, clock, registry, signer=LocalHttpLighterSigner(_env("LIGHTER_SIGNER_URL")),
                               account_index=_env_int("LIGHTER_MAINNET_ACCOUNT_INDEX"), api_key_index=trade_idx,
                               dms_key_index=dms_idx, chain_id=MAINNET_CHAIN_ID)
    return {A: arcus, L: lighter}, lighter.verify_signer_health, trade_idx, dms_idx


def fill_sources(adapters: dict[VenueId, Any], registry: InstrumentRegistry, symbol: str) -> dict[VenueId, Any]:
    la, aa = registry.listing(L, symbol), registry.listing(A, symbol)
    lighter, arcus = adapters[L], adapters[A]

    async def lighter_fills() -> Any:
        body = await lighter.query_account_trades(market_id=la.market_id, limit=50)
        return parse_trades(body, account_index=lighter.account_index)

    async def arcus_fills() -> Any:
        return await arcus.query_fills(market=aa.native_symbol, limit=100)
    return {L: lighter_fills, A: arcus_fills}


def open_store(out: Path, created_ms: int) -> SqliteOmsStore:
    out.mkdir(parents=True, exist_ok=True)
    db = out / "oms.sqlite"
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    return SqliteOmsStore(db, created_ms=created_ms).open()


def write_outputs(out: Path, rep: dict, order_rows: list[dict] | None = None) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "mainnet_live_report.json").write_text(json.dumps(rep, indent=2, default=dstr))
    (out / "mainnet_live_report.md").write_text(to_markdown(rep))
    with open(out / "orders.jsonl", "w") as fh:
        for row in order_rows or []:
            fh.write(json.dumps(row, default=dstr) + "\n")


async def _close(adapters: dict[VenueId, Any]) -> None:
    for a in adapters.values():
        close = getattr(a, "aclose", None)
        if close is not None:
            await close()


async def run(args: argparse.Namespace, lim: MainnetLiveLimits, rl: RiskLimits, modes: tuple, guard: Any,
              registry: InstrumentRegistry, notes: list[str], *, build: Callable = build_execution,
              clock: Clock | None = None, transport_factory: Callable | None = None) -> int:
    clock = clock or SystemClock()
    sym = args.symbol.upper()
    out = Path(args.out_dir)
    risk = RiskEngine(rl, registry)
    try:
        adapters, health, trade_idx, dms_idx = build(guard, clock, registry)
        dms = DeadManSwitchManager(clock, adapters, risk, mainnet_dms_configs(trade_key_index=trade_idx,
                                                                              dms_key_index=dms_idx))
    except (LiveConfigError, EnvironmentViolation, ValueError) as exc:
        print(f"[mainnet-live] refused: {type(exc).__name__}: {exc}", file=sys.stderr)
        write_outputs(out, mainnet_live_report(None, guard, preflight_result=PreflightResult(), modes=modes,
                                               limits=lim, notes=notes + [f"refused: {exc}"]))
        return EXIT_REFUSED
    pf = await preflight(guard=guard, adapters=adapters, health=health, dms=dms, q_usd=lim.q_usd)
    if not pf.ok:
        failed = [c for c in pf.checks if not c.ok]
        print(f"[mainnet-live] pre-flight refused: {failed[-1].name if failed else '?'}: "
              f"{failed[-1].detail if failed else ''}", file=sys.stderr)
        write_outputs(out, mainnet_live_report(None, guard, preflight_result=pf, modes=modes, limits=lim,
                                               notes=notes, extra={"dms_events": [
                                                   {"ts_ms": e.ts_ms, "venue": e.venue.value, "kind": e.kind.value,
                                                    "level": e.level, "detail": e.detail} for e in dms.events]}))
        await _close(adapters)
        return EXIT_REFUSED
    la, aa = registry.listing(L, sym), registry.listing(A, sym)
    feeds = {A: ArcusAdapter([aa.native_symbol]), L: LighterAdapter({la.market_id: la.native_symbol})}
    agg = MultiVenueAggregator(clock, registry, feeds,
                               {v: VenueRuntimeConfig(max_staleness_ms=args.max_staleness_ms) for v in (A, L)})
    loop_cfg = DecisionLoopConfig(policy=args.policy, min_net_bps=Decimal(str(args.min_net_bps)),
                                  q_usd=lim.q_usd, hold_ms=args.hold_s * 1000,
                                  take_profit_bps=None if args.take_profit_bps is None else Decimal(str(args.take_profit_bps)),
                                  every_ms=args.every_s * 1000, decide_ms=args.decide_ms,
                                  warmup_ms=args.warmup_s * 1000, pairs=(PAIR_ARCUS_LIGHTER,),
                                  open_confirm_ticks=args.open_confirm_ticks)
    store = open_store(out, clock.now_ms())
    session = build_live_session(clock, registry, agg, store, guard=guard, adapters=adapters, dms=dms,
                                 fill_sources=fill_sources(adapters, registry, sym), limits=lim, risk=risk,
                                 evaluator=mainnet_evaluator(modes, use_registry_fees=True), loop_cfg=loop_cfg, preflight_result=pf, symbol=sym)
    urls = ws_urls(guard)
    feed_events: Counter = Counter()
    wake = asyncio.Event()
    arcus_ad = adapters.get(A)
    arcus_market = aa.native_symbol
    extra_subs = (
        {
            A: [
                {"type": "subscribe", "channel": "userFills", "id": arcus_ad.address,
                 "accountIndex": arcus_ad.account_index, "market": arcus_market, "snapshot": False},
                {"type": "subscribe", "channel": "orders", "id": arcus_ad.address,
                 "accountIndex": arcus_ad.account_index, "market": arcus_market, "snapshot": False},
            ]
        }
        if arcus_ad is not None and hasattr(arcus_ad, "address")
        else {}
    )

    def _on_ws_frame(v: VenueId, _ts_ms: int, _raw: str, msg: Any) -> None:
        if v is A and arcus_ad is not None and isinstance(msg, dict) and msg.get("channel") in ("orders", "userFills"):
            evs = arcus_ad.ingest_ws_frame(msg)
            if evs:
                for ev in evs:
                    session.gateway.push(ev)
                feed_events.update([f"arcus.private_{msg.get('channel')}"])
                wake.set()

    if transport_factory is None:
        from trader_core.live_transport import LiveTransport      # network module, imported only when running
        transport = LiveTransport(agg, clock, urls=urls, venues=(A, L),
                                  frame_tap=_on_ws_frame,
                                  extra_subscribes=extra_subs,
                                  event_tap=lambda v, kind, _d: feed_events.update([f"{v.value}.{kind}"]))
    else:
        transport = transport_factory(agg, clock, urls)
    stop, tstop = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
    except (NotImplementedError, RuntimeError):
        pass

    async def sleep(ms: int) -> None:
        if wake.is_set():
            wake.clear()
            return
        try:
            await asyncio.wait_for(wake.wait(), timeout=ms / 1000)
        except asyncio.TimeoutError:
            pass
        finally:
            wake.clear()

    ttask = asyncio.create_task(transport.run(tstop))
    try:
        reason = await session.run(stop, sleep)
    finally:
        tstop.set()
        await asyncio.gather(ttask, return_exceptions=True)
        await _close(adapters)
    rep = mainnet_live_report(session, guard, preflight_result=pf, modes=modes, limits=lim, notes=notes,
                              extra={"ws_urls": {v.value: u for v, u in urls.items()},
                                     "feed_events": dict(feed_events)})
    write_outputs(out, rep, session.order_rows())
    store.close()
    code = session.exit_code if session.exit_code is not None else 1
    fl = rep.get("flatten") or {}
    print(f"[mainnet-live] modes={args.modes} stop={reason} exit={code} cycles={rep['cycles']} "
          f"venue_orders_submitted={rep['venue_orders_submitted']} flatten_ok={fl.get('ok')} out={out}")
    if fl and not fl.get("ok"):
        print("!!! FLATTEN VERIFICATION FAILED: residual MAINNET position, see mainnet_live_report.md !!!",
              file=sys.stderr)
    return code


def main(argv: list[str] | None = None, *, fetch: Fetch = public_get_json, build: Callable = build_execution,
         clock: Clock | None = None, transport_factory: Callable | None = None) -> int:
    install_redaction()
    args = parse_args(argv)
    try:
        lim, rl, modes = validate(args)
        guard = mainnet_guard()
        registry, notes, meta = build_registry(guard, args, fetch)
    except (LiveConfigError, MainnetShadowError, EnvironmentViolation) as exc:
        print(f"[mainnet-live] refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    notes = [n for n in notes if not n.startswith("shadow only")]
    notes.insert(0, f"mode=LIVE env=mainnet symbol={args.symbol.upper()} modes={args.modes} q_usd={lim.q_usd} "
                    f"max_cycles={lim.max_cycles} duration_s={lim.duration_s} spec_ids={meta['market_ids']}")
    return asyncio.run(run(args, lim, rl, modes, guard, registry, notes, build=build, clock=clock,
                           transport_factory=transport_factory))


if __name__ == "__main__":
    sys.exit(main())
