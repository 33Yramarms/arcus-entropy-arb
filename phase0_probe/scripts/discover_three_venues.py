"""Sprint 3A deliverable 2 — three-venue overlap + contract-spec alignment (PUBLIC, READ-ONLY, zero keys, Decimal).

Arcus (all ONLINE perps) × Hyperliquid core (dex "") + Entropy (dex "io") × Lighter mainnet (active perps); plus a
metadata-only overlap count for Lighter on Robinhood Chain. Writes reports/three_venue_overlap.{json,md} and every raw
response under reports/raw/ (``three_venues_*.json``, ``lighter_*.json``; .gitignored, local only).

Usage: uv run python scripts/discover_three_venues.py [--out reports]

Sources: Arcus GET /v1/markets, /v1/markets/feeSchedules, /v1/feetiers; HL POST /info perpDexs, metaAndAssetCtxs
(core and {"dex":"io"}), predictedFundings, spotMeta (collateral token name); Lighter GET /api/v1/orderBookDetails
?filter=perp (mainnet + Robinhood Chain), GET /api/v1/funding-rates (reference only) and ONE ``market_stats/all``
snapshot from the read-only WebSocket (current hourly funding, %). Lighter RWA asset types come from the docs table
docs_snapshot/lighter/trading_real-world-assets-rwas_market-specifications.md.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import sys
from decimal import Decimal
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import aiohttp  # noqa: E402
import websockets  # noqa: E402

from phase0_probe.dec import BPS, D, D_opt, dumps, fmt, loads, now_ms  # noqa: E402
from phase0_probe.discovery import parse_arcus, parse_hl, parse_predicted  # noqa: E402
from phase0_probe.lighter import (LIGHTER_FEE_TIERS, LIGHTER_REST, LIGHTER_RH_REST, LIGHTER_WS,  # noqa: E402
                                  order_book_details, parse_lighter, rwa_types_from_docs, tradable,
                                  ws_funding_pct_to_hourly)
from phase0_probe.lighter import get_json as lighter_get  # noqa: E402
from phase0_probe.sessions import session_at, to_et  # noqa: E402
from phase0_probe.three_venues import (ARCUS_CLASS, CORE_CRYPTO, CORE_EQUITY, LIGHTER_CLASS, QUOTE,  # noqa: E402
                                       VenueMarket, align, name_variant_candidates, overlap_row, overlaps)
from phase0_probe.venues import ARCUS_REST, ENTROPY_DEX, get_json, hl_info  # noqa: E402

RWA_DOC = ROOT / "docs_snapshot" / "lighter" / "trading_real-world-assets-rwas_market-specifications.md"


async def lighter_market_stats_snapshot(url: str = LIGHTER_WS, timeout_s: int = 20) -> dict[str, Any] | None:
    """One ``market_stats/all`` subscription snapshot (all markets, % hourly funding), then disconnect."""
    async with websockets.connect(url, max_size=2 ** 25, ping_interval=20, open_timeout=15) as ws:
        await ws.send(json.dumps({"type": "subscribe", "channel": "market_stats/all"}))
        async def first() -> dict[str, Any]:
            while True:
                msg = loads(await ws.recv())
                if msg.get("channel") == "market_stats:all" and isinstance(msg.get("market_stats"), dict):
                    return msg
        return await asyncio.wait_for(first(), timeout=timeout_s)


async def fetch(raw: pathlib.Path) -> dict[str, Any]:
    raw.mkdir(parents=True, exist_ok=True)
    async with aiohttp.ClientSession() as s:
        t0 = now_ms()
        (markets, fee_sched, fee_tiers, dexs, core, io, predicted, spot, lt, rh) = await asyncio.gather(
            get_json(s, f"{ARCUS_REST}/v1/markets"),
            get_json(s, f"{ARCUS_REST}/v1/markets/feeSchedules"),
            get_json(s, f"{ARCUS_REST}/v1/feetiers"),
            hl_info(s, {"type": "perpDexs"}),
            hl_info(s, {"type": "metaAndAssetCtxs"}),
            hl_info(s, {"type": "metaAndAssetCtxs", "dex": ENTROPY_DEX}),
            hl_info(s, {"type": "predictedFundings"}),
            hl_info(s, {"type": "spotMeta"}),
            order_book_details(s, LIGHTER_REST),
            order_book_details(s, LIGHTER_RH_REST))
        t1 = now_ms()
        await asyncio.sleep(2)
        try:
            lt_rates = await lighter_get(s, f"{LIGHTER_REST}/api/v1/funding-rates")
        except aiohttp.ClientError as exc:
            lt_rates = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        stats = await lighter_market_stats_snapshot()
    except (OSError, websockets.WebSocketException, asyncio.TimeoutError) as exc:
        stats = {"error": f"{type(exc).__name__}: {exc}"}
    named = {"three_venues_arcus_markets": markets, "three_venues_arcus_fee_schedules": fee_sched,
             "three_venues_arcus_feetiers": fee_tiers, "three_venues_hl_perp_dexs": dexs,
             "three_venues_hl_core_meta_ctxs": core, "three_venues_hl_io_meta_ctxs": io,
             "three_venues_hl_predicted_fundings": predicted, "three_venues_hl_spot_meta_tokens": spot.get("tokens", [])[:5],
             "lighter_orderBookDetails_mainnet": lt, "lighter_orderBookDetails_robinhood": rh,
             "lighter_funding_rates": lt_rates, "lighter_ws_market_stats_all_snapshot": stats}
    for name, body in named.items():
        (raw / f"{name}.json").write_text(dumps(body))
    return dict(markets=markets, fee_sched=fee_sched, dexs=dexs, core=core, io=io, predicted=predicted, spot=spot,
                lt=lt, rh=rh, lt_rates=lt_rates, stats=stats, t_rest_start_ms=t0, t_rest_end_ms=t1)


def venue_markets(src: dict[str, Any]) -> tuple[list[VenueMarket], dict[str, Any]]:
    out: list[VenueMarket] = []
    a_raw = {m["marketDisplayName"]: m for m in src["markets"]["markets"]}
    for a in parse_arcus(src["markets"], src["fee_sched"]):
        m = a_raw[a.market]
        if a.status != "ONLINE" or m.get("type") != "PERPETUAL":
            continue
        off = D_opt(None if m.get("offHoursInitialMarginFraction") is None else str(m["offHoursInitialMarginFraction"]))
        out.append(VenueMarket(
            "arcus", a.base, a.market, ARCUS_CLASS.get(str(a.category), "unknown"),
            f"{m.get('quoteAsset')} price / USDG collateral",
            D_opt(None if m.get("oraclePrice") is None else str(m["oraclePrice"])),
            D_opt(None if m.get("markPrice") is None else str(m["markPrice"])), a.max_leverage,
            (Decimal(1) / off) if off else None, a.maker_fee, a.taker_fee, a.funding_hourly, a.min_notional,
            note=f"isOutsideRth={m.get('isOutsideRth')}"))
    pred = parse_predicted(src["predicted"])
    tokens = {t["index"]: t["name"] for t in src["spot"].get("tokens", [])}
    io_coll = tokens.get(src["io"][0].get("collateralToken"), "?")
    for dex, body, venue in (("", src["core"], "hl_core"), (ENTROPY_DEX, src["io"], "hl_io")):
        ctx_by = {u["name"]: c for u, c in zip(body[0]["universe"], body[1])}
        for h in parse_hl(body, dex=dex, predicted=pred if dex == "" else None):
            if h.is_delisted:
                continue
            c = ctx_by[h.coin]
            out.append(VenueMarket(
                venue, h.base, h.coin, "crypto" if venue == "hl_core" else "rwa_io",
                QUOTE[venue] if venue == "hl_core" else f"{io_coll} collateral (collateralToken "
                                                         f"{src['io'][0].get('collateralToken')})",
                D_opt(None if c.get("oraclePx") is None else str(c["oraclePx"])), h.mark_px, D(h.max_leverage), None,
                h.maker_fee, h.taker_fee, h.funding_hourly, h.min_notional,
                note=f"margin={h.margin_mode} growth={h.growth_mode}"))
    stats = (src["stats"] or {}).get("market_stats") if isinstance(src["stats"], dict) else None
    rwa = rwa_types_from_docs(RWA_DOC)
    lts = [m for m in parse_lighter(src["lt"], rwa) if tradable(m)]
    for m in lts:
        st = (stats or {}).get(str(m.market_id)) or {}
        out.append(VenueMarket(
            "lighter", m.symbol, str(m.market_id), LIGHTER_CLASS.get(m.asset_class, m.asset_class), QUOTE["lighter"],
            m.index_price, m.mark_price, m.max_leverage, None, Decimal(0), Decimal(0),
            ws_funding_pct_to_hourly(st.get("current_funding_rate")) if st else None, m.min_quote_amount,
            note=f"class_src={m.class_source} api_fee={m.maker_fee_raw}/{m.taker_fee_raw} multiplier={m.multiplier} "
                 f"defaultLev={fmt(m.default_leverage, 1)} min_base={m.min_base_amount}"))
    rh = [m for m in parse_lighter(src["rh"], rwa) if tradable(m)]
    meta = {"lighter_active_perps": len(lts), "lighter_all_perps": len(src["lt"].get("order_book_details") or []),
            "robinhood_active_perps": len(rh), "robinhood_symbols": sorted(m.symbol for m in rh),
            "io_collateral_token": io_coll, "lighter_market_stats_ok": stats is not None}
    return out, meta


def build(src: dict[str, Any]) -> dict[str, Any]:
    vms, meta = venue_markets(src)
    by = align(vms)
    sets = overlaps(by)
    rows = {s: overlap_row(s, by[s]) for s in sorted(set(sets["arcus_lighter"]) | set(sets["hl_lighter"]))}
    clean = {k: [s for s in v if s in rows and not rows[s]["price_mismatch"]] if k != "arcus_hl_control" else v
             for k, v in sets.items()}
    grouped = {k: {g: [s for s in v if s in rows and rows[s]["group"] == g]
                   for g in ("crypto", "us_equity_etf", "other_rwa")} for k, v in clean.items() if k != "arcus_hl_control"}
    rh_syms = set(meta["robinhood_symbols"])
    lt_syms = {m.base for m in vms if m.venue == "lighter"}
    a_syms = {m.base for m in vms if m.venue == "arcus"}
    h_syms = {m.base for m in vms if m.venue in ("hl_core", "hl_io")}
    return {
        "generated_ms": now_ms(), "generated_et": to_et(src["t_rest_end_ms"]).isoformat(),
        "session_et": session_at(src["t_rest_end_ms"]),
        "rest_snapshot_window_ms": [src["t_rest_start_ms"], src["t_rest_end_ms"]],
        "venue_counts": {v: sum(1 for m in vms if m.venue == v) for v in ("arcus", "hl_core", "hl_io", "lighter")},
        "meta": meta, "overlaps_all": sets, "overlaps_clean": clean, "overlaps_grouped": grouped,
        "price_mismatch_excluded": sorted(s for s, r in rows.items() if r["price_mismatch"]),
        "class_conflicts": sorted(s for s, r in rows.items() if r["class_conflict"]),
        "name_variant_candidates": name_variant_candidates(by),
        "robinhood": {"active_perps": meta["robinhood_active_perps"],
                      "overlap_with_lighter_mainnet": sorted(rh_syms & lt_syms),
                      "overlap_with_arcus": sorted(rh_syms & a_syms), "overlap_with_hl": sorted(rh_syms & h_syms),
                      "overlap_with_arcus_and_hl": sorted(rh_syms & a_syms & h_syms),
                      "only_on_robinhood": sorted(rh_syms - lt_syms)},
        "core_symbols": {s: {"in_rows": s in rows, "venues": sorted(by.get(s, {}))} for s in CORE_CRYPTO + CORE_EQUITY},
        "lighter_fee_tiers": LIGHTER_FEE_TIERS, "rows": rows,
    }


def _b(x: Decimal | None, n: int = 1) -> str:
    return fmt(x, n) if x is not None else "–"


def _fee(m: dict[str, Any] | None) -> str:
    if not m or m.get("maker_fee") is None:
        return "–"
    return f"{fmt(m['maker_fee'] * BPS, 2)}/{fmt(m['taker_fee'] * BPS, 2)}"


def md(rep: dict[str, Any]) -> str:
    L: list[str] = []
    a = L.append
    a("# Sprint 3A — Arcus × Entropy(HL core + io) × Lighter: overlap & contract-spec alignment\n")
    a(f"Snapshot {rep['generated_et']} (ET, session `{rep['session_et']}`), REST window "
      f"{rep['rest_snapshot_window_ms'][1] - rep['rest_snapshot_window_ms'][0]} ms. READ-ONLY, zero keys, Decimal only. "
      "Exact-symbol matching; rows whose oracle prices differ by > 1000 bps are excluded as probable different "
      "underlying / contract size.\n")
    c = rep["venue_counts"]
    a(f"Listed perps: Arcus ONLINE {c['arcus']}, HL core {c['hl_core']}, Entropy io {c['hl_io']}, Lighter active "
      f"{c['lighter']} (of {rep['meta']['lighter_all_perps']}). Lighter on Robinhood Chain active perps: "
      f"{rep['robinhood']['active_perps']}.\n")
    a("## Pairwise overlaps (clean)\n")
    a("| Set | total | crypto | US equity / ETF / index | other RWA |")
    a("|---|---|---|---|---|")
    names = {"arcus_lighter": "Arcus ∩ Lighter", "hl_lighter": "HL(core ∪ io) ∩ Lighter",
             "hl_core_lighter": "HL core ∩ Lighter", "io_lighter": "Entropy io ∩ Lighter",
             "arcus_hl_lighter": "Arcus ∩ HL ∩ Lighter"}
    for k, label in names.items():
        g = rep["overlaps_grouped"][k]
        a(f"| {label} | {len(rep['overlaps_clean'][k])} | {len(g['crypto'])} | {len(g['us_equity_etf'])} | "
          f"{len(g['other_rwa'])} |")
    a(f"| Arcus ∩ HL (control) | {len(rep['overlaps_all']['arcus_hl_control'])} | | | |\n")
    for k, label in names.items():
        g = rep["overlaps_grouped"][k]
        a(f"**{label}** — crypto: {', '.join(g['crypto']) or '—'}; US equity/ETF/index: "
          f"{', '.join(g['us_equity_etf']) or '—'}; other RWA: {', '.join(g['other_rwa']) or '—'}\n")
    a(f"Excluded (oracle mismatch > 1000 bps): {', '.join(rep['price_mismatch_excluded']) or 'none'}. "
      f"Class conflicts (crypto on one venue, RWA on another): {', '.join(rep['class_conflicts']) or 'none'}.\n")
    a("## Core symbols — quote, oracle deviation, leverage, fees, funding\n")
    a("Oracle = Arcus `oraclePrice`, HL `oraclePx`, Lighter `index_price` (same REST window). Fees maker/taker bps "
      "(Arcus tier 0 of the market schedule; HL base tier × HIP-3 scale; Lighter Standard 0/0). Funding = current "
      "hourly rate annualized (Arcus `fundingRate`, HL ctx `funding`, Lighter WS `current_funding_rate`).\n")
    a("| Sym | class | HL leg | oracle A−L bps | oracle H−L bps | oracle A−H bps | mark A−L | mark H−L | maxLev A (off) "
      "| maxLev H | maxLev L | fee A | fee H | fee L std | fund APR A % | H % | L % |")
    a("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    rows = rep["rows"]
    order = [s for s in CORE_CRYPTO + CORE_EQUITY if s in rows] + \
            sorted(s for s in rep["overlaps_clean"]["arcus_hl_lighter"] if s not in CORE_CRYPTO + CORE_EQUITY)
    for s in order:
        r = rows[s]
        m = r["markets"]
        A, Lm = m.get("arcus"), m.get("lighter")
        H = m.get(r["hl_leg"]) if r["hl_leg"] else None
        def apr(v: str) -> str:
            x = r.get(f"funding_apr_{v}")
            return fmt(x * 100, 2) if x is not None else "–"
        a(f"| {s} | {r['class']} | {r['hl_leg'] or '–'} | {_b(r['oracle_arcus_vs_lighter_bps'])} | "
          f"{_b(r['oracle_hl_vs_lighter_bps'])} | {_b(r['oracle_arcus_vs_hl_bps'])} | "
          f"{_b(r['mark_arcus_vs_lighter_bps'])} | {_b(r['mark_hl_vs_lighter_bps'])} | "
          f"{(fmt(A['max_leverage'], 0) + ' (' + fmt(A['max_leverage_off_hours'], 1) + ')') if A and A['max_leverage'] else '–'} | "
          f"{fmt(H['max_leverage'], 0) if H else '–'} | {fmt(Lm['max_leverage'], 0) if Lm else '–'} | "
          f"{_fee(A)} | {_fee(H)} | {'0/0' if Lm else '–'} | {apr('arcus')} | {apr(r['hl_leg']) if r['hl_leg'] else '–'} "
          f"| {apr('lighter')} |")
    a("\n## Quote / collateral currency\n")
    a("| Venue | price quote | collateral |")
    a("|---|---|---|")
    a("| Arcus | `quoteAsset` = USD | USDG (settlement stablecoin, docs concepts/onboarding.md) |")
    a("| HL core | USDT-denominated oracle for most perps (quanto) | USDC |")
    a(f"| Entropy io | [待实测确认] oracle denomination | {rep['meta']['io_collateral_token']} (collateralToken) |")
    a("| Lighter | USD index (`index_price`) | USDC |\n")
    a("## Lighter fee tiers (docs trading/trading-fees.md, account-types.md)\n")
    a("| Tier | maker bps | taker bps | taker latency | maker latency | cancel/modify latency | note |")
    a("|---|---|---|---|---|---|---|")
    for k, t in rep["lighter_fee_tiers"].items():
        a(f"| {k} | {fmt(t['maker'] * BPS, 2)} | {fmt(t['taker'] * BPS, 2)} | {t['taker_latency_ms']} ms | "
          f"{t['maker_latency_ms']} ms | {t['cancel_modify_latency_ms']} ms | {t['note']} |")
    a("\n## Lighter on Robinhood Chain (metadata only)\n")
    rh = rep["robinhood"]
    a(f"Active perps {rh['active_perps']}; overlap with Lighter mainnet {len(rh['overlap_with_lighter_mainnet'])}, "
      f"with Arcus {len(rh['overlap_with_arcus'])}, with HL {len(rh['overlap_with_hl'])}, with Arcus ∩ HL "
      f"{len(rh['overlap_with_arcus_and_hl'])} ({', '.join(rh['overlap_with_arcus_and_hl'])}). Only on RH: "
      f"{', '.join(rh['only_on_robinhood']) or 'none'}.\n")
    if rep["name_variant_candidates"]:
        a("## Name-variant candidates (NOT merged)\n")
        for v in rep["name_variant_candidates"]:
            a(f"- {v['a']} {v['a_venues']} vs {v['b']} {v['b_venues']}: price ratio "
              f"{fmt(v['price_ratio_a_over_b'], 4) if v['price_ratio_a_over_b'] else 'n/a'} — {v['note']}")
    return "\n".join(L) + "\n"


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=str(ROOT / "reports"))
    args = ap.parse_args(argv)
    out = pathlib.Path(args.out)
    src = await fetch(out / "raw")
    rep = build(src)
    (out / "three_venue_overlap.json").write_text(dumps(rep))
    text = md(rep)
    (out / "three_venue_overlap.md").write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
