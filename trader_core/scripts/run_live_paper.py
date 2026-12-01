"""Sprint 5A: LIVE-BOOK paper trading on real millisecond L2 books (read-only public websockets).

    live_transport (Arcus / Hyperliquid / Lighter WS, read-only) -> MultiVenueAggregator -> evaluate_all
        -> RiskEngine -> PairCoordinator -> OrderManager (SQLite write-ahead) -> PaperExchange (live books)

NO private key, NO signature, NO order request to any venue: the only network traffic is the public market-data
websockets, the read-only spec check (REST GET / HL info), the HL ``l2Book`` reconciliation POSTs (info endpoint)
and the Kraken public Ticker peg poll. Every fill is SIMULATED by the paper engine on the live books.

    # green-poke-1 (Tokyo): 30 min, Lighter Standard, dual taker vs Arcus-maker / Lighter-taker on ARCUS<->LIGHTER
    uv run python scripts/run_live_paper.py --duration-s 1800 --symbols NVDA,BTC,SNDK --preset green-poke-1 \\
        --lighter-tier standard --policy low-wear --modes maker_a_taker_b --pairs arcus-lighter --q-usd 500 \\
        --out-dir reports/live_paper_tokyo_standard_maker_a

    # offline: replay a recording made with --record-frames (no network at all)
    uv run python scripts/run_live_paper.py --from-recording reports/<run>/frames.jsonl --preset green-poke-1 ...

Outputs (same layout as Sprint 4B run_paper_replay.py): paper_report.md / paper_report.json, orders.jsonl,
coordinator_events.jsonl, paper_oms.sqlite (+ frames.jsonl with --record-frames). Every report is labelled
LIVE-BOOK PAPER / SIMULATED and keeps theoretical spread (evaluator) apart from simulated fill PnL.

Lighter: the transport uses the documented ``?readonly=true`` stream (the plain URL answers code 20558 "restricted
jurisdiction" from US IPs).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
import time
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Awaitable, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.adapters import ArcusAdapter, HyperliquidAdapter, LighterAdapter  # noqa: E402
from trader_core.aggregator import MultiVenueAggregator, VenueRuntimeConfig  # noqa: E402
from trader_core.clock import Clock, FakeClock, SystemClock  # noqa: E402
from trader_core.dec import dstr, loads  # noqa: E402
from trader_core.evaluator import EvaluatorConfig  # noqa: E402
from trader_core.exec_base import install_redaction  # noqa: E402
from trader_core.live_paper import LivePaperConfig, LivePaperSession, to_markdown  # noqa: E402
from trader_core.live_transport import LiveTransport, PegPoller, RestReconcile, fetch_spec_bodies  # noqa: E402
from trader_core.models import ALL_PAIRS, ExecutionMode, VenueId  # noqa: E402
from trader_core.oms_store import SqliteOmsStore  # noqa: E402
from trader_core.peg_feed import PegFeed  # noqa: E402
from trader_core.presets import PRESETS  # noqa: E402
from trader_core.registry_sync import compare, ensure_consistent, load_config, parse_all, registry_from_config  # noqa: E402
from trader_core.risk import RiskLimits, StablecoinPegState  # noqa: E402

A, H, L = VenueId.ARCUS, VenueId.HYPERLIQUID, VenueId.LIGHTER
DEFAULT_CONFIG = ROOT / "config" / "instruments.json"
MODES = {"all": tuple(ExecutionMode), "dual_taker": (ExecutionMode.DUAL_TAKER,),
         "maker_a_taker_b": (ExecutionMode.MAKER_A_TAKER_B,), "maker_b_taker_a": (ExecutionMode.MAKER_B_TAKER_A,)}
PAIR_NAMES = {f"{p.a.value}-{p.b.value}": p for p in ALL_PAIRS}


def parse_pairs(text: str):  # noqa: ANN201
    if text in ("", "all"):
        return None
    out = []
    for name in text.split(","):
        name = name.strip().lower()
        if name not in PAIR_NAMES:
            raise SystemExit(f"unknown pair {name!r}; choose from {sorted(PAIR_NAMES)}")
        out.append(PAIR_NAMES[name])
    return tuple(out)


class Recorder:
    def __init__(self, path: Path | None) -> None:
        self.fh = open(path, "w") if path is not None else None

    def frame(self, venue: VenueId, recv_ms: int, raw: str, _msg: Any) -> None:
        if self.fh is not None:
            self.fh.write(json.dumps({"v": venue.value, "t": recv_ms, "raw": raw}) + "\n")

    def peg(self, state: StablecoinPegState | None) -> None:
        if self.fh is not None and state is not None:
            self.fh.write(json.dumps({"peg": {c: dstr(p) for c, p in state.prices_usd.items()}, "t": state.ts_ms,
                                      "src": state.source}) + "\n")

    def close(self) -> None:
        if self.fh is not None:
            self.fh.close()


def build(args: argparse.Namespace, clock: Clock):  # noqa: ANN201
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    registry = registry_from_config(load_config(args.config), lighter_tier=args.lighter_tier, symbols=symbols)
    preset = PRESETS[args.preset](args.lighter_tier) if args.preset != "none" else None
    ev = preset.evaluator if preset is not None else EvaluatorConfig()
    ev = replace(ev, execution_modes=MODES[args.modes])
    if args.latency_penalty_bps_per_ms is not None:
        ev = replace(ev, latency_bps_per_ms=Decimal(args.latency_penalty_bps_per_ms))
    limits = preset.risk if preset is not None else RiskLimits()
    runtime = preset.venue_runtime if preset is not None else MappingProxyType({v: VenueRuntimeConfig() for v in VenueId})
    natives = {v: [registry.listing(v, s).native_symbol for s in registry.symbols() if registry.listing(v, s)]
               for v in VenueId}
    lighter_ids = {registry.listing(L, s).market_id: registry.listing(L, s).native_symbol
                   for s in registry.symbols() if registry.listing(L, s)}
    adapters = {A: ArcusAdapter(natives[A]), H: HyperliquidAdapter(natives[H]), L: LighterAdapter(lighter_ids)}
    agg = MultiVenueAggregator(clock, registry, adapters, runtime)
    lat = dict(ev.network_latency_ms) if preset is not None else None
    cfg = LivePaperConfig(policy=args.policy, q_usd=Decimal(args.q_usd), hold_ms=args.hold_s * 1000,
                          every_ms=args.every_s * 1000, decide_ms=args.decide_ms, warmup_ms=args.warmup_s * 1000,
                          min_net_bps=Decimal(args.min_net_bps), basis_min_samples=args.basis_min_samples,
                          pairs=parse_pairs(args.pairs), close_mode=args.close_mode)
    return registry, preset, ev, limits, agg, natives, lat, cfg


def notes_for(args: argparse.Namespace, ev: EvaluatorConfig, mode_line: str) -> list[str]:
    return [f"preset={args.preset} lighter_tier={args.lighter_tier} q_usd={args.q_usd} hold_s={args.hold_s} "
            f"policy={args.policy} modes={args.modes} pairs={args.pairs or 'all'} close_mode={args.close_mode}",
            f"latency_bps_per_ms={ev.latency_bps_per_ms} (evaluator penalty; placeholder unless overridden) "
            f"network_latency_ms={dict((v.value, n) for v, n in ev.network_latency_ms.items())}",
            mode_line,
            "paper engine on LIVE books: no queue model, own fills do not deplete the book, deterministic latency + "
            "speed bumps; event processing granularity = --step-ms"]


def write_outputs(out: Path, session: LivePaperSession, rep: dict) -> None:
    (out / "paper_report.json").write_text(json.dumps(rep, indent=2, default=dstr))
    (out / "paper_report.md").write_text(to_markdown(rep))
    with open(out / "orders.jsonl", "w") as fh:
        for row in session.order_rows():
            fh.write(json.dumps(row) + "\n")
    with open(out / "coordinator_events.jsonl", "w") as fh:
        for row in session.event_rows():
            fh.write(json.dumps(row) + "\n")


def open_store(out: Path, created_ms: int) -> tuple[SqliteOmsStore, Path]:
    out.mkdir(parents=True, exist_ok=True)
    db = out / "paper_oms.sqlite"
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    return SqliteOmsStore(db, created_ms=created_ms).open(), db


async def run_live(args: argparse.Namespace, *, peg_fetch: Callable[[], Awaitable[Any]] | None = None,
                   hl_fetch: Callable[[str], Awaitable[Any]] | None = None) -> dict:
    clock = SystemClock()
    out = Path(args.out_dir)
    registry, preset, ev, limits, agg, natives, lat, cfg = build(args, clock)
    spec_line = "spec check skipped (--skip-spec-check)"
    if not args.skip_spec_check:
        bodies = await fetch_spec_bodies(clock)
        live = parse_all(bodies.arcus_markets, bodies.hl_meta, bodies.hl_spot_meta, bodies.lighter_order_book_details)
        rep_sync = ensure_consistent(compare(registry, live, bodies.fetched_ms))
        spec_line = f"registry_sync: {len(rep_sync.checked)} listings checked, 0 CRITICAL, {len(rep_sync.findings)} WARN"
        print(f"[registry_sync] {spec_line}")
    store, db = open_store(out, clock.now_ms())
    rec = Recorder(out / "frames.jsonl" if args.record_frames else None)
    feed = PegFeed()
    peg_events: Counter = Counter()

    def peg_fn() -> StablecoinPegState | None:
        return None if args.no_peg else feed.snapshot()
    session = LivePaperSession(clock, registry, agg, store, evaluator=ev, limits=limits, config=cfg, latency_ms=lat,
                               peg_fn=peg_fn)
    feed_events: Counter = Counter()

    def on_event(v: VenueId, kind: str, _detail: str) -> None:
        feed_events[f"{v.value}.{kind}"] += 1
    hl_rec = RestReconcile(tuple(natives[H]), fetch=hl_fetch) if not args.no_hl_reconcile else None
    transport = LiveTransport(agg, clock, frame_tap=rec.frame if args.record_frames else None, event_tap=on_event,
                              reconcile={H: hl_rec} if hl_rec is not None else None)
    poller = PegPoller(feed, clock, fetch=peg_fetch,
                       event_tap=lambda lvl, kind, d: peg_events.update([f"{lvl}.{kind}"]))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
    except (NotImplementedError, RuntimeError):
        pass
    t_end = clock.now_ms() + args.duration_s * 1000

    async def engine() -> None:
        last_peg = None
        drain_end = None
        while True:
            session.step()
            if args.record_frames and feed.last is not last_peg:
                last_peg = feed.last
                rec.peg(feed.last)
            now = clock.now_ms()
            if drain_end is None and (now >= t_end or stop.is_set()):
                session.begin_drain()
                drain_end = now + args.drain_s * 1000
            if drain_end is not None and (session.drained() or now >= drain_end):
                break
            await asyncio.sleep((session.next_wake_ms(args.step_ms) - now) / 1000)
        stop.set()

    tasks = [asyncio.create_task(transport.run(stop)), asyncio.create_task(engine())]
    if not args.no_peg:
        tasks.append(asyncio.create_task(poller.run(stop)))
    try:
        await asyncio.gather(*tasks)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        rec.close()
    stats = {v.value: {k: getattr(s.stats, k) for k in ("connects", "disconnects", "frames", "sent",
                                                         "adapter_reconnects", "watchdog_reconnects", "conn_errors",
                                                         "rest_reconciles", "last_error")}
             for v, s in transport.sessions.items()}
    hl = agg.adapters[H]
    arcus = agg.adapters[A]
    feeds = {
        "spec_check": spec_line,
        "sessions": stats,
        "events": dict(sorted(feed_events.items())),
        "arcus_market_rebuilds": {m: st.resubscribes for m, st in arcus.markets.items()},         # type: ignore[attr-defined]
        "hl_reconcile": {c: {"checks": st.reconcile_checks, "matches": st.reconcile_matches,       # type: ignore[attr-defined]
                             "mismatches": st.reconcile_mismatches, "skipped": st.reconcile_skipped}
                         for c, st in hl.coins.items()},                                           # type: ignore[attr-defined]
        "hl_reconcile_fetch_errors": hl_rec.errors if hl_rec is not None else None,
        "peg": {"source": "disabled (--no-peg): cross-stablecoin opens fail closed" if args.no_peg
                else "kraken public Ticker (30 s)", "degraded": feed.degraded, "reason": feed.degraded_reason,
                "successes": feed.successes, "failures": feed.failures, "events": dict(peg_events),
                "last": {c: dstr(p) for c, p in feed.last.prices_usd.items()} if feed.last else None},
    }
    rep = session.finalize(mode=args.modes, notes=notes_for(args, ev, "LIVE read-only websockets") +
                           [f"peg: {feeds['peg']['source']}"], extra={"feeds": feeds, "oms_db": str(db)})
    rep["source"] = "live read-only websockets (Arcus / Hyperliquid / Lighter ?readonly=true)"
    store.close()
    write_outputs(out, session, rep)
    return rep


def run_recording(args: argparse.Namespace) -> dict:
    """Deterministic OFFLINE replay of a ``frames.jsonl`` recording on a FakeClock (no network)."""
    rows = [json.loads(x) for x in Path(args.from_recording).read_text().splitlines() if x.strip()]
    rows.sort(key=lambda r: r["t"])
    if not rows:
        raise SystemExit("empty recording")
    clock = FakeClock(rows[0]["t"])
    out = Path(args.out_dir)
    registry, preset, ev, limits, agg, natives, lat, cfg = build(args, clock)
    store, db = open_store(out, clock.now_ms())
    peg: dict[str, StablecoinPegState | None] = {"s": None}
    session = LivePaperSession(clock, registry, agg, store, evaluator=ev, limits=limits, config=cfg, latency_ms=lat,
                               peg_fn=lambda: None if args.no_peg else peg["s"])
    for v in VenueId:
        agg.on_connected(v)
    end = rows[-1]["t"]
    i = 0
    drain_end = None
    while True:
        now = clock.now_ms()
        while i < len(rows) and rows[i]["t"] <= now:
            r = rows[i]
            i += 1
            if "peg" in r:
                peg["s"] = StablecoinPegState({c: Decimal(p) for c, p in r["peg"].items()}, r["t"], r.get("src", ""))
                continue
            msg = loads(r["raw"])
            if isinstance(msg, dict):
                agg.on_message(VenueId(r["v"]), msg)
        for v in VenueId:
            agg.on_tick(v)
        session.step()
        if drain_end is None and now >= end:
            session.begin_drain()
            drain_end = now + args.drain_s * 1000
        if drain_end is not None and (session.drained() or now >= drain_end):
            break
        nxt = session.next_wake_ms(args.step_ms)
        if i < len(rows):
            nxt = min(nxt, max(now + 1, rows[i]["t"]))
        clock.set(nxt)
    rep = session.finalize(mode=args.modes, notes=notes_for(args, ev, f"OFFLINE replay of {args.from_recording}"),
                           extra={"oms_db": str(db)})
    rep["source"] = f"recording:{args.from_recording}"
    store.close()
    write_outputs(out, session, rep)
    return rep


def make_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--duration-s", type=int, default=600)
    ap.add_argument("--symbols", default="NVDA,BTC,SNDK")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--preset", default="none", choices=("none", *sorted(PRESETS)))
    ap.add_argument("--lighter-tier", default="standard", choices=("standard", "premium", "plus"))
    ap.add_argument("--policy", default="low-wear", choices=("low-wear", "arbitrage"))
    ap.add_argument("--modes", default="all", choices=tuple(MODES))
    ap.add_argument("--pairs", default="all", help=f"comma list of {sorted(PAIR_NAMES)} or 'all'")
    ap.add_argument("--q-usd", default="500")
    ap.add_argument("--latency-penalty-bps-per-ms", default=None,
                    help="override the evaluator latency penalty coefficient (preset placeholder 0.01)")
    ap.add_argument("--min-net-bps", default="0", help="arbitrage policy: minimum risk-adjusted net bps")
    ap.add_argument("--hold-s", type=int, default=20)
    ap.add_argument("--every-s", type=int, default=30, help="low-wear policy: open cadence")
    ap.add_argument("--warmup-s", type=int, default=10)
    ap.add_argument("--decide-ms", type=int, default=1_000)
    ap.add_argument("--step-ms", type=int, default=5, help="engine wake-up granularity (paper latency precision)")
    ap.add_argument("--drain-s", type=int, default=30)
    ap.add_argument("--basis-min-samples", type=int, default=10)
    ap.add_argument("--out-dir", default=None, help="default reports/live_paper_<wall ms>")
    ap.add_argument("--record-frames", action="store_true", help="write frames.jsonl (offline replay input)")
    ap.add_argument("--from-recording", default=None, help="OFFLINE: replay a frames.jsonl (no network)")
    ap.add_argument("--skip-spec-check", action="store_true", help="skip the startup REST spec check")
    ap.add_argument("--no-hl-reconcile", action="store_true", help="disable the 60 s HL REST l2Book reconciliation")
    ap.add_argument("--no-peg", action="store_true", help="no peg feed (cross-stablecoin opens then fail closed)")
    ap.add_argument("--close-mode", default="dual_taker", choices=("dual_taker", "maker_first"),
                    help="low-wear close: dual IOC both legs, or Arcus maker first with taker fallback")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = make_parser().parse_args(argv)
    args.out_dir = args.out_dir or str(ROOT / "reports" / f"live_paper_{time.time_ns() // 1_000_000}")
    install_redaction()
    rep = run_recording(args) if args.from_recording else asyncio.run(run_live(args))
    print(to_markdown(rep))
    print(f"wrote {Path(args.out_dir) / 'paper_report.json'} and {Path(args.out_dir) / 'paper_report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
