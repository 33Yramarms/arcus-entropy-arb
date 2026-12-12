"""Read-only multi-symbol spread scanner for Arcus (0-fee equity) <-> Lighter."""
from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from trader_core.adapters import ArcusAdapter, LighterAdapter  # noqa: E402
from trader_core.aggregator import MultiVenueAggregator, VenueRuntimeConfig  # noqa: E402
from trader_core.clock import SystemClock  # noqa: E402
from trader_core.live_transport import LiveTransport  # noqa: E402
from trader_core.mainnet_shadow import mainnet_guard, ws_urls  # noqa: E402
from trader_core.models import VenueId  # noqa: E402
from run_mainnet_shadow import DEFAULT_CONFIG, load_config, registry_from_config  # noqa: E402


def _load_equity_symbols(config_path: Path) -> list[str]:
    cfg = json.loads(config_path.read_text())
    syms: list[str] = []
    for item in cfg.get("instruments", []):
        by_v = {l["venue"]: l for l in item.get("listings", [])}
        if "arcus" in by_v and "lighter" in by_v and by_v["arcus"].get("fee_class") == "equity":
            syms.append(item["canonical_symbol"].upper())
    return syms


def _extract_bbo(book: Any) -> tuple[float, float] | None:
    if book is None:
        return None
    bid = getattr(book, "best_bid", None)
    ask = getattr(book, "best_ask", None)
    if callable(bid):
        bid = bid()
    if callable(ask):
        ask = ask()
    if bid is None and getattr(book, "bids", None):
        b0 = book.bids[0]
        bid = getattr(b0, "price", b0[0] if isinstance(b0, (tuple, list)) else None)
    if ask is None and getattr(book, "asks", None):
        a0 = book.asks[0]
        ask = getattr(a0, "price", a0[0] if isinstance(a0, (tuple, list)) else None)
    if bid is None or ask is None:
        return None
    bid_f = float(getattr(bid, "price", bid))
    ask_f = float(getattr(ask, "price", ask))
    if bid_f <= 0 or ask_f <= 0 or ask_f < bid_f:
        return None
    return bid_f, ask_f


def _get_book(agg: MultiVenueAggregator, venue: VenueId, sym: str) -> Any:
    for meth in ("book", "get_book", "order_book"):
        fn = getattr(agg, meth, None)
        if callable(fn):
            try:
                return fn(venue, sym)
            except TypeError:
                try:
                    return fn(sym, venue)
                except Exception:
                    pass
    books = getattr(agg, "books", None) or getattr(agg, "_books", None)
    if isinstance(books, dict):
        return books.get((venue, sym)) or books.get((sym, venue))
    return None


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return float("nan")
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return s[idx]


