"""Sprint 3A — three-venue (Arcus × Entropy/Hyperliquid × Lighter) market alignment: pure functions, Decimal only.

Venue keys: ``arcus``, ``hl_core`` (Hyperliquid core perp dex ""), ``hl_io`` (Entropy HIP-3 dex "io"), ``lighter``.
Symbols are matched on the EXACT upper-case base symbol only (Arcus ``baseAsset``, HL coin without the ``io:``
prefix, Lighter ``symbol``). Name variants (``1000BONK`` / ``KBONK``, ``TENCENT`` / ``TCNT`` ...) are NOT merged:
they are listed as candidates with their price ratio so a human can confirm the contract size first.
Every overlap row carries an oracle sanity check: |oracle deviation| > ``PRICE_MISMATCH_BPS`` means the same ticker
very likely tracks a different underlying or contract size; such rows are flagged and excluded from the clean lists.

Quote / collateral (docs, see reports/three_venue_overlap.md):
* Arcus: prices in ``quoteAsset`` "USD"; collateral / settlement USDG (docs.arcus.xyz/concepts/onboarding.md).
* Hyperliquid core: collateral USDC; oracle "denominated in USDT" for most perps (quanto; hl contract-specifications).
* Entropy io: ``collateralToken`` 0 = spot token 0 "USDC" (live spotMeta); oracle denomination [待实测确认].
* Lighter: USDC (developers/getting-started/core-concepts.md "min_quote_amount (in USDC)").
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any, Iterable

from phase0_probe.dec import BPS, HOURS_PER_YEAR

PRICE_MISMATCH_BPS = Decimal(1_000)
CORE_CRYPTO = ("BTC", "ETH", "SOL")
CORE_EQUITY = ("NVDA", "SNDK", "DRAM", "MU", "NBIS", "CRCL", "INTC")

ARCUS_CLASS = {"CRYPTO": "crypto", "EQUITIES": "equity", "INDICES": "etf_index", "COMMODITIES": "commodity"}
LIGHTER_CLASS = {"crypto": "crypto", "equity": "equity", "etf": "etf_index", "index": "etf_index",
                 "commodity": "commodity", "fx": "fx", "bond": "bond", "pre-ipo equity": "pre_ipo",
                 "preipo_prelaunch": "pre_ipo", "rwa": "rwa_unclassified"}
GROUP = {"crypto": "crypto", "equity": "us_equity_etf", "etf_index": "us_equity_etf", "commodity": "other_rwa",
         "fx": "other_rwa", "bond": "other_rwa", "pre_ipo": "other_rwa", "rwa_unclassified": "other_rwa",
         "rwa_io": "us_equity_etf"}
QUOTE = {"arcus": "USD price / USDG collateral", "hl_core": "USDC collateral (USDT-denominated oracle)",
         "hl_io": "USDC collateral (collateralToken 0)", "lighter": "USDC"}
NAME_VARIANTS = (("1000BONK", "KBONK"), ("1000PEPE", "KPEPE"), ("1000SHIB", "KSHIB"), ("1000FLOKI", "KFLOKI"),
                 ("TENCENT", "TCNT"), ("SKHYNIX", "SKHX"), ("OPENAI", "OAI"), ("ANTHROPIC", "ANTH"),
                 ("ANTHROPIC", "ANT"), ("XAU", "GOLD"))


@dataclass
class VenueMarket:
    venue: str
    base: str
    native: str                      # venue's own name (``BTC-USD``, ``io:NVDA``, Lighter market_id as str)
    asset_class: str                 # normalized (see *_CLASS)
    quote: str
    oracle_px: Decimal | None
    mark_px: Decimal | None
    max_leverage: Decimal | None
    max_leverage_off_hours: Decimal | None
    maker_fee: Decimal | None        # fraction
    taker_fee: Decimal | None
    funding_hourly: Decimal | None   # current / last hourly fraction (positive = longs pay)
    min_notional: Decimal | None
    note: str = ""


def bps(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    if a is None or b is None or b == 0:
        return None
    return (a - b) / b * BPS


def pick_class(markets: dict[str, VenueMarket]) -> tuple[str, bool]:
    """Normalized class for one symbol across venues: Lighter's doc-sourced class first, then Arcus, then HL.
    Returns (class, conflict) where conflict = venues disagree on crypto vs non-crypto."""
    order = [v for v in ("lighter", "arcus", "hl_io", "hl_core") if v in markets]
    classes = [markets[v].asset_class for v in order]
    chosen = classes[0] if classes else "unknown"
    if chosen in ("rwa_unclassified", "rwa_io") and len(classes) > 1:
        better = [c for c in classes if c not in ("rwa_unclassified", "rwa_io")]
        chosen = better[0] if better else chosen
    crypto = {c == "crypto" for c in classes}
    return chosen, len(crypto) > 1


def align(venues: Iterable[VenueMarket]) -> dict[str, dict[str, VenueMarket]]:
    by: dict[str, dict[str, VenueMarket]] = {}
    for m in venues:
        by.setdefault(m.base, {})[m.venue] = m
    return by


def overlap_row(sym: str, ms: dict[str, VenueMarket]) -> dict[str, Any]:
    cls, conflict = pick_class(ms)
    lt = ms.get("lighter")
    ar = ms.get("arcus")
    # HL leg: core for crypto, Entropy io for everything else (fallback to whichever exists)
    hl = (ms.get("hl_core") or ms.get("hl_io")) if cls == "crypto" else (ms.get("hl_io") or ms.get("hl_core"))
    devs = {
        "oracle_arcus_vs_lighter_bps": bps(ar.oracle_px, lt.oracle_px) if ar and lt else None,
        "oracle_hl_vs_lighter_bps": bps(hl.oracle_px, lt.oracle_px) if hl and lt else None,
        "oracle_arcus_vs_hl_bps": bps(ar.oracle_px, hl.oracle_px) if ar and hl else None,
        "mark_arcus_vs_lighter_bps": bps(ar.mark_px, lt.mark_px) if ar and lt else None,
        "mark_hl_vs_lighter_bps": bps(hl.mark_px, lt.mark_px) if hl and lt else None,
        "mark_arcus_vs_hl_bps": bps(ar.mark_px, hl.mark_px) if ar and hl else None,
    }
    mismatch = any(v is not None and abs(v) > PRICE_MISMATCH_BPS for k, v in devs.items() if k.startswith("oracle"))
    fund = {f"funding_apr_{v}": (m.funding_hourly * HOURS_PER_YEAR) if m.funding_hourly is not None else None
            for v, m in ms.items()}
    return {"symbol": sym, "class": cls, "group": GROUP.get(cls, "other"), "class_conflict": conflict,
            "price_mismatch": mismatch, "venues": sorted(ms), "hl_leg": hl.venue if hl else None,
            **devs, **fund, "markets": {v: asdict(m) for v, m in ms.items()}}


def overlaps(by: dict[str, dict[str, VenueMarket]]) -> dict[str, list[str]]:
    def has(ms: dict[str, VenueMarket], *vs: str) -> bool:
        return all(any(x in ms for x in v.split("|")) for v in vs)
    sets = {
        "arcus_lighter": [s for s, ms in by.items() if has(ms, "arcus", "lighter")],
        "hl_lighter": [s for s, ms in by.items() if has(ms, "hl_core|hl_io", "lighter")],
        "hl_core_lighter": [s for s, ms in by.items() if has(ms, "hl_core", "lighter")],
        "io_lighter": [s for s, ms in by.items() if has(ms, "hl_io", "lighter")],
        "arcus_hl_lighter": [s for s, ms in by.items() if has(ms, "arcus", "hl_core|hl_io", "lighter")],
        "arcus_hl_control": [s for s, ms in by.items() if has(ms, "arcus", "hl_core|hl_io")],
    }
    return {k: sorted(v) for k, v in sets.items()}


def name_variant_candidates(by: dict[str, dict[str, VenueMarket]]) -> list[dict[str, Any]]:
    out = []
    for a, b in NAME_VARIANTS:
        if a in by and b in by:
            pa = next((m.oracle_px for m in by[a].values() if m.oracle_px), None)
            pb = next((m.oracle_px for m in by[b].values() if m.oracle_px), None)
            out.append({"a": a, "a_venues": sorted(by[a]), "b": b, "b_venues": sorted(by[b]),
                        "price_ratio_a_over_b": (pa / pb) if pa and pb else None,
                        "merged": False, "note": "not merged — confirm underlying / contract size [待实测确认]"})
    return out
