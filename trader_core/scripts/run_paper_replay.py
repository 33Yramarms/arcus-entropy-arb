"""Sprint 4B paper replay: Aggregator -> Evaluator -> RiskEngine -> PairCoordinator -> OMS -> PaperExchange.

OFFLINE ONLY: reads a Sprint 4A ``smoke.sqlite`` (``book_snapshot_long``) or generates a deterministic synthetic L2
feed, and trades against the PAPER exchange. No network, no keys, no venue order requests.

    # green-poke-1 (Tokyo) smoke DB, Lighter Premium, maker/taker modes allowed, low-wear policy
    uv run python scripts/run_paper_replay.py \\
        --sqlite reports/smoke_tokyo_20261130_2005/smoke.sqlite \\
        --preset green-poke-1 --lighter-tier premium --modes all --policy low-wear --q-usd 500

    # synthetic L2 (no data needed)
    uv run python scripts/run_paper_replay.py --synthetic --duration-s 600 --policy arbitrage

IMPORTANT: 4A smoke DBs only record L1 + total visible depth + level count every ~5 s (no per-level L2). The replay
rebuilds an L1-anchored SYNTHETIC ladder (tick-spaced levels, recorded depth × --depth-haircut spread evenly) and
holds each sample until the next one (sample-and-hold). Every number in the report is SIMULATED — see DISCLAIMER.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.aggregator import MultiVenueAggregator, VenueRuntimeConfig  # noqa: E402
from trader_core.clock import FakeClock  # noqa: E402
from trader_core.coordinator import ACTIVE, CoordinatorConfig, GroupStatus, PairCoordinator  # noqa: E402
from trader_core.dec import ZERO, dstr  # noqa: E402
from trader_core.evaluator import BasisTracker, EvaluatorConfig, evaluate_all  # noqa: E402
from trader_core.models import ExecutionMode, OpportunityStatus, VenueId  # noqa: E402
from trader_core.oms import LegRole, OmsConfig, OrderManager, OrderStatus  # noqa: E402
from trader_core.oms_store import SqliteOmsStore  # noqa: E402
from trader_core.paper_exchange import PaperExchange, default_rules  # noqa: E402
from trader_core.presets import PRESETS  # noqa: E402
from trader_core.registry import VENUE_COLLATERAL  # noqa: E402
from trader_core.registry_sync import load_config, registry_from_config  # noqa: E402
from trader_core.replay import (DISCLAIMER, ReplayAdapter, ReplayMetrics, group_summary_rows,  # noqa: E402
                                ladder_from_summary, synthetic_series)
from trader_core.risk import RiskEngine, RiskLimits, StablecoinPegState  # noqa: E402

DEFAULT_CONFIG = ROOT / "config" / "instruments.json"
SYNTH_PX = {"BTC": Decimal(60000), "NVDA": Decimal(180), "SNDK": Decimal(60)}


def ladder_step(venue: VenueId, px: Decimal, tick: Decimal) -> Decimal:
    if venue is VenueId.HYPERLIQUID:                    # HL prices: max 5 significant figures
        return max(tick, Decimal(1).scaleb(px.adjusted() - 4))
    return tick


def load_sqlite_feed(path: Path, registry, haircut: Decimal):  # noqa: ANN001, ANN201
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT ts_ms, venue, symbol, metric, value FROM book_snapshot_long ORDER BY ts_ms").fetchall()
    finally:
        con.close()
    feed = []
    for r in group_summary_rows(rows):
        if r.symbol not in registry.symbols():
            continue
        lst = registry.listing(r.venue, r.symbol)
        if lst is None:
            continue
        if not r.healthy:
            feed.append((r.ts_ms, r.venue, {"type": "replay_invalidate", "symbol": lst.native_symbol}))
            continue
        m = r.metrics
        bb, ba = Decimal(m["best_bid"]), Decimal(m["best_ask"])
        bids, asks = ladder_from_summary(bb, ba, Decimal(m["bid_depth_usd"]), Decimal(m["ask_depth_usd"]),
                                         int(m.get("levels_bid") or 1), int(m.get("levels_ask") or 1),
                                         ladder_step(r.venue, bb, lst.tick_size), lst.lot_size, haircut)
        feed.append((r.ts_ms, r.venue, {"type": "replay_book", "symbol": lst.native_symbol,
                                        "bids": [[str(p), str(s)] for p, s in bids],
                                        "asks": [[str(p), str(s)] for p, s in asks]}))
    return feed


def synthetic_feed(registry, start_ms: int, duration_ms: int, seed: int, level_usd: Decimal):  # noqa: ANN001, ANN201
    syms = {s: SYNTH_PX.get(s, Decimal(100)) for s in registry.symbols()}
    venues = [v for v in VenueId if all(registry.listing(v, s) is not None for s in syms)]
    ticks = {}
    for v in venues:
        for s in syms:
            lst = registry.listing(v, s)
            ticks[(v, s)] = ladder_step(v, syms[s], lst.tick_size)
    feed = []
    for ts, v, s, bids, asks in synthetic_series(syms, venues, ticks, start_ms=start_ms, duration_ms=duration_ms,
                                                 seed=seed, level_usd=level_usd):
        lot = registry.listing(v, s).lot_size
        q = lambda x: (x / lot).to_integral_value(rounding="ROUND_DOWN") * lot or lot  # noqa: E731
        feed.append((ts, v, {"type": "replay_book", "symbol": registry.listing(v, s).native_symbol,
                             "bids": [[str(p), str(q(z))] for p, z in bids], "asks": [[str(p), str(q(z))] for p, z in asks]}))
    return feed


def run(args: argparse.Namespace) -> dict:
    preset = PRESETS[args.preset](args.lighter_tier) if args.preset != "none" else None
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    registry = registry_from_config(load_config(args.config), lighter_tier=args.lighter_tier, symbols=symbols)
    ev_cfg = preset.evaluator if preset is not None else EvaluatorConfig()
    modes = tuple(ExecutionMode) if args.modes == "all" else (ExecutionMode.DUAL_TAKER,)
    ev_cfg = replace(ev_cfg, execution_modes=modes)
    limits = preset.risk if preset is not None else RiskLimits()
    runtime = preset.venue_runtime if preset is not None else MappingProxyType({v: VenueRuntimeConfig() for v in VenueId})

    if args.sqlite:
        feed = load_sqlite_feed(Path(args.sqlite), registry, Decimal(args.depth_haircut))
        source = f"sqlite:{args.sqlite}"
    else:
        feed = synthetic_feed(registry, 1_800_000_000_000, args.duration_s * 1000, args.seed,
                              Decimal(args.synthetic_level_usd))
        source = f"synthetic(seed={args.seed}, {args.duration_s}s, 1s L2 snapshots, {args.synthetic_level_usd} USD/level)"
    if not feed:
        raise SystemExit("no replayable rows")
    feed.sort(key=lambda e: e[0])
    start, last = feed[0][0], feed[-1][0]

    clock = FakeClock(start)
    natives = {v: [registry.listing(v, s).native_symbol for s in registry.symbols() if registry.listing(v, s)]
               for v in VenueId}
    adapters = {v: ReplayAdapter(v, natives[v]) for v in VenueId}
    agg = MultiVenueAggregator(clock, registry, adapters, runtime)
    for v in VenueId:
        agg.on_connected(v)
    lat = dict(ev_cfg.network_latency_ms) if preset is not None else None
    ex = PaperExchange(clock, registry, lambda v, s: agg.state().book(v, s), default_rules(registry, lat))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    db = out_dir / "paper_oms.sqlite"
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    store = SqliteOmsStore(db, created_ms=start).open()
    risk = RiskEngine(limits, registry)
    oms = OrderManager(store, clock, ex, OmsConfig())
    coins = sorted(set(VENUE_COLLATERAL.values()))
    peg_fn = (lambda: StablecoinPegState({c: Decimal(1) for c in coins}, clock.now_ms(),
                                         "REPLAY ASSUMPTION: 1.0 USD (no peg data recorded)"))
    co = PairCoordinator(oms, risk, registry, clock, agg.state, CoordinatorConfig(), peg_fn=peg_fn)
    basis = BasisTracker(window_ms=3_600_000, min_samples=args.basis_min_samples)

    q = Decimal(args.q_usd)
    m = ReplayMetrics(source=source, mode=args.modes, policy=args.policy)
    m.notes += [f"preset={args.preset} lighter_tier={args.lighter_tier} q_usd={q} hold_s={args.hold_s}",
                "peg = 1.0 USD assumed for USDC/USDG (replay has no peg feed)",
                "paper engine: no queue model, no book depletion by own fills, deterministic latency"]
    if args.sqlite:
        m.notes.append(f"L1-anchored synthetic ladder from 4A summaries (depth haircut {args.depth_haircut}); "
                       "sample-and-hold between ~5 s samples")
    opened_at: dict[str, int] = {}
    fi = 0
    next_hb = start
    next_dec = start + args.warmup_s * 1000
    last_open = -10**18
    end = last + 1
    drain_end = None
    while True:
        now = clock.now_ms()
        while fi < len(feed) and feed[fi][0] <= now:
            _, v, msg = feed[fi]
            agg.on_message(v, msg)
            fi += 1
        if now >= next_hb:
            for v in VenueId:
                agg.on_message(v, {"type": "replay_heartbeat"})
            next_hb = now + 500
        co.step()
        st = agg.state()
        marks = co.marks(st)
        expo = ZERO
        for s in oms.positions.symbols():
            ms = [marks[(v, s)] for v in VenueId if (v, s) in marks]
            if ms:
                expo += abs(oms.positions.net_base(s) * (sum(ms) / len(ms)))
        m.peak_net_exposure_usd = max(m.peak_net_exposure_usd, expo)
        if drain_end is None and now >= next_dec and now < end:
            next_dec = now + args.decide_ms
            res = evaluate_all(st, registry, [q], basis.snapshot(now), ev_cfg)
            basis.observe(st, registry, q)
            m.decisions += 1
            for gid, t0 in list(opened_at.items()):
                if now - t0 >= args.hold_s * 1000 and co.groups[gid].status is GroupStatus.OPEN:
                    co.close(gid)
                    opened_at.pop(gid)
            busy = {g.symbol for g in co.groups.values() if g.status in ACTIVE or g.status is GroupStatus.OPEN}
            cand = None
            if args.policy == "arbitrage":
                for o in res.arbitrage:
                    if o.status is OpportunityStatus.OK and (o.risk_adjusted_net_bps or ZERO) > Decimal(args.min_net_bps) \
                            and o.canonical_symbol not in busy:
                        cand = o
                        break
            elif now - last_open >= args.every_s * 1000:
                for o in res.low_wear_hedge:
                    if o.status in (OpportunityStatus.OK, OpportunityStatus.BASIS_WARMUP) and o.net_bps is not None \
                            and o.canonical_symbol not in busy:
                        cand = o
                        break
            if cand is not None:
                r = co.open(cand)
                last_open = now
                if r.approved:
                    m.intents_approved += 1
                    m.theoretical_open_spread_bps_sum += cand.open_spread_bps or ZERO
                    m.theoretical_net_bps_sum += cand.net_bps or ZERO
                    m.theoretical_wear_bps_sum += cand.round_trip_wear_bps or ZERO
                    opened_at[r.group_id] = now
                else:
                    m.intents_rejected += 1
                    for c in r.decision.reject_reasons:
                        m.reject_codes[c] = m.reject_codes.get(c, 0) + 1
        if drain_end is None and now >= end:
            for gid in list(opened_at):
                if co.groups[gid].status is GroupStatus.OPEN:
                    co.close(gid)
            drain_end = now + args.drain_s * 1000
        if drain_end is not None and (now >= drain_end or not any(g.status in ACTIVE for g in co.groups.values())
                                      and not oms.open_orders()):
            break
        nxt = [now + args.step_ms, next_hb]
        if fi < len(feed):
            nxt.append(feed[fi][0])
        e = ex.next_event_ms()
        if e is not None and e > now:
            nxt.append(e)
        clock.set(max(now + 1, min(nxt)))

    m.duration_ms = clock.now_ms() - start
    marks = co.marks()
    stored = store.load()
    m.fills = len(stored.fills)
    for o in oms.orders():
        m.orders += 1
        if o.filled_qty > ZERO:
            m.filled_orders += 1
            if o.filled_qty < o.request.qty:
                m.partial_orders += 1
            m.traded_notional_usd += o.filled_notional
            m.total_explicit_fees_usd += o.fees_usd
            exp = co.expected_px.get(o.client_order_id)
            if exp is not None:
                m.simulated_slippage_usd += Decimal(o.request.side.sign) * (o.filled_notional - exp * o.filled_qty)
        if o.status is OrderStatus.REJECTED:
            m.rejected_orders += 1
    # net of explicit fees (PositionBook keeps price PnL and fees apart)
    m.simulated_realized_pnl_usd = oms.positions.realized_pnl_usd - oms.positions.fees_usd
    m.simulated_unrealized_pnl_usd = oms.positions.unrealized_pnl_usd(marks)
    for g in co.groups.values():
        m.groups += 1
        m.group_status[g.status.value] = m.group_status.get(g.status.value, 0) + 1
        if g.status is GroupStatus.CLOSED:
            legs = [o for o in oms.orders_for_group(g.group_id) if o.request.role is not LegRole.CLOSE]
            entry = sum((o.filled_notional for o in legs), ZERO) / 2
            m.round_trips += 1
            m.round_trip_entry_notional_usd += entry
            m.round_trip_net_pnl_usd += co.group_realized_pnl(g)
    m.hedge_failures = co.hedge_failures
    m.kill_switch = risk.kill_switch.reason if risk.kill_switch.engaged else ""
    if sum(m.reject_codes.values()) and not m.intents_approved:
        m.notes.append("no intent approved — see reject_codes")
    store.close()
    rep = m.as_dict()
    rep["paper_exchange"] = {"received": {v.value: n for v, n in ex.received.items()},
                             "accepted": {v.value: n for v, n in ex.accepted.items()},
                             "rejections": [f"{v.value}: {why}" for v, _, why in ex.rejections][:20],
                             "cancels_lost_race": ex.cancels_lost_race, "queries": ex.queries}
    rep["oms_db"] = str(db)
    with open(out_dir / "orders.jsonl", "w") as fh:
        for o in oms.orders():
            rq = o.request
            fh.write(json.dumps({"coid": o.client_order_id, "group": rq.group_id, "role": rq.role.value,
                                 "venue": rq.venue.value, "side": rq.side.value, "tif": rq.tif.value,
                                 "qty": str(rq.qty), "limit": str(rq.price), "filled": str(o.filled_qty),
                                 "avg_px": dstr(o.avg_fill_price) if o.avg_fill_price is not None else None,
                                 "expected_px": dstr(co.expected_px[o.client_order_id])
                                 if o.client_order_id in co.expected_px else None,
                                 "fees_usd": str(o.fees_usd), "status": o.status.value, "reason": o.reason,
                                 "t_created_ms": o.created_ms - start, "t_updated_ms": o.updated_ms - start}) + "\n")
    with open(out_dir / "coordinator_events.jsonl", "w") as fh:
        for ts, gid, kind, detail in co.events:
            fh.write(json.dumps({"t_ms": ts - start, "group": gid, "kind": kind, "detail": detail}) + "\n")
    return rep


def to_md(r: dict) -> str:
    L = ["# Paper replay report (SIMULATED)", "", f"> {DISCLAIMER}", "",
         f"- source: `{r['source']}`  policy: **{r['policy']}**  modes: {r['mode']}  duration: {r['duration_s']} s",
         f"- decisions {r['decisions']}, intents approved {r['intents']['approved']} / rejected "
         f"{r['intents']['rejected']} {r['intents']['reject_codes']}",
         f"- groups {r['groups']}", "", "| metric | value |", "|---|---|"]
    for k in ("orders", "fills", "filled_orders", "partial_fill_orders", "partial_fill_rate", "rejected_orders",
              "peak_dual_net_exposure_usd", "total_explicit_fees_usd", "traded_notional_usd", "simulated_slippage_usd",
              "simulated_slippage_bps", "simulated_round_trips", "simulated_net_wear_bps",
              "simulated_fill_net_pnl_usd", "simulated_realized_pnl_usd", "simulated_unrealized_pnl_usd",
              "theoretical_open_spread_bps_avg", "theoretical_net_bps_avg", "theoretical_round_trip_wear_bps_avg",
              "hedge_failures", "kill_switch"):
        L.append(f"| {k} | {r[k]} |")
    L += ["", "Theoretical = evaluator numbers at decision time (visible-depth VWAP, model costs). Simulated = paper fills "
          "(latency, speed bumps, partials). Neither is live PnL.", "", "Notes:"] + [f"- {n}" for n in r["notes"]]
    return "\n".join(L) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--sqlite", help="Sprint 4A smoke.sqlite (book_snapshot_long)")
    src.add_argument("--synthetic", action="store_true", help="deterministic synthetic L2 feed")
    ap.add_argument("--duration-s", type=int, default=300, help="synthetic only")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--synthetic-level-usd", default="20000", help="synthetic only: visible USD per level")
    ap.add_argument("--symbols", default="NVDA,BTC,SNDK")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--preset", default="none", choices=("none", *sorted(PRESETS)))
    ap.add_argument("--lighter-tier", default="standard", choices=("standard", "premium", "plus"))
    ap.add_argument("--modes", default="dual", choices=("dual", "all"))
    ap.add_argument("--policy", default="low-wear", choices=("arbitrage", "low-wear"))
    ap.add_argument("--q-usd", default="500")
    ap.add_argument("--min-net-bps", default="0", help="arbitrage policy: minimum risk-adjusted net bps")
    ap.add_argument("--hold-s", type=int, default=20)
    ap.add_argument("--every-s", type=int, default=30, help="low-wear policy: open cadence")
    ap.add_argument("--warmup-s", type=int, default=5)
    ap.add_argument("--decide-ms", type=int, default=1_000)
    ap.add_argument("--step-ms", type=int, default=10)
    ap.add_argument("--drain-s", type=int, default=30)
    ap.add_argument("--depth-haircut", default="0.1", help="share of recorded visible depth used for the ladder")
    ap.add_argument("--basis-min-samples", type=int, default=10)
    ap.add_argument("--out-dir", default=None, help="default reports/paper_replay_<wall ms>")
    args = ap.parse_args()
    args.out_dir = args.out_dir or str(ROOT / "reports" / f"paper_replay_{time.time_ns() // 1_000_000}")
    rep = run(args)
    out = Path(args.out_dir)
    (out / "paper_report.json").write_text(json.dumps(rep, indent=2, default=dstr))
    (out / "paper_report.md").write_text(to_md(rep))
    print(to_md(rep))
    print(f"wrote {out / 'paper_report.json'} and {out / 'paper_report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
