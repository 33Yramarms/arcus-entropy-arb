"""Sprint 3A deliverable 3 — 30-day hourly funding walk-forward back-test of three venue PAIRS (READ-ONLY, zero keys,
Decimal only; no order or key-handling code). Engine: src/phase0_probe/backtest.py (PR #1.7, unchanged) via
src/phase0_probe/three_venue_backtest.py.

Pairs (leg A / leg B; direction +1 = LONG A / SHORT B):
* ``arcus_lighter``  Arcus ↔ Lighter
* ``hl_lighter``     Entropy/Hyperliquid ↔ Lighter (HL core for BTC/ETH/SOL, dex "io" for equities)
* ``arcus_hl``       Arcus ↔ Entropy/HL (control, = PR #1.7 universe + crypto via HL core)

Usage:
  uv run python scripts/backtest_three_venues_funding.py               # fetch 30 d live, write cache, run
  uv run python scripts/backtest_three_venues_funding.py --from-cache  # offline, reports/backtest_three_venues_cache.json
  (the cache and the full JSON report are .gitignored; --from-cache without a cache exits 2 with a clear message)

Sources: Arcus GET /v1/fundingRates + /v1/markets + /v1/markets/feeSchedules; HL POST /info fundingHistory +
metaAndAssetCtxs (core, {"dex":"io"}); Lighter GET /api/v1/fundings (1h) + /api/v1/orderBookDetails (fetchers reused
from scripts/analyze_rwa_funding_and_basis.py and src/phase0_probe/lighter.py). Only hours present on BOTH legs
are used. If a venue has < 30 d for a symbol, the real coverage is reported (no padding).
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import pathlib
import sys
from decimal import Decimal
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from phase0_probe.dec import BPS, D, dumps, fmt, loads, now_ms  # noqa: E402
from phase0_probe.funding import align_hourly, sign_flips  # noqa: E402
from phase0_probe.lighter import (LIGHTER_FEE_TIERS, LIGHTER_REST, funding_history, order_book_details,  # noqa: E402
                                  parse_lighter, tradable)
from phase0_probe.sessions import to_et  # noqa: E402
from phase0_probe.three_venue_backtest import capital_per_notional, round_trip, walk_forward  # noqa: E402

CRYPTO = ("BTC", "ETH", "SOL")
EQUITY = ("NVDA", "SNDK", "DRAM", "MU", "NBIS", "CRCL", "INTC", "AAPL", "GOOGL", "META")
DEFAULT_CACHE = ROOT / "reports" / "backtest_three_venues_cache.json"
HOUR_MS = 3_600_000
PAIRS = {"arcus_lighter": ("arcus", "lighter"), "hl_lighter": ("hl", "lighter"), "arcus_hl": ("arcus", "hl")}
L_STD = LIGHTER_FEE_TIERS["standard"]
L_PREM = LIGHTER_FEE_TIERS["premium"]
S2, S4 = Decimal("2.0"), Decimal("4.0")


def _load_rwa_module() -> Any:
    spec = importlib.util.spec_from_file_location("analyze_rwa_funding_and_basis",
                                                  ROOT / "scripts" / "analyze_rwa_funding_and_basis.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


async def fetch_cache(days: int) -> dict[str, Any]:
    import aiohttp

    from phase0_probe.discovery import parse_arcus, parse_hl
    from phase0_probe.venues import ARCUS_REST, ENTROPY_DEX, get_json, hl_info
    rwa = _load_rwa_module()
    t0 = now_ms()
    end = t0 // HOUR_MS * HOUR_MS + 60_000
    start = end - days * 24 * HOUR_MS
    out: dict[str, Any] = {"generated_ms": t0, "generated_et": to_et(t0).isoformat(), "days": days, "start_ms": start,
                           "end_ms": end, "source": "live", "symbols": {}}
    async with aiohttp.ClientSession() as sess:
        markets = await get_json(sess, f"{ARCUS_REST}/v1/markets")
        fees = await get_json(sess, f"{ARCUS_REST}/v1/markets/feeSchedules")
        core = await hl_info(sess, {"type": "metaAndAssetCtxs"})
        io = await hl_info(sess, {"type": "metaAndAssetCtxs", "dex": ENTROPY_DEX})
        lt_body = await order_book_details(sess, LIGHTER_REST)
        arcus = {a.base: a for a in parse_arcus(markets, fees) if a.status == "ONLINE"}
        a_raw = {str(m["baseAsset"]).upper(): m for m in markets["markets"]}
        hl_core = {h.base: h for h in parse_hl(core, dex="") if not h.is_delisted}
        hl_io = {h.base: h for h in parse_hl(io, dex=ENTROPY_DEX) if not h.is_delisted}
        lt = {m.symbol: m for m in parse_lighter(lt_body) if tradable(m)}
        for s in CRYPTO + EQUITY:
            h = hl_core.get(s) if s in CRYPTO else hl_io.get(s)
            rec: dict[str, Any] = {"present": {"arcus": s in arcus, "hl": h is not None, "lighter": s in lt}}
            if s in arcus:
                am = a_raw[s]
                rec["arcus"] = {"market": arcus[s].market, "maker_fee": arcus[s].maker_fee,
                                "taker_fee": arcus[s].taker_fee, "imf": D(str(am["initialMarginFraction"])),
                                "off_hours_imf": D(str(am["offHoursInitialMarginFraction"])),
                                "raw": [[t, r] for t, r in await rwa.arcus_history(sess, arcus[s].market, start, end)]}
                await asyncio.sleep(1)
            if h is not None:
                rec["hl"] = {"coin": h.coin, "dex": h.dex, "maker_fee": h.maker_fee, "taker_fee": h.taker_fee,
                             "max_leverage": D(h.max_leverage),
                             "raw": [[t, r] for t, r in await rwa.hl_history(sess, h.coin, start, end)]}
                await asyncio.sleep(1)
            if s in lt:
                m = lt[s]
                rows, raw = await funding_history(sess, m.market_id, start, end)
                rec["lighter"] = {"market_id": m.market_id, "min_imf": m.min_imf, "max_leverage": m.max_leverage,
                                  "maker_fee": Decimal(0), "taker_fee": Decimal(0), "asset_class": m.asset_class,
                                  "raw": [[t, r] for t, r in rows], "raw_rows_sample": raw[:3]}
            out["symbols"][s] = rec
    return out


def imf(rec: dict[str, Any], venue: str) -> Decimal:
    if venue == "arcus":
        return D(rec["arcus"]["off_hours_imf"])         # binding (higher) Arcus requirement, used for all hours
    if venue == "hl":
        return Decimal(1) / D(rec["hl"]["max_leverage"])
    return D(rec["lighter"]["min_imf"])


def fee(rec: dict[str, Any], venue: str, side: str) -> Decimal:
    return D(rec[venue][f"{side}_fee"])


def tiers_for(pair: str, rec: dict[str, Any]) -> dict[str, Decimal]:
    """Round-trip cost tiers (fraction). Lighter Standard = 0/0 (300 ms taker speed bump); Premium = 0.4/2.8 bps."""
    if pair == "arcus_lighter":
        am = fee(rec, "arcus", "maker")
        return {"a) A-maker+L-std +2.0bp slip": round_trip(am, L_STD["maker"], S2),
                "a) A-maker+L-std +4.0bp slip": round_trip(am, L_STD["taker"], S4),
                "c) A-maker+L-prem-maker +2.0bp": round_trip(am, L_PREM["maker"], S2),
                "c) A-maker+L-prem-taker +2.0bp": round_trip(am, L_PREM["taker"], S2)}
    if pair == "hl_lighter":
        hm, ht = fee(rec, "hl", "maker"), fee(rec, "hl", "taker")
        return {"b) HL-maker+L-std +2.0bp": round_trip(hm, L_STD["taker"], S2),
                "b) HL-taker+L-std +2.0bp": round_trip(ht, L_STD["taker"], S2),
                "b) HL-taker+L-std +4.0bp": round_trip(ht, L_STD["taker"], S4),
                "c) HL-maker+L-prem-taker +2.0bp": round_trip(hm, L_PREM["taker"], S2)}
    am, ht = fee(rec, "arcus", "maker"), fee(rec, "hl", "taker")
    return {"ctl) A-maker+HL-taker +2.0bp": round_trip(am, ht, S2),
            "ctl) PR#1.7 optimistic 2.8bp": Decimal("2.8") / BPS,
            "ctl) PR#1.7 conservative 8.3bp": Decimal("8.3") / BPS}


def prepare(cache: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for pair, (va, vb) in PAIRS.items():
        data, cap, tiers, cov = {}, {}, {}, {}
        for s, rec in cache["symbols"].items():
            if va not in rec or vb not in rec:
                cov[s] = {"included": False, "reason": f"missing on {[v for v in (va, vb) if v not in rec]}"}
                continue
            a = [(int(t), D(r)) for t, r in rec[va]["raw"]]
            b = [(int(t), D(r)) for t, r in rec[vb]["raw"]]
            rows = [x for x in align_hourly(a, b) if x[0] >= cache["start_ms"]]
            first = {va: min((t for t, _ in a), default=None), vb: min((t for t, _ in b), default=None)}
            cov[s] = {"included": bool(rows), "aligned_h": len(rows), f"{va}_h": len(a), f"{vb}_h": len(b),
                      "first_aligned_et": to_et(rows[0][0]).isoformat() if rows else None,
                      "first_et": {k: to_et(v).isoformat() if v else None for k, v in first.items()},
                      "gaps_h": sum((y[0] - x[0]) // HOUR_MS - 1 for x, y in zip(rows, rows[1:])),
                      "diff_sign_flips": sign_flips([h - l for _, l, h in rows])}
            if not rows:
                continue
            data[s] = rows
            cap[s] = capital_per_notional(imf(rec, va), imf(rec, vb))
            tiers[s] = tiers_for(pair, rec)
        out[pair] = {"data": data, "capital": cap, "tiers": tiers, "coverage": cov}
    return out


def run(prep: dict[str, Any]) -> dict[str, Any]:
    res: dict[str, Any] = {}
    for pair, p in prep.items():
        if not p["data"]:
            res[pair] = {"coverage": p["coverage"], "tiers": {}}
            continue
        strategies = ("A", "B") if "arcus" in pair else ("A",)
        names = list(next(iter(p["tiers"].values())).keys())
        groups = {"all": list(p["data"]), "crypto": [s for s in p["data"] if s in CRYPTO],
                  "equity": [s for s in p["data"] if s in EQUITY]}
        out: dict[str, Any] = {}
        for g, syms in groups.items():
            if not syms:
                continue
            for tier in names:
                rt = {s: p["tiers"][s][tier] for s in syms}
                out[f"{g}|{tier}"] = walk_forward({s: p["data"][s] for s in syms}, {s: p["capital"][s] for s in syms},
                                                  rt, strategies)
        res[pair] = {"coverage": p["coverage"], "capital": p["capital"], "strategies": strategies,
                     "tier_round_trip_bps": {s: {k: v * BPS for k, v in t.items()} for s, t in p["tiers"].items()},
                     "runs": out}
    return res


def P(x: Decimal | None, n: int = 2) -> str:
    return fmt(x, n) if x is not None else "–"


def md(rep: dict[str, Any]) -> str:
    L: list[str] = []
    a = L.append
    a("# Sprint 3A — three-pair 30-day hourly funding walk-forward (Arcus / Entropy-HL / Lighter)\n")
    a(f"Data {rep['data_source']} · generated {rep['data_generated_et']} · window {rep['window_et'][0]} → "
      f"{rep['window_et'][1]} (ET). Aligned hourly payments only; READ-ONLY, Decimal only.\n")
    a("Engine = PR #1.7 `backtest.py` unchanged (decision for payment i sees diff[0..i−1] only; open earns i onward; "
      "close at i forfeits i; half the round trip at open, half at close; forced close at data end). Walk-forward: "
      "chronological 50/50 split per symbol; the portfolio-ROE-best grid point of the FIRST half (2 strategies × "
      "K∈{1,3} × entry∈{12,18,25,35}% × exit∈{0,4}%; strategy B = Arcus off-hours window, Arcus pairs only) is the "
      "only set run on the SECOND half. Capital per $1 notional per leg = (IMF_A + IMF_B) × 1.5 (Arcus off-hours IMF, "
      "HL 1/maxLeverage, Lighter min IMF). ROE annualized over each symbol's own sample, equal capital, always "
      "allocated. Reversals = consecutive trades with opposite direction. Breakeven h = round trip ÷ realised "
      "in-position carry per hour (median over symbols).\n")
    names = {"arcus_lighter": "Arcus ↔ Lighter", "hl_lighter": "Entropy(HL) ↔ Lighter",
             "arcus_hl": "Arcus ↔ Entropy (control)"}
    a("## Coverage (aligned hours per pair)\n")
    a("| Sym | " + " | ".join(names.values()) + " |")
    a("|---|---|---|---|")
    syms = sorted({s for p in rep["pairs"].values() for s in p["coverage"]}, key=lambda s: (s not in CRYPTO, s))
    for s in syms:
        cells = []
        for k in names:
            c = rep["pairs"][k]["coverage"].get(s, {})
            cells.append(f"{c.get('aligned_h', 0)}h" + (f" (gaps {c['gaps_h']}h)" if c.get("gaps_h") else "")
                         if c.get("included") else f"— {c.get('reason', '')}")
        a(f"| {s} | " + " | ".join(cells) + " |")
    a("\n## Walk-forward summary\n")
    a("| Pair | group | cost tier | RT bps (median) | IS params | IS ROE %/yr | OOS ROE %/yr | OOS net bps (mean) "
      "| OOS trades | OOS avg hold h | OOS reversals | OOS breakeven h | sym>0 OOS |")
    a("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for k, label in names.items():
        p = rep["pairs"][k]
        for key, r in (p.get("runs") or {}).items():
            g, tier = key.split("|", 1)
            if not r["in_sample"]:
                continue
            ins, oos = r["in_sample"], r["out_of_sample"]
            rts = sorted(m["round_trip_bps"] for m in ins["per_symbol"].values())
            pf, po = ins["portfolio"], oos["portfolio"]
            a(f"| {label} | {g} | {tier} | {P(rts[len(rts) // 2], 2)} | {ins['params']['label']} | "
              f"{P(pf['roe_annualized_pct_capital_always_allocated'])} | "
              f"{P(po['roe_annualized_pct_capital_always_allocated'])} | {P(po['mean_net_notional_bps'])} | "
              f"{po['opens']} | {P(po['avg_holding_h'], 1)} | {po['reversals']} | "
              f"{P(po['median_breakeven_h_in_position'], 1)} | {po['symbols_net_positive']}/{po['symbols']} |")
    a("\n## Per-symbol OOS (first cost tier of each pair, group = all)\n")
    for k, label in names.items():
        runs = rep["pairs"][k].get("runs") or {}
        first = next((v for kk, v in runs.items() if kk.startswith("all|")), None)
        if not first or not first["in_sample"]:
            continue
        tier = next(kk for kk in runs if kk.startswith("all|")).split("|", 1)[1]
        a(f"**{label}** — tier `{tier}`, params `{first['in_sample']['params']['label']}`\n")
        a("| Sym | IS h | OOS h | IS ROE %/yr | OOS ROE %/yr | OOS gross bps | OOS cost bps | OOS trades | reversals "
          "| avg hold h | breakeven h | capital/$1 |")
        a("|---|---|---|---|---|---|---|---|---|---|---|---|")
        for s, mo in first["out_of_sample"]["per_symbol"].items():
            mi = first["in_sample"]["per_symbol"].get(s, {})
            a(f"| {s} | {mi.get('sample_hours', 0)} | {mo['sample_hours']} | {P(mi.get('roe_annualized_pct'))} | "
              f"{P(mo['roe_annualized_pct'])} | {P(mo['gross_funding_bps'])} | {P(mo['total_cost_bps'])} | "
              f"{mo['opens']} | {mo['reversals']} | {P(mo['avg_holding_h'], 1)} | "
              f"{P(mo['breakeven_h_in_position'], 1)} | {P(mo['capital_per_notional'], 4)} |")
        a("")
    return "\n".join(L) + "\n"


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--from-cache", action="store_true")
    ap.add_argument("--cache", default=str(DEFAULT_CACHE))
    ap.add_argument("--out", default=str(ROOT / "reports"))
    args = ap.parse_args(argv)
    cache_path = pathlib.Path(args.cache)
    if args.from_cache:
        if not cache_path.is_file():
            print(f"--from-cache: {cache_path} not found. The cache is not committed to git (.gitignore); run once "
                  "without --from-cache to fetch the 30 d window live and write it.", file=sys.stderr)
            return 2
        cache = loads(cache_path.read_text())
    else:
        cache = await fetch_cache(args.days)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(dumps(cache))
    rep = {"data_source": cache["source"] if not args.from_cache else f"cache:{cache_path.name}",
           "data_generated_et": cache["generated_et"],
           "window_et": [to_et(cache["start_ms"]).isoformat(), to_et(cache["end_ms"]).isoformat()],
           "lighter_fee_tiers": LIGHTER_FEE_TIERS, "pairs": run(prepare(cache))}
    out = pathlib.Path(args.out)
    (out / "backtest_three_venues.json").write_text(dumps(rep))
    text = md(rep)
    (out / "backtest_three_venues.md").write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
