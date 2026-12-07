#!/usr/bin/env python3
"""Sprint 6B: Arcus + Lighter MAINNET read-only shadow runner (BTC only).

Forced shadow, no flags to turn it off:
* ``EnvironmentGuard("mainnet")``: every URL goes through ``check_market_data_endpoint``. Testnet hosts, Lighter-on-
  Robinhood mainnet and chain ids 300 / 466324 are refused.
* Specs come from the public mainnet endpoints, read this run (Arcus ``GET /v1/markets``, Lighter
  ``GET /api/v1/orderBookDetails``). The registry must carry exactly those market ids; no mainnet id is hard-coded.
* Public websocket books (Arcus ``l2OrderbookUpdates``, Lighter ``order_book/{id}`` on ``?readonly=true``) feed the
  full DecisionLoop / RiskEngine (including the 6B cross-venue mid divergence breaker) / PairCoordinator /
  OrderManager. The OMS gateway is ``ShadowGateway``: zero venue orders, intended orders are logged.
* This script reads ZERO credentials (no environment variables, no dotenv files) and builds ZERO execution adapters
  (it imports no venue execution module). tests/test_mainnet_shadow.py enforces this statically and at runtime.

Outputs in ``--out-dir``: ``mainnet_shadow_report.json``, ``mainnet_shadow_report.md``, ``intended_orders.jsonl``.

Example::

    uv run python scripts/run_mainnet_shadow.py --duration-s 20
"""
from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.adapters import ArcusAdapter, LighterAdapter  # noqa: E402
from trader_core.aggregator import MultiVenueAggregator, VenueRuntimeConfig  # noqa: E402
from trader_core.clock import SystemClock  # noqa: E402
from trader_core.dec import dstr  # noqa: E402
from trader_core.decision_loop import DecisionLoopConfig  # noqa: E402
from trader_core.presets import mainnet_evaluator  # noqa: E402
from trader_core.live_testnet import (LiveConfigError, SessionLimits, check_positive_int,  # noqa: E402
                                      check_q_usd)
from trader_core.mainnet_shadow import (ARCUS_NATIVE, EnvironmentViolation, MainnetShadowError, build_shadow_session,  # noqa: E402
                                        check_registry_mainnet, live_market_ids, mainnet_guard, mainnet_report, mid_snapshot,
                                        MODES_DEFAULT, RunStats, parse_modes,
                                        overlay_specs, spec_urls, to_markdown, ws_urls)
from trader_core.models import PAIR_ARCUS_LIGHTER, VenueId  # noqa: E402
from trader_core.oms import MemoryOmsStore  # noqa: E402
from trader_core.registry import InstrumentRegistry  # noqa: E402
from trader_core.registry_sync import load_config, registry_from_config  # noqa: E402
from trader_core.risk import RiskLimits  # noqa: E402

A, L = VenueId.ARCUS, VenueId.LIGHTER
DEFAULT_CONFIG = ROOT / "config" / "instruments.json"
Fetch = Callable[[str], Any]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbol", default="BTC")
    ap.add_argument("--modes", default=MODES_DEFAULT, help="dual_taker | maker_a_taker_b | all (default maker_a_taker_b)")
    ap.add_argument("--sample-ms", type=int, default=1_000, help="run-stats sampling cadence")
    ap.add_argument("--duration-s", type=int, default=60)
    ap.add_argument("--q-usd", default="15", help="size of the logged (never sent) intended orders, <= 50")
    ap.add_argument("--max-cycles", type=int, default=2)
    ap.add_argument("--hold-s", type=int, default=20)
    ap.add_argument("--every-s", type=int, default=30)
    ap.add_argument("--warmup-s", type=int, default=5)
    ap.add_argument("--decide-ms", type=int, default=1_000)
    ap.add_argument("--step-ms", type=int, default=250)
    ap.add_argument("--max-staleness-ms", type=int, default=5_000)
    ap.add_argument("--max-mid-diff-bps", default="100", help="cross-venue mid divergence breaker (bps, > 0)")
    ap.add_argument("--lighter-tier", default="standard")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--out-dir", default=str(ROOT / "reports" / "mainnet_shadow"))
    return ap.parse_args(argv)


def validate(args: argparse.Namespace) -> tuple[SessionLimits, RiskLimits]:
    try:
        args.mode_tuple = parse_modes(args.modes)
    except ValueError as exc:
        raise LiveConfigError(str(exc)) from exc
    if args.symbol.upper() not in ARCUS_NATIVE:
        raise LiveConfigError(f"only {sorted(ARCUS_NATIVE)} is supported on the mainnet shadow runner")
    for n in ("sample_ms", "duration_s", "max_cycles", "hold_s", "every_s", "warmup_s", "decide_ms", "step_ms",
              "max_staleness_ms"):
        check_positive_int(f"--{n.replace('_', '-')}", getattr(args, n))
    lim = SessionLimits(q_usd=check_q_usd(args.q_usd), max_cycles=args.max_cycles,
                        duration_ms=args.duration_s * 1000, step_ms=args.step_ms)
    try:
        bps = Decimal(str(args.max_mid_diff_bps))
    except InvalidOperation as exc:
        raise LiveConfigError("--max-mid-diff-bps must be a decimal number") from exc
    try:
        rl = RiskLimits(max_staleness_ms=args.max_staleness_ms, max_cross_venue_mid_diff_bps=bps)
    except ValueError as exc:
        raise LiveConfigError(str(exc)) from exc
    return lim, rl


def public_get_json(url: str) -> Any:
    """Unauthenticated GET through the one audited network module (live_transport). The URL was guard-checked."""
    from trader_core.live_transport import public_get_json as _get      # network module, imported only when used
    return asyncio.run(_get(url))