async def run_scan(args: argparse.Namespace) -> int:
    A, L = VenueId.ARCUS, VenueId.LIGHTER
    cfg_path = Path(args.config)
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()] if args.symbols else _load_equity_symbols(cfg_path)
    registry = registry_from_config(load_config(cfg_path), symbols=symbols)

    arcus_syms: list[str] = []
    lighter_map: dict[int, str] = {}
    for sym in symbols:
        aa = registry.listing(A, sym)
        la = registry.listing(L, sym)
        arcus_syms.append(aa.native_symbol)
        lighter_map[int(la.market_id)] = la.native_symbol

    guard = mainnet_guard()
    urls = ws_urls(guard)
    clock = SystemClock()
    feeds = {A: ArcusAdapter(arcus_syms), L: LighterAdapter(lighter_map)}
    agg = MultiVenueAggregator(
        clock,
        registry,
        feeds,
        {v: VenueRuntimeConfig(max_staleness_ms=args.max_staleness_ms) for v in (A, L)},
    )
    feed_events: Counter[str] = Counter()
    transport = LiveTransport(
        agg,
        clock,
        urls=urls,
        venues=(A, L),
        event_tap=lambda v, kind, _d: feed_events.update([f"{v.value}.{kind}"]),
    )

    stop = asyncio.Event()
    tstop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    ttask = asyncio.create_task(transport.run(tstop))

    stats: dict[str, dict[str, Any]] = {
        s: {"ticks": 0, "ready": 0, "mt_bps": [], "dt_bps": [], "a_spr": [], "l_spr": [], "gt_05": 0, "gt_20": 0}
        for s in symbols
    }

    print(f"[scan] symbols={','.join(symbols)} duration={args.duration_s}s sample={args.sample_ms}ms warmup={args.warmup_s}s")
    t0 = time.monotonic()
    try:
        while not stop.is_set():
            elapsed = time.monotonic() - t0
            if elapsed >= args.duration_s + args.warmup_s:
                break
            if elapsed >= args.warmup_s:
                for sym in symbols:
                    st = stats[sym]
                    st["ticks"] += 1
                    ab = _extract_bbo(_get_book(agg, A, sym))
                    lb = _extract_bbo(_get_book(agg, L, sym))
                    if ab is None or lb is None:
                        continue
                    a_bid, a_ask = ab
                    l_bid, l_ask = lb
                    mid = 0.25 * (a_bid + a_ask + l_bid + l_ask)
                    if mid <= 0:
                        continue
                    st["ready"] += 1
                    # Maker on Arcus (0 fee) + Taker on Lighter (0 fee)
                    mt = max((l_bid - a_bid) / mid * 1e4, (a_ask - l_ask) / mid * 1e4)
                    # Dual Taker gross
                    dt = max((l_bid - a_ask) / mid * 1e4, (a_bid - l_ask) / mid * 1e4)
                    st["mt_bps"].append(mt)
                    st["dt_bps"].append(dt)
                    st["a_spr"].append((a_ask - a_bid) / mid * 1e4)
                    st["l_spr"].append((l_ask - l_bid) / mid * 1e4)
                    if mt >= 0.5:
                        st["gt_05"] += 1
                    if mt >= 2.0:
                        st["gt_20"] += 1
            await asyncio.sleep(args.sample_ms / 1000.0)
    finally:
        tstop.set()
        await asyncio.gather(ttask, return_exceptions=True)

    rows = []
    for sym, st in stats.items():
        mt = st["mt_bps"]
        dt = st["dt_bps"]
        ready_pct = (100.0 * st["ready"] / st["ticks"]) if st["ticks"] else 0.0
        rows.append({
            "symbol": sym,
            "ready_pct": round(ready_pct, 1),
            "mt_p50": round(_pct(mt, 50), 2) if mt else None,
            "mt_p95": round(_pct(mt, 95), 2) if mt else None,
            "mt_max": round(max(mt), 2) if mt else None,
            "dt_max": round(max(dt), 2) if dt else None,
            "a_spr_p50": round(_pct(st["a_spr"], 50), 2) if st["a_spr"] else None,
            "l_spr_p50": round(_pct(st["l_spr"], 50), 2) if st["l_spr"] else None,
            "gt_05": st["gt_05"],
            "gt_20": st["gt_20"],
        })

    rows.sort(key=lambda r: (r["gt_05"], r["mt_p95"] if r["mt_p95"] is not None else -999), reverse=True)

    print("\n=== Equity Spread Ranking (Arcus Maker <-> Lighter Taker, bps) ===")
    hdr = f"{'SYM':6s} {'READY%':>6s} {'MT_P50':>7s} {'MT_P95':>7s} {'MT_MAX':>7s} {'DT_MAX':>7s} {'A_SPR':>6s} {'L_SPR':>6s} {'>0.5':>5s} {'>2.0':>5s}"
    print(hdr)
    print("-" * len(hdr))
    for r in rows:
        fmt = lambda v: f"{v:7.2f}" if isinstance(v, (int, float)) else "    n/a"
        fmt6 = lambda v: f"{v:6.2f}" if isinstance(v, (int, float)) else "   n/a"
        print(
            f"{r['symbol']:6s} {r['ready_pct']:6.1f} {fmt(r['mt_p50'])} {fmt(r['mt_p95'])} "
            f"{fmt(r['mt_max'])} {fmt(r['dt_max'])} {fmt6(r['a_spr_p50'])} {fmt6(r['l_spr_p50'])} "
            f"{r['gt_05']:5d} {r['gt_20']:5d}"
        )
    print(f"\n[scan] feed_events={dict(feed_events)}")

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps({"rows": rows, "feed_events": dict(feed_events)}, indent=2))
        print(f"[scan] saved -> {out_path}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Multi-symbol read-only spread scanner for 0-fee equity pairs")
    p.add_argument("--config", default=str(DEFAULT_CONFIG))
    p.add_argument("--symbols", default="", help="Comma-separated symbols (default: all equity pairs)")
    p.add_argument("--duration-s", type=int, default=120)
    p.add_argument("--warmup-s", type=int, default=5)
    p.add_argument("--sample-ms", type=int, default=200)
    p.add_argument("--max-staleness-ms", type=int, default=5000)
    p.add_argument("--out", default="", help="Optional JSON report path")
    return asyncio.run(run_scan(p.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
