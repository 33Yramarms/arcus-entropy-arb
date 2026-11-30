"""Sprint 4A live READ-ONLY smoke test of the trader_core adapters (no keys, no transactions, public channels only).

Verifies the four mechanisms Sprint 3B left unverified and prints a summary:
  1. Hyperliquid: several ``l2`` (+ ``activeAssetCtx``) subscriptions multiplexed on ONE socket — stability,
     per-coin routing, and whether EMPTY diffs (no level change) are pushed on quiet books.
  2. Hyperliquid ``activeAssetCtx.ctx.oraclePx`` and Arcus ``oraclePrices`` — real frame structure + parse rate.
  3. Live ``BookView`` readiness per venue / symbol (MultiVenueAggregator health sampled every --sample-ms).
  4. MultiVenueAggregator + pairwise evaluator output (ARBITRAGE and LOW_WEAR_HEDGE views).
Startup first runs the REST spec check (registry_sync) and REFUSES to start on a CRITICAL mismatch.

  uv run python scripts/smoke_live_adapters.py                       # 180 s, NVDA,BTC,SNDK
  uv run python scripts/smoke_live_adapters.py --duration-s 600 --preset green-poke-1 --lighter-tier premium

Connections: Arcus 1, Hyperliquid 1 (HL limit 10 per IP), Lighter 1 (?readonly=true URL).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import signal
import statistics
import sys
import zlib
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.adapters import ArcusAdapter, HyperliquidAdapter, LighterAdapter  # noqa: E402
from trader_core.aggregator import MultiVenueAggregator  # noqa: E402
from trader_core.clock import SystemClock  # noqa: E402
from trader_core.dec import dstr  # noqa: E402
from trader_core.evaluator import BasisTracker, EvaluatorConfig, View, evaluate_all  # noqa: E402
from trader_core.live_transport import LiveTransport, fetch_spec_bodies  # noqa: E402
from trader_core.models import VenueHealth, VenueId  # noqa: E402
from trader_core.presets import PRESETS  # noqa: E402
from trader_core.registry_sync import (RegistrySyncError, compare, ensure_consistent, load_config, parse_all,  # noqa: E402
                                       registry_from_config)
from trader_core.storage import AsyncStore  # noqa: E402

A, H, L = VenueId.ARCUS, VenueId.HYPERLIQUID, VenueId.LIGHTER
DEFAULT_CONFIG = ROOT / "config" / "instruments.json"
RAW_PER_KIND = 25


def pct(n: int, d: int) -> str:
    return "n/a" if d == 0 else f"{100 * n / d:.1f}%"


@dataclass
class HlCoinStats:
    snapshots: int = 0
    diffs_plain: int = 0
    diffs_compressed: int = 0
    empty_diffs: int = 0
    diff_gaps_ms: list[int] = field(default_factory=list)
    last_diff_ms: int | None = None
    ctx_frames: int = 0
    ctx_oracle_ok: int = 0
    ctx_funding_ok: int = 0
    ctx_keys: Counter = field(default_factory=Counter)


class Tap:
    """Frame tap: per-channel counters, raw samples and the protocol facts this smoke must establish."""

    def __init__(self, out_dir: Path, arcus_markets: set[str], hl_coins: set[str]) -> None:
        self.raw_dir = out_dir / "raw"
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.files = {v: (self.raw_dir / f"{v.value}_samples.jsonl").open("w") for v in VenueId}
        self.kind_counts: dict[VenueId, Counter] = {v: Counter() for v in VenueId}
        self.samples_written: Counter = Counter()
        self.arcus_markets, self.hl_coins = arcus_markets, hl_coins
        self.hl = {c: HlCoinStats() for c in hl_coins}
        self.hl_unrouted = 0
        self.hl_sub_responses: list[str] = []
        self.hl_errors: list[str] = []
        self.arcus_oracle = {"frames": 0, "rows": 0, "rows_subscribed": 0, "parsed_ok": 0, "with_oracleEpoch": 0,
                             "without_oracleEpoch": 0}
        self.arcus_oracle_keys: Counter = Counter()
        self.arcus_oracle_contents_keys: Counter = Counter()
        self.lighter_stats = {"frames": 0, "index_ok": 0, "funding_ok": 0}
        self.events: Counter = Counter()
        self.event_log: list[str] = []

    def kind(self, venue: VenueId, msg: Any) -> str:
        if not isinstance(msg, dict):
            return "non_dict"
        if venue is A:
            return f"{msg.get('type')}:{msg.get('channel')}"
        if venue is H:
            d = msg.get("data")
            sub = ",".join(sorted(d)) if isinstance(d, dict) else type(d).__name__
            return f"{msg.get('channel')}:{sub}"
        ch = str(msg.get("channel") or "").split(":")[0]
        return f"{msg.get('type')}:{ch}" if "error" not in msg else "error"

    def __call__(self, venue: VenueId, recv_ms: int, raw: str, msg: Any) -> None:
        k = self.kind(venue, msg)
        self.kind_counts[venue][k] += 1
        if self.samples_written[(venue, k)] < RAW_PER_KIND:
            self.samples_written[(venue, k)] += 1
            self.files[venue].write(json.dumps({"recv_ms": recv_ms, "kind": k, "raw": raw}) + "\n")
        if not isinstance(msg, dict):
            return
        if venue is H:
            self._hl(msg, recv_ms, raw)
        elif venue is A and msg.get("channel") == "oraclePrices":
            self._arcus_oracle(msg)
        elif venue is L and str(msg.get("channel") or "").startswith("market_stats:"):
            ms = msg.get("market_stats") or {}
            self.lighter_stats["frames"] += 1
            self.lighter_stats["index_ok"] += isinstance(ms.get("index_price"), str) and _pos(ms["index_price"])
            self.lighter_stats["funding_ok"] += isinstance(ms.get("current_funding_rate"), str)

    def _hl(self, msg: dict[str, Any], recv_ms: int, raw: str) -> None:
        ch, data = msg.get("channel"), msg.get("data")
        if ch == "subscriptionResponse":
            self.hl_sub_responses.append(raw[:200])
        elif ch == "error":
            self.hl_errors.append(raw[:300])
        elif ch == "activeAssetCtx" and isinstance(data, dict):
            st = self.hl.get(data.get("coin"))
            if st is None:
                return
            ctx = data.get("ctx") or {}
            st.ctx_frames += 1
            st.ctx_keys[",".join(sorted(ctx))] += 1
            st.ctx_oracle_ok += isinstance(ctx.get("oraclePx"), str) and _pos(ctx["oraclePx"])
            st.ctx_funding_ok += isinstance(ctx.get("funding"), str)
        elif ch == "l2" and isinstance(data, dict):
            if "s" in data:
                st = self.hl.get((data["s"] or {}).get("coin"))
                if st is None:
                    self.hl_unrouted += 1
                else:
                    st.snapshots += 1
                return
            compressed = isinstance(data.get("c"), str)
            try:
                u = json.loads(zlib.decompress(base64.b64decode(data["c"]), wbits=-15)) if compressed else data.get("u")
            except (ValueError, zlib.error):
                return
            st = self.hl.get((u or {}).get("c"))
            if st is None:
                self.hl_unrouted += 1
                return
            if compressed:
                st.diffs_compressed += 1
            else:
                st.diffs_plain += 1
            if not any(u.get("l") or [[], []]) and not any(u.get("r") or [[], []]):
                st.empty_diffs += 1
            if st.last_diff_ms is not None:
                st.diff_gaps_ms.append(recv_ms - st.last_diff_ms)
            st.last_diff_ms = recv_ms

    def _arcus_oracle(self, msg: dict[str, Any]) -> None:
        c = msg.get("contents")
        self.arcus_oracle["frames"] += 1
        if not isinstance(c, dict):
            return
        self.arcus_oracle_contents_keys[",".join(sorted(c))] += 1
        for row in c.get("prices") or []:
            self.arcus_oracle["rows"] += 1
            if not isinstance(row, dict):
                continue
            self.arcus_oracle_keys[",".join(sorted(row))] += 1
            if row.get("marketDisplayName") in self.arcus_markets:
                self.arcus_oracle["rows_subscribed"] += 1
                self.arcus_oracle["parsed_ok"] += isinstance(row.get("price"), str) and _pos(row["price"])
                if "oracleEpoch" in row:
                    self.arcus_oracle["with_oracleEpoch"] += 1
                else:
                    self.arcus_oracle["without_oracleEpoch"] += 1

    def on_event(self, venue: VenueId, kind: str, detail: str) -> None:
        self.events[(venue.value, kind)] += 1
        if len(self.event_log) < 400:
            self.event_log.append(f"{venue.value} {kind} {detail[:200]}")

    def close(self) -> None:
        for f in self.files.values():
            f.close()


def _pos(s: str) -> bool:
    try:
        return Decimal(s) > 0
    except ArithmeticError:
        return False


async def run(args: argparse.Namespace) -> dict[str, Any]:
    clock = SystemClock()
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]

    # ---- 0. startup spec check (fail fast)
    bodies = await fetch_spec_bodies(clock)
    live = parse_all(bodies.arcus_markets, bodies.hl_meta, bodies.hl_spot_meta, bodies.lighter_order_book_details)
    registry = registry_from_config(load_config(args.config), lighter_tier=args.lighter_tier, symbols=symbols)
    report = ensure_consistent(compare(registry, live, bodies.fetched_ms))
    print(f"[registry_sync] {len(report.checked)} listings checked: 0 CRITICAL, {len(report.findings)} WARN")

    preset = PRESETS[args.preset](args.lighter_tier) if args.preset != "none" else None
    ev_cfg = preset.evaluator if preset is not None else EvaluatorConfig()
    natives = {v: {registry.listing(v, s).native_symbol: s for s in symbols} for v in VenueId}   # type: ignore[union-attr]
    lighter_ids = {registry.listing(L, s).market_id: registry.listing(L, s).native_symbol for s in symbols}  # type: ignore[union-attr]
    probe_coins = [c.strip() for c in args.hl_probe_coins.split(",") if c.strip() and c.strip() not in natives[H]]
    adapters = {A: ArcusAdapter(list(natives[A])), H: HyperliquidAdapter(list(natives[H]) + probe_coins),
                L: LighterAdapter(lighter_ids)}                                   # type: ignore[arg-type]
    agg = MultiVenueAggregator(clock, registry, adapters)
    store = await AsyncStore(args.db, clock).open()
    tap = Tap(out, set(natives[A]), set(natives[H]) | set(probe_coins))
    transport = LiveTransport(agg, clock, store=store, frame_tap=tap, event_tap=tap.on_event)
    basis = BasisTracker(window_ms=3_600_000, min_samples=args.basis_min_samples)
    qs = [Decimal(q) for q in args.q_usd.split(",")]

    health_counts: dict[tuple[str, str], Counter] = defaultdict(Counter)
    first_ready: dict[tuple[str, str], int] = {}
    pair_active: Counter = Counter()
    view_rows: Counter = Counter()
    masked_reasons: Counter = Counter()
    oracle_dev: dict[str, list[Decimal]] = defaultdict(list)
    last_result = None
    samples = 0
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    t_start = clock.now_ms()
    t_end = t_start + args.duration_s * 1000

    async def sampler() -> None:
        nonlocal samples, last_result
        next_db = t_start
        while not stop.is_set() and clock.now_ms() < t_end:
            await asyncio.sleep(args.sample_ms / 1000)
            st = agg.state()
            samples += 1
            for (v, s), h in st.health.items():
                health_counts[(v.value, s)][h.value] += 1
                if h is VenueHealth.HEALTHY and (v.value, s) not in first_ready:
                    first_ready[(v.value, s)] = st.now_ms - t_start
            for s in symbols:
                prices = {v: st.oracle[(v, s)] for v in VenueId if (v, s) in st.oracle}
                if len(prices) >= 2:
                    chk = registry.update_oracle_prices(s, prices, st.now_ms)
                    for p, d in chk.pair_deviation_bps.items():
                        oracle_dev[f"{s} {p.label}"].append(d)
                for p in registry.pairs_for(s):
                    pair_active[(s, p.label)] += st.pair_active(s, p)
            res = evaluate_all(st, registry, qs, basis.snapshot(st.now_ms), ev_cfg)
            basis.observe(st, registry, qs[0])
            last_result = res
            view_rows["ARBITRAGE"] += len(res.arbitrage)
            view_rows["LOW_WEAR_HEDGE"] += len(res.low_wear_hedge)
            for s, p, why in res.masked:
                masked_reasons[f"{s} {p.label}: {why.split(':')[0] if why.startswith('SPEC') else why}"] += 1
            if st.now_ms >= next_db:
                store.record_books(st)
                store.record_rankings(res, top_n=args.top_n)
                next_db = st.now_ms + args.db_every_ms
        stop.set()

    tt = asyncio.create_task(transport.run(stop))
    await sampler()
    t_stop = clock.now_ms()
    await tt
    await store.close()
    tap.close()

    # ---- summary
    dur_s = (t_stop - t_start) / 1000
    sess = {v.value: asdict(s.stats) | {"sent_log": s.stats.sent_log[:40]} for v, s in transport.sessions.items()}
    hl_rows = {}
    for c, st in tap.hl.items():
        g = sorted(st.diff_gaps_ms)
        hl_rows[c] = {"snapshots": st.snapshots, "diffs_plain_u": st.diffs_plain, "diffs_compressed_c": st.diffs_compressed,
                      "empty_diffs": st.empty_diffs, "diff_gap_p50_ms": g[len(g) // 2] if g else None,
                      "diff_gap_p99_ms": g[min(len(g) - 1, (len(g) * 99) // 100)] if g else None,
                      "diff_gap_max_ms": g[-1] if g else None,
                      "gaps_over_5s": sum(1 for x in g if x > 5_000),
                      "resyncs": adapters[H].coins[c].resyncs,
                      "ctx_frames": st.ctx_frames, "ctx_oraclePx_ok": st.ctx_oracle_ok,
                      "ctx_oraclePx_rate": pct(st.ctx_oracle_ok, st.ctx_frames),
                      "ctx_funding_ok": st.ctx_funding_ok, "ctx_key_sets": dict(st.ctx_keys)}
    readiness = {f"{v}/{s}": {"healthy_rate": pct(c["HEALTHY"], sum(c.values())), **dict(c),
                              "first_healthy_after_ms": first_ready.get((v, s))}
                 for (v, s), c in sorted(health_counts.items())}

    def opp_row(o: Any) -> dict[str, Any]:
        return {"symbol": o.canonical_symbol, "pair": o.pair.label, "buy": o.buy_venue.name, "sell": o.sell_venue.name,
                "q_usd": dstr(o.q_usd), "status": o.status.value,
                **{k: (None if getattr(o, k) is None else f"{getattr(o, k):.2f}") for k in (
                    "open_spread_bps", "basis_now_bps", "basis_center_bps", "open_cross_bps", "close_cross_bps",
                    "fees_bps", "slippage_bps", "latency_penalty_bps", "round_trip_wear_bps", "net_bps",
                    "risk_adjusted_net_bps")}}

    final_views = {v.value: [opp_row(o) for o in (last_result.view(v) if last_result else ())[:args.top_n]]
                   for v in View}
    summary = {
        "started_ms": t_start, "duration_s": dur_s, "symbols": symbols, "lighter_tier": args.lighter_tier,
        "preset": args.preset, "q_usd": [dstr(q) for q in qs], "samples": samples,
        "evaluator_network_latency_ms": {v.value: ev_cfg.network_latency_ms.get(v, 0) for v in VenueId},
        "registry_sync": {"checked": len(report.checked), "critical": 0,
                          "warn": [f"{f.canonical_symbol}/{f.venue.name}.{f.field}: {f.note}" for f in report.findings]},
        "sessions": sess,
        "frame_kinds": {v.value: dict(c.most_common()) for v, c in tap.kind_counts.items()},
        "hl_multiplex": {"coins_on_one_socket": sorted(tap.hl_coins), "quiet_probe_coins": probe_coins, "subscription_responses": len(tap.hl_sub_responses),
                         "errors": tap.hl_errors[:10], "unrouted": tap.hl_unrouted, "per_coin": hl_rows},
        "arcus_oraclePrices": {**tap.arcus_oracle, "parse_rate": pct(tap.arcus_oracle["parsed_ok"],
                                                                     tap.arcus_oracle["rows_subscribed"]),
                               "contents_key_sets": dict(tap.arcus_oracle_contents_keys),
                               "row_key_sets": dict(tap.arcus_oracle_keys)},
        "lighter_market_stats": tap.lighter_stats,
        "lighter_markets": {st.symbol: {"gaps": st.gaps, "resubscribes": st.resubscribes, "updates": st.updates,
                                        "dropped_while_resyncing": st.dropped_while_resyncing}
                            for st in adapters[L].markets.values()},
        "arcus_markets": {m: {"gaps": st.gaps, "baseline_gaps": st.baseline_gaps, "hb_confirmed": st.hb_confirmed,
                              "hb_mismatch": st.hb_mismatch, "stall_rebuilds": st.stall_rebuilds}
                          for m, st in adapters[A].markets.items()},
        "readiness": readiness,
        "pair_active_rate": {f"{s} {p}": pct(n, samples) for (s, p), n in sorted(pair_active.items())},
        "oracle_deviation_bps": {k: {"median": f"{statistics.median(v):.2f}", "max": f"{max(v):.2f}", "n": len(v)}
                                 for k, v in sorted(oracle_dev.items())},
        "evaluator": {"rows_total": dict(view_rows), "masked_reasons_top": dict(masked_reasons.most_common(12)),
                      "final_views_top": final_views},
        "events": {f"{v}:{k}": n for (v, k), n in sorted(tap.events.items())},
        "event_log_head": tap.event_log[:60],
        "store": asdict(store.stats), "db": str(args.db),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=1, default=str) + "\n")
    return summary


def render(s: dict[str, Any]) -> str:
    lines = [f"# smoke_live_adapters — {s['duration_s']:.0f} s, symbols {','.join(s['symbols'])}, "
             f"lighter tier {s['lighter_tier']}, preset {s['preset']}, Q {s['q_usd']}", ""]
    lines.append(f"registry_sync: {s['registry_sync']['checked']} listings, 0 CRITICAL, "
                 f"{len(s['registry_sync']['warn'])} WARN")
    lines.append("\n## sessions")
    for v, st in s["sessions"].items():
        lines.append(f"- {v}: connects={st['connects']} disconnects={st['disconnects']} frames={st['frames']} "
                     f"decode_errors={st['decode_errors']} json_pings={st['json_pings']} "
                     f"watchdog={st['watchdog_reconnects']} adapter_reconnects={st['adapter_reconnects']} "
                     f"conn_errors={st['conn_errors']} unexpected={st['unexpected_errors']} last_error={st['last_error']!r}")
    hm = s["hl_multiplex"]
    lines.append(f"\n## 1. HL single-socket multiplex ({', '.join(hm['coins_on_one_socket'])}; quiet probes "
                 f"{hm['quiet_probe_coins']}): "
                 f"subscriptionResponse={hm['subscription_responses']} errors={len(hm['errors'])} "
                 f"unrouted={hm['unrouted']}")
    lines.append("| coin | snapshots | diffs u / c | EMPTY diffs | gap p50 / p99 / max ms | gaps>5s | resyncs |")
    lines.append("|---|---|---|---|---|---|---|")
    for c, r in hm["per_coin"].items():
        lines.append(f"| {c} | {r['snapshots']} | {r['diffs_plain_u']} / {r['diffs_compressed_c']} | {r['empty_diffs']} | "
                     f"{r['diff_gap_p50_ms']} / {r['diff_gap_p99_ms']} / {r['diff_gap_max_ms']} | {r['gaps_over_5s']} | "
                     f"{r['resyncs']} |")
    lines.append("\n## 2. Oracle frames")
    for c, r in hm["per_coin"].items():
        lines.append(f"- HL activeAssetCtx {c}: frames={r['ctx_frames']} oraclePx ok={r['ctx_oraclePx_ok']} "
                     f"({r['ctx_oraclePx_rate']}) funding ok={r['ctx_funding_ok']} keys={list(r['ctx_key_sets'])}")
    ao = s["arcus_oraclePrices"]
    lines.append(f"- Arcus oraclePrices: frames={ao['frames']} rows={ao['rows']} rows(subscribed)={ao['rows_subscribed']} "
                 f"price ok={ao['parsed_ok']} ({ao['parse_rate']}) with oracleEpoch={ao['with_oracleEpoch']} "
                 f"without={ao['without_oracleEpoch']}")
    lines.append(f"  contents keys={list(ao['contents_key_sets'])} row keys={list(ao['row_key_sets'])}")
    lines.append(f"- Lighter market_stats: {s['lighter_market_stats']}")
    lines.append("- oracle deviation (bps): " + "; ".join(f"{k} med {v['median']} max {v['max']}"
                                                         for k, v in s["oracle_deviation_bps"].items()))
    lines.append("\n## 3. BookView readiness (sampled)")
    lines.append("| venue/symbol | HEALTHY | STALE | NOT_READY | UNHEALTHY | first HEALTHY after ms |")
    lines.append("|---|---|---|---|---|---|")
    for k, r in s["readiness"].items():
        lines.append(f"| {k} | {r['healthy_rate']} | {r.get('STALE', 0)} | {r.get('NOT_READY', 0)} | "
                     f"{r.get('UNHEALTHY', 0)} | {r['first_healthy_after_ms']} |")
    lines.append(f"- Arcus markets: {s['arcus_markets']}")
    lines.append(f"- Lighter markets: {s['lighter_markets']}")
    lines.append("- pair active rate: " + "; ".join(f"{k} {v}" for k, v in s["pair_active_rate"].items()))
    ev = s["evaluator"]
    lines.append(f"\n## 4. Evaluator: rows over run {ev['rows_total']}; masked top {ev['masked_reasons_top']}")
    for view, rows in ev["final_views_top"].items():
        lines.append(f"\n### {view} (final sample, top {len(rows)})")
        lines.append("| # | symbol | pair | buy→sell | Q | status | open spread | basis now/centre | wear | fees | "
                     "latency | net | risk-adj |")
        lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
        for i, r in enumerate(rows, 1):
            lines.append(f"| {i} | {r['symbol']} | {r['pair']} | {r['buy']}→{r['sell']} | {r['q_usd']} | {r['status']} | "
                         f"{r['open_spread_bps']} | {r['basis_now_bps']}/{r['basis_center_bps']} | "
                         f"{r['round_trip_wear_bps']} | {r['fees_bps']} | {r['latency_penalty_bps']} | {r['net_bps']} | "
                         f"{r['risk_adjusted_net_bps']} |")
    lines.append(f"\n## events\n{s['events']}")
    lines.append(f"\nstore: {s['store']} db={s['db']}")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--duration-s", type=int, default=180)
    ap.add_argument("--symbols", default="NVDA,BTC,SNDK")
    ap.add_argument("--out-dir", default=None, help="default reports/smoke_live_<UTC ms>")
    ap.add_argument("--db", default=None, help="SQLite (WAL) path, default <out-dir>/smoke.sqlite")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--lighter-tier", default="standard", choices=("standard", "premium", "plus"))
    ap.add_argument("--preset", default="none", choices=("none", *sorted(PRESETS)))
    ap.add_argument("--hl-probe-coins", default="io:TCNT,io:GPRO",
                    help="extra thin HL coins subscribed on the SAME socket only to observe quiet-book diff behaviour "
                         "(not evaluated; '' to disable)")
    ap.add_argument("--q-usd", default="1000", help="comma list of notionals (USD) for the evaluator")
    ap.add_argument("--sample-ms", type=int, default=1_000)
    ap.add_argument("--db-every-ms", type=int, default=5_000)
    ap.add_argument("--basis-min-samples", type=int, default=30)
    ap.add_argument("--top-n", type=int, default=10)
    args = ap.parse_args()
    if args.out_dir is None:
        args.out_dir = str(ROOT / "reports" / f"smoke_live_{SystemClock().now_ms()}")
    if args.db is None:
        args.db = str(Path(args.out_dir) / "smoke.sqlite")
    try:
        summary = asyncio.run(run(args))
    except RegistrySyncError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    text = render(summary)
    (Path(args.out_dir) / "summary.md").write_text(text)
    print(text)
    print(f"written: {args.out_dir}/summary.md, summary.json, raw/*.jsonl, {args.db}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