def build_registry(guard: Any, args: argparse.Namespace, fetch: Fetch = public_get_json) -> tuple[
        InstrumentRegistry, list[str], dict[str, Any]]:
    sym = args.symbol.upper()
    urls = spec_urls(guard)                                   # guard-checked mainnet public spec URLs
    markets, details = fetch(urls[A]), fetch(urls[L])
    ids = live_market_ids(markets, details, sym)
    doc = overlay_specs(load_config(args.config), markets, details, [sym])
    reg = registry_from_config(doc, lighter_tier=args.lighter_tier, symbols=[sym])
    check_registry_mainnet(reg, sym, ids)
    la, aa = reg.listing(L, sym), reg.listing(A, sym)
    notes = [f"Lighter mainnet specs (orderBookDetails): {sym} market_id={la.market_id} tick={la.tick_size} "
             f"lot={la.lot_size} min_notional={la.min_notional}",
             f"Arcus mainnet specs (/v1/markets): {aa.native_symbol} market_id={aa.market_id} tick={aa.tick_size} "
             f"lot={aa.lot_size} min_notional={aa.min_notional}",
             "shadow only: no credential read, no execution adapter built, ShadowGateway"]
    meta = {"spec_urls": {v.value: u for v, u in urls.items()},
            "market_ids": {v.value: str(i) for v, i in ids.items()}}
    return reg, notes, meta


def write_outputs(out: Path, rep: dict) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "mainnet_shadow_report.json").write_text(json.dumps(rep, indent=2, default=dstr))
    (out / "mainnet_shadow_report.md").write_text(to_markdown(rep))
    with open(out / "intended_orders.jsonl", "w") as fh:
        for row in rep["intended_orders"]:
            fh.write(json.dumps(row, default=dstr) + "\n")


async def run(args: argparse.Namespace, guard: Any, lim: SessionLimits, rl: RiskLimits, registry: InstrumentRegistry,
              notes: list[str], meta: dict[str, Any]) -> int:
    from trader_core.live_transport import LiveTransport     # network module, imported only when running
    clock = SystemClock()
    sym = args.symbol.upper()
    urls = ws_urls(guard)
    la, aa = registry.listing(L, sym), registry.listing(A, sym)
    feeds = {A: ArcusAdapter([aa.native_symbol]), L: LighterAdapter({la.market_id: la.native_symbol})}
    agg = MultiVenueAggregator(clock, registry, feeds,
                               {v: VenueRuntimeConfig(max_staleness_ms=args.max_staleness_ms) for v in (A, L)})
    loop_cfg = DecisionLoopConfig(policy="low-wear", q_usd=lim.q_usd, hold_ms=args.hold_s * 1000,
                                  every_ms=args.every_s * 1000, decide_ms=args.decide_ms,
                                  warmup_ms=args.warmup_s * 1000, pairs=(PAIR_ARCUS_LIGHTER,))
    session = build_shadow_session(clock, registry, agg, MemoryOmsStore(), guard=guard, symbol=sym, limits=lim,
                                   risk_limits=rl, loop_cfg=loop_cfg,
                                   evaluator=mainnet_evaluator(args.mode_tuple))
    run_stats = RunStats(args.mode_tuple, rl.max_cross_venue_mid_diff_bps, sample_ms=args.sample_ms, q_usd=lim.q_usd)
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
        run_stats.sample(session)

    ttask = asyncio.create_task(transport.run(tstop))
    try:
        reason = await session.run(stop, sleep)
        last_mid = mid_snapshot(agg, sym, rl.max_cross_venue_mid_diff_bps)   # before the transport clears the books
    finally:
        tstop.set()
        await asyncio.gather(ttask, return_exceptions=True)
    feed_stats = {v.value: {k: getattr(s.stats, k) for k in ("connects", "disconnects", "frames", "sent", "conn_errors",
                                                         "last_error")}
             for v, s in transport.sessions.items()}
    rep = mainnet_report(session, guard, notes=notes, cross_mid=last_mid, stats=run_stats,
                         modes=args.mode_tuple,
                         extra={"ws_urls": {v.value: u for v, u in urls.items()}, "feed_stats": feed_stats,
                                "feed_events": dict(feed_events), **meta})
    out = Path(args.out_dir)
    write_outputs(out, rep)
    code = session.exit_code if session.exit_code is not None else 1
    cm = rep["cross_venue_mid"]
    print(f"[mainnet-shadow] stop={reason} exit={code} venue_orders_submitted={rep['venue_orders_submitted']} "
          f"intended={len(rep['intended_orders'])} rejects={rep['reject_codes']} mids={cm['mids']} "
          f"diff_bps={cm['diff_bps']} max_mid_diff_bps={rep.get('max_mid_diff_bps')} "
          f"divergence_rejects={rep['cross_venue_mid_divergence_rejects']} wear={rep.get('wear_by_mode')} out={out}")
    return code


def main(argv: list[str] | None = None, fetch: Fetch = public_get_json) -> int:
    args = parse_args(argv)
    try:
        lim, rl = validate(args)
        guard = mainnet_guard()
        registry, notes, meta = build_registry(guard, args, fetch)
    except (LiveConfigError, MainnetShadowError, EnvironmentViolation) as exc:
        print(f"[mainnet-shadow] refused: {exc}", file=sys.stderr)
        return 1
    notes.insert(0, f"mode=shadow(forced) env=mainnet symbol={args.symbol.upper()} q_usd={lim.q_usd} "
                    f"modes={args.modes} max_cycles={lim.max_cycles} duration_s={args.duration_s} "
                    f"max_mid_diff_bps={rl.max_cross_venue_mid_diff_bps}")
    return asyncio.run(run(args, guard, lim, rl, registry, notes, meta))


if __name__ == "__main__":
    sys.exit(main())
