"""Sprint 3A deliverable 4 — 10-minute READ-ONLY three-venue connectivity / latency / order-book probe.

Arcus (``ArcusBookFeed``, one public WS per market) × Hyperliquid core / Entropy io (``HlBookFeed``, one WS per coin;
HL allows 10 WS per IP, keep ≤ 9 symbols) × Lighter mainnet (``LighterFeed``: ONE read-only WS for all markets,
``order_book`` + ``trade`` + ``market_stats``, begin_nonce continuity, native ping frames only). Each feed runs under
its own supervisor (``supervisor.supervise``), so a crash / outage of one venue never stops the others.

Writes into a NEW directory (no existing SQLite schema is touched): ``samples.jsonl`` (1 Hz per symbol),
``events.jsonl`` (connects, snapshots, gaps, resubscribes, crashes) and ``summary.{json,md}``.

Usage:
  uv run python scripts/probe_three_venues_latency.py --duration-s 600 \
      --symbols NVDA,SNDK,DRAM,MU,NBIS,CRCL,INTC,BTC --out-dir reports/latency_tokyo_$(date +%Y%m%d_%H%M)

Latency definitions (ms, integers): Arcus = recv + (GET /v1/time clock offset) − exchange timestamp (as PR #1.5);
HL = recv − ``time`` of the l2 frames (no documented server-time endpoint -> uncorrected, needs NTP);
Lighter = recv − envelope ``timestamp`` (API-server ms, uncorrected) and recv − ``order_book.last_updated_at``
(engine µs) — developers/reference/timestamps.md warns both include the client/server clock offset.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import logging
import pathlib
import signal
import sys
from decimal import Decimal
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import aiohttp  # noqa: E402

from phase0_probe.book import OrderBook  # noqa: E402
from phase0_probe.dec import BPS, dumps, fmt, now_ms  # noqa: E402
from phase0_probe.discovery import parse_arcus, parse_hl  # noqa: E402
from phase0_probe.feeds import ArcusBookFeed, HlBookFeed  # noqa: E402
from phase0_probe.lighter import LIGHTER_REST, order_book_details, parse_lighter, tradable  # noqa: E402
from phase0_probe.lighter_feed import LighterFeed  # noqa: E402
from phase0_probe.supervisor import TaskHealth, supervise  # noqa: E402
from phase0_probe.venues import ARCUS_REST, ENTROPY_DEX, get_json, hl_info  # noqa: E402

DEFAULT_SYMBOLS = "NVDA,SNDK,DRAM,MU,NBIS,CRCL,INTC,BTC"
CRYPTO = {"BTC", "ETH", "SOL"}
HL_MAX_WS = 9


def _arcus_clock() -> Any:
    spec = importlib.util.spec_from_file_location("record_spreads", ROOT / "scripts" / "record_spreads.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod.arcus_clock_offset_ms


def pct(xs: list[int], q: int) -> int | None:
    if not xs:
        return None
    ys = sorted(xs)
    return ys[min(len(ys) - 1, (len(ys) * q) // 100)]


def book_view(b: OrderBook, now: int) -> dict[str, Any]:
    bid, ask = b.best_bid(), b.best_ask()
    mid = b.mid()
    return {"ready": b.ready, "latency_ms": b.latency_ms, "silence_ms": b.silence_ms(now), "idle_ms": b.idle_ms(now),
            "bid": bid, "ask": ask, "mid": mid,
            "spread_bps": ((ask - bid) / mid * BPS) if mid is not None and bid is not None and ask is not None else None}


async def resolve(symbols: list[str]) -> dict[str, dict[str, Any]]:
    async with aiohttp.ClientSession() as s:
        markets = await get_json(s, f"{ARCUS_REST}/v1/markets")
        fees = await get_json(s, f"{ARCUS_REST}/v1/markets/feeSchedules")
        core = await hl_info(s, {"type": "metaAndAssetCtxs"})
        io = await hl_info(s, {"type": "metaAndAssetCtxs", "dex": ENTROPY_DEX})
        lt = await order_book_details(s, LIGHTER_REST)
    arcus = {a.base: a.market for a in parse_arcus(markets, fees) if a.status == "ONLINE"}
    hl_core = {h.base: h.coin for h in parse_hl(core, dex="") if not h.is_delisted}
    hl_io = {h.base: h.coin for h in parse_hl(io, dex=ENTROPY_DEX) if not h.is_delisted}
    ltm = {m.symbol: m.market_id for m in parse_lighter(lt) if tradable(m)}
    return {s: {"arcus": arcus.get(s), "hl": (hl_core if s in CRYPTO else hl_io).get(s), "lighter": ltm.get(s)}
            for s in symbols}


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--duration-s", type=int, default=600)
    ap.add_argument("--symbols", default=DEFAULT_SYMBOLS)
    ap.add_argument("--out-dir", default=str(ROOT / "reports" / f"latency_{now_ms()}"))
    ap.add_argument("--sample-ms", type=int, default=1000)
    ap.add_argument("--skip", default="", help="comma list of venues to skip: arcus,hl,lighter")
    args = ap.parse_args(argv)
    out = pathlib.Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        handlers=[logging.FileHandler(out / "probe.log"), logging.StreamHandler()])
    skip = {x for x in args.skip.split(",") if x}
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    ids = await resolve(symbols)
    if sum(1 for s in symbols if ids[s]["hl"]) > HL_MAX_WS and "hl" not in skip:
        raise SystemExit(f"more than {HL_MAX_WS} HL symbols (HL allows 10 WS per IP); pass fewer --symbols")
    offset, rtt = await _arcus_clock()()
    events = (out / "events.jsonl").open("a")

    def sink(venue: str, symbol: str | None, kind: str, detail: str) -> None:
        events.write(json.dumps({"ms": now_ms(), "venue": venue, "symbol": symbol, "kind": kind, "detail": detail}) + "\n")

    stop = asyncio.Event()
    health: dict[str, TaskHealth] = {}
    tasks: list[asyncio.Task[None]] = []
    arcus_f: dict[str, ArcusBookFeed] = {}
    hl_f: dict[str, HlBookFeed] = {}
    lt_ids = {ids[s]["lighter"]: s for s in symbols if ids[s]["lighter"] is not None}
    lighter = LighterFeed(lt_ids, sink) if lt_ids and "lighter" not in skip else None

    def spawn(name: str, factory: Any, venue: str, symbol: str | None, on_crash: Any) -> None:
        health[name] = TaskHealth()
        tasks.append(asyncio.create_task(supervise(name, factory, stop, sink, health=health[name], venue=venue,
                                                   symbol=symbol, on_crash=on_crash), name=name))

    for s in symbols:
        if ids[s]["arcus"] and "arcus" not in skip:
            f = ArcusBookFeed(ids[s]["arcus"], sink)
            f.book.clock_offset_ms = offset
            arcus_f[s] = f
            spawn(f"arcus:{s}", lambda f=f: f.run(stop), "arcus", s, f.invalidate)
        if ids[s]["hl"] and "hl" not in skip:
            h = HlBookFeed(s, ids[s]["hl"], sink)
            hl_f[s] = h
            spawn(f"hl:{s}", lambda h=h: h.run(stop), "hyperliquid", s, h.invalidate)
    if lighter is not None:
        spawn("lighter", lambda: lighter.run(stop), "lighter", None, lighter.invalidate_all)
    lt_by_sym = {st.symbol: st for st in lighter.markets.values()} if lighter else {}
    lat: dict[str, list[int]] = {}
    engine_lag: dict[str, list[int]] = {}
    ready: dict[str, list[int]] = {}
    mid_diff: dict[str, list[Decimal]] = {}
    n_samples = 0

    async def sampler() -> None:
        nonlocal n_samples
        with (out / "samples.jsonl").open("a") as fh:
            while not stop.is_set():
                await asyncio.sleep(args.sample_ms / 1000)
                now = now_ms()
                n_samples += 1
                for s in symbols:
                    views: dict[str, dict[str, Any]] = {}
                    if s in arcus_f:
                        views["arcus"] = book_view(arcus_f[s].book, now)
                    if s in hl_f:
                        views["hl"] = book_view(hl_f[s].book, now)
                    if s in lt_by_sym:
                        st = lt_by_sym[s]
                        views["lighter"] = book_view(st.book, now) | {
                            "engine_lag_ms": st.engine_lag_ms, "gaps": st.gaps, "resubscribes": st.resubscribes,
                            "index_price": st.index_price, "funding_current_hourly": st.funding_current_hourly}
                        if st.engine_lag_ms is not None and st.book.ready:
                            engine_lag.setdefault(s, []).append(st.engine_lag_ms)
                    for v, x in views.items():
                        key = f"{v}:{s}"
                        ready.setdefault(key, []).append(1 if x["ready"] else 0)
                        if x["ready"] and x["latency_ms"] is not None:
                            lat.setdefault(key, []).append(x["latency_ms"])
                    mids = {v: x["mid"] for v, x in views.items() if x["ready"] and x["mid"] is not None}
                    for a, b in (("arcus", "lighter"), ("hl", "lighter"), ("arcus", "hl")):
                        if a in mids and b in mids:
                            mid_diff.setdefault(f"{s}:{a}-{b}", []).append((mids[a] - mids[b]) / mids[b] * BPS)
                    fh.write(dumps({"ms": now, "symbol": s, "venues": views}).replace("\n", "") + "\n")
                fh.flush()
                events.flush()

    tasks.append(asyncio.create_task(sampler(), name="sampler"))
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    started = now_ms()
    try:
        await asyncio.wait_for(stop.wait(), timeout=args.duration_s)
    except asyncio.TimeoutError:
        pass
    stop.set()
    ended = now_ms()
    _done, pending = await asyncio.wait(tasks, timeout=10)
    for t in pending:
        t.cancel()
    summary: dict[str, Any] = {"started_ms": started, "ended_ms": ended, "duration_s": (ended - started) // 1000,
                               "symbols": ids, "arcus_clock_offset_ms": offset, "arcus_clock_rtt_ms": rtt,
                               "samples": n_samples, "books": {}, "mid_diff_bps": {}, "feeds": {},
                               "task_crashes": {k: h.crashes for k, h in health.items()}}
    for key, rs in sorted(ready.items()):
        ls = lat.get(key, [])
        summary["books"][key] = {"pct_ready": Decimal(sum(rs)) / Decimal(len(rs)) * 100 if rs else None,
                                 "latency_p50": pct(ls, 50), "latency_p95": pct(ls, 95), "latency_p99": pct(ls, 99),
                                 "latency_max": max(ls) if ls else None}
        if key.startswith("lighter:"):
            el = engine_lag.get(key.split(":", 1)[1], [])
            summary["books"][key] |= {"engine_lag_p50": pct(el, 50), "engine_lag_p95": pct(el, 95)}
    for key, ds in sorted(mid_diff.items()):
        ys = sorted(ds)
        summary["mid_diff_bps"][key] = {"n": len(ys), "p05": ys[len(ys) * 5 // 100], "p50": ys[len(ys) // 2],
                                        "p95": ys[min(len(ys) - 1, len(ys) * 95 // 100)]}
    for s, f in arcus_f.items():
        summary["feeds"][f"arcus:{s}"] = {"frames": f.stats.frames, "reconnects": f.stats.reconnects,
                                          "gaps": f.stats.gaps, "integrity_errors": f.stats.integrity_errors, **f.stats.extra}
    for s, h in hl_f.items():
        summary["feeds"][f"hl:{s}"] = {"frames": h.stats.frames, "reconnects": h.stats.reconnects,
                                       "checks_ok": h.stats.checks_ok, "checks_bad": h.stats.checks_bad, **h.stats.extra}
    if lighter:
        summary["feeds"]["lighter"] = {"frames": lighter.stats.frames, "reconnects": lighter.stats.reconnects,
                                       "gaps": lighter.stats.gaps, "integrity_errors": lighter.stats.integrity_errors,
                                       "client_messages_sent": len(lighter.stats.sent_messages),
                                       "json_ping_sent": sum(1 for m in lighter.stats.sent_messages if '"ping"' in m),
                                       **lighter.stats.extra,
                                       "per_market": {st.symbol: {"updates": st.updates, "gaps": st.gaps,
                                                                  "resubscribes": st.resubscribes,
                                                                  "dropped_while_resyncing": st.dropped_while_resyncing,
                                                                  "trade_frames": st.trade_frames,
                                                                  "stats_frames": st.stats_frames}
                                                      for st in lighter.markets.values()}}
    (out / "summary.json").write_text(dumps(summary))
    L = [f"# Three-venue latency probe — {summary['duration_s']} s, {n_samples} samples\n",
         f"Arcus clock offset {offset} ms (rtt {rtt} ms). HL / Lighter latencies are NOT clock-corrected (NTP!).\n",
         "| book | % ready | lat p50 | p95 | p99 | max | Lighter engine lag p50 / p95 |", "|---|---|---|---|---|---|---|"]
    for key, b in summary["books"].items():
        L.append(f"| {key} | {fmt(b['pct_ready'], 1) if b['pct_ready'] is not None else '–'} | {b['latency_p50']} | "
                 f"{b['latency_p95']} | {b['latency_p99']} | {b['latency_max']} | "
                 f"{b.get('engine_lag_p50', '')} / {b.get('engine_lag_p95', '')} |")
    L += ["", "| mid diff | n | p05 bps | p50 bps | p95 bps |", "|---|---|---|---|---|"]
    for key, d in summary["mid_diff_bps"].items():
        L.append(f"| {key} | {d['n']} | {fmt(d['p05'], 2)} | {fmt(d['p50'], 2)} | {fmt(d['p95'], 2)} |")
    L += ["", "Feeds: `" + json.dumps({k: {kk: vv for kk, vv in v.items() if kk != 'per_market'}
                                        for k, v in summary["feeds"].items()}, default=str) + "`",
          "", f"Task crashes: {sum(summary['task_crashes'].values())}"]
    (out / "summary.md").write_text("\n".join(L) + "\n")
    print("\n".join(L))
    events.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
