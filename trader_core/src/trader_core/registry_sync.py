"""Startup contract-spec verifier (Sprint 4A). PURE: parses already-fetched public REST bodies (fetching lives in
``live_transport.fetch_spec_bodies``), compares them with the configured registry and fails fast on critical drift.

Live field sources (bodies captured 2026-12-01, see tests/fixtures/rest_specs_trimmed.json):

* Arcus ``GET /v1/markets`` -> ``markets[]``: ``marketDisplayName``, ``marketId``, ``status`` (``"ONLINE"``),
  ``quoteAsset`` (``"USD"``; collateral USDG), ``tickSize`` (base tier; ``tickTiers`` widen the tick above
  ``upToPrice``), ``stepSize``, ``minOrderNotional``, ``minOrderSize``, ``category`` (``CRYPTO`` / ``EQUITIES``),
  ``effectiveMakerFeePpm`` / ``effectiveTakerFeePpm`` (ppm; 100 ppm = 1 bp). No multiplier field -> 1.
* Hyperliquid ``POST /info metaAndAssetCtxs`` (+ ``dex``) -> ``[meta, ctxs]``: ``meta.universe[].name`` /
  ``szDecimals`` / ``isDelisted`` / ``growthMode`` / ``deployerFeeScale``; ``meta.collateralToken`` (token index,
  resolved to a name through ``spotMeta.tokens[]``: 0 = ``USDC``). Tick = max-decimals bound ``6 − szDecimals`` (the
  5-significant-figure rule is price dependent: ``hl_format``), lot = ``10^-szDecimals``. HL publishes NO minimum order
  value in REST -> ``min_notional`` is not compared (registry keeps the $10 working value, TODO: VERIFY_FROM_DOCS).
  Fees are not in REST either; the io deployer fee scale IS: ``scaleIfHip3 = s + 1 if s < 1 else 2 s``, growth ×0.1,
  on the 1.5 / 4.5 bps base tier (hyperliquid-docs trading/fees.md) -> compared with the registry fee class.
  Arcus ``type=PERPETUAL`` is recorded as contract type ``perpetual`` and ``quoteAsset`` is the quote.
  Entropy settlement is the ``spotMeta`` token name for ``meta.collateralToken``; that resolved name
  marks the listing perpetual. Neither annotation is compared with the config file.
* Lighter ``GET /api/v1/orderBookDetails`` -> ``order_book_details[]``: ``symbol``, ``market_id``, ``market_type``
  (``"perp"``), ``status`` (``"active"``), ``is_frozen``, ``price_decimals`` / ``size_decimals`` (tick / lot =
  ``10^-decimals``), ``min_quote_amount`` (USDC -> min notional), ``min_base_amount``, ``multiplier``. Per-market fee
  strings (``"0.0000"``) have an undocumented unit -> not compared (account tier decides fees).

Severity: CRITICAL (missing / inactive listing, market id, quote / collateral, multiplier, tick, lot, min notional,
fee drift) -> :func:`ensure_consistent` raises :class:`RegistrySyncError` and the process must refuse to start;
WARN (a value the venue does not publish) -> reported only.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterable, Mapping

from trader_core.dec import D, ONE, TWO, dstr
from trader_core.models import AssetClass, CanonicalInstrument, VenueId, VenueInstrument
from trader_core.registry import InstrumentRegistry, hl_steps

PPM_PER_BPS = Decimal(100)
HL_BASE_MAKER_BPS = Decimal("1.5")
HL_BASE_TAKER_BPS = Decimal("4.5")
HL_GROWTH_FACTOR = Decimal("0.1")
LIGHTER_QUOTE = "USDC"           # Lighter docs core-concepts: min_quote_amount is in USDC; collateral USDC
HL_MIN_NOTIONAL_FALLBACK = Decimal(10)     # TODO: VERIFY_FROM_DOCS — not published by HL REST / docs pages
CONFIG_SCHEMA = 1


class RegistrySyncError(RuntimeError):
    """Critical spec drift between the configured registry and the venue REST: refuse to start."""


class Severity(StrEnum):
    CRITICAL = "CRITICAL"
    WARN = "WARN"


@dataclass(frozen=True)
class LiveSpec:
    venue: VenueId
    native_symbol: str
    active: bool
    quote_currency: str
    multiplier: Decimal
    tick_size: Decimal
    lot_size: Decimal
    min_notional: Decimal | None             # None = venue does not publish one
    market_id: int | None
    fee_class: str
    maker_bps: Decimal | None = None         # None = not derivable from REST
    taker_bps: Decimal | None = None
    extra: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class SyncFinding:
    severity: Severity
    canonical_symbol: str
    venue: VenueId
    field: str
    configured: str | None
    live: str | None
    note: str = ""


@dataclass(frozen=True)
class SyncReport:
    fetched_ms: int
    findings: tuple[SyncFinding, ...]
    checked: tuple[tuple[str, VenueId], ...] = field(default_factory=tuple)

    @property
    def critical(self) -> tuple[SyncFinding, ...]:
        return tuple(f for f in self.findings if f.severity is Severity.CRITICAL)

    @property
    def ok(self) -> bool:
        return not self.critical


# ------------------------------------------------------------------------------------------------ parsers (pure)
def parse_arcus_specs(markets_body: Mapping[str, Any]) -> dict[str, LiveSpec]:
    out: dict[str, LiveSpec] = {}
    for m in markets_body.get("markets") or []:
        if m.get("type") not in (None, "PERPETUAL"):
            continue
        name = str(m["marketDisplayName"])
        cat = str(m.get("category") or "")
        mk, tk = m.get("effectiveMakerFeePpm"), m.get("effectiveTakerFeePpm")
        tiers = m.get("tickTiers") or []
        quote_asset = m.get("quoteAsset")
        quote = quote_asset.strip() if isinstance(quote_asset, str) else ""
        extra = [("category", cat), ("minOrderSize", str(m.get("minOrderSize"))),
                 ("tickTiers", json.dumps([{k: str(v) for k, v in t.items()} for t in tiers]))]
        if m.get("type") == "PERPETUAL":
            extra.append(("contract_type", "perpetual"))
        if quote:
            extra.append(("quote_asset", quote))
        out[name] = LiveSpec(
            venue=VenueId.ARCUS, native_symbol=name, active=m.get("status") == "ONLINE",
            quote_currency=quote, multiplier=ONE, tick_size=D(m["tickSize"]),
            lot_size=D(m["stepSize"]), min_notional=D(m["minOrderNotional"]), market_id=int(m["marketId"]),
            fee_class="crypto" if cat == "CRYPTO" else "equity",
            maker_bps=None if mk is None else D(mk) / PPM_PER_BPS,
            taker_bps=None if tk is None else D(tk) / PPM_PER_BPS,
            extra=tuple(extra))
    return out


def hip3_fee_scale(deployer_fee_scale: Decimal, growth_mode: bool) -> Decimal:
    s = deployer_fee_scale
    scale = s + ONE if s < ONE else TWO * s
    return scale * (HL_GROWTH_FACTOR if growth_mode else ONE)


def parse_hl_specs(meta_bodies: Mapping[str, Any], spot_meta: Mapping[str, Any] | None) -> dict[str, LiveSpec]:
    tokens = {int(t["index"]): str(t["name"]) for t in (spot_meta or {}).get("tokens") or []
              if isinstance(t, dict) and "index" in t and "name" in t}
    out: dict[str, LiveSpec] = {}
    for dex, body in meta_bodies.items():
        meta = body[0]
        coll = meta.get("collateralToken")
        quote = tokens.get(int(coll), f"token#{coll}") if coll is not None else "USDC"
        for a in meta.get("universe") or []:
            coin = str(a["name"])
            szd = int(a["szDecimals"])
            tick, lot = hl_steps(szd)
            if dex:
                dfs = a.get("deployerFeeScale")
                scale = hip3_fee_scale(D(dfs), str(a.get("growthMode", "")).lower() == "enabled") \
                    if dfs is not None else None
            else:
                scale = ONE
            extra = [("dex", dex), ("szDecimals", str(szd)), ("collateralToken", str(coll))]
            if coll is not None and int(coll) in tokens:
                extra.append(("settlement_currency", tokens[int(coll)]))
                extra.append(("contract_type", "perpetual"))
            out[coin] = LiveSpec(
                venue=VenueId.HYPERLIQUID, native_symbol=coin, active=not bool(a.get("isDelisted")),
                quote_currency=quote, multiplier=ONE, tick_size=tick, lot_size=lot, min_notional=None, market_id=None,
                fee_class=dex if dex else "core",
                maker_bps=None if scale is None else HL_BASE_MAKER_BPS * scale,
                taker_bps=None if scale is None else HL_BASE_TAKER_BPS * scale,
                extra=tuple(extra))
    return out


def parse_lighter_specs(obd_body: Mapping[str, Any]) -> dict[str, LiveSpec]:
    out: dict[str, LiveSpec] = {}
    for m in obd_body.get("order_book_details") or []:
        if m.get("market_type") != "perp":
            continue
        sym = str(m["symbol"]).upper()
        out[sym] = LiveSpec(
            venue=VenueId.LIGHTER, native_symbol=sym, active=m.get("status") == "active" and not m.get("is_frozen"),
            quote_currency=LIGHTER_QUOTE, multiplier=D(str(m.get("multiplier", "1"))),
            tick_size=ONE.scaleb(-int(m["price_decimals"])), lot_size=ONE.scaleb(-int(m["size_decimals"])),
            min_notional=D(str(m["min_quote_amount"])), market_id=int(m["market_id"]), fee_class="default",
            extra=(("min_base_amount", str(m.get("min_base_amount"))), ("maker_fee_raw", str(m.get("maker_fee"))),
                   ("taker_fee_raw", str(m.get("taker_fee")))))
    return out


def parse_all(arcus_markets: Any, hl_meta: Mapping[str, Any], hl_spot_meta: Any,
              lighter_obd: Any) -> dict[VenueId, dict[str, LiveSpec]]:
    return {VenueId.ARCUS: parse_arcus_specs(arcus_markets), VenueId.HYPERLIQUID: parse_hl_specs(hl_meta, hl_spot_meta),
            VenueId.LIGHTER: parse_lighter_specs(lighter_obd)}


# ------------------------------------------------------------------------------------------------ comparison (pure)
def _s(v: Any) -> str | None:
    if v is None:
        return None
    return dstr(v.normalize()) if isinstance(v, Decimal) else str(v)


def compare(registry: InstrumentRegistry, live: Mapping[VenueId, Mapping[str, LiveSpec]], fetched_ms: int,
            symbols: Iterable[str] | None = None) -> SyncReport:
    """Compare every configured listing with the live spec. Decimal equality is numeric (``0.010 == 0.01``)."""
    findings: list[SyncFinding] = []
    checked: list[tuple[str, VenueId]] = []
    for sym in (tuple(symbols) if symbols is not None else registry.symbols()):
        inst = registry.get(sym)
        for lst in inst.listings:
            checked.append((sym, lst.venue))
            spec = live.get(lst.venue, {}).get(lst.native_symbol)

            def add(sev: Severity, fld: str, conf: Any, liv: Any, note: str = "") -> None:
                findings.append(SyncFinding(sev, sym, lst.venue, fld, _s(conf), _s(liv), note))

            if spec is None:
                add(Severity.CRITICAL, "listing", lst.native_symbol, None, "not found in venue REST")
                continue
            if not spec.active:
                add(Severity.CRITICAL, "status", "active", "inactive", "listing not active / frozen / delisted")
            if lst.market_id is not None and spec.market_id is not None and lst.market_id != spec.market_id:
                add(Severity.CRITICAL, "market_id", lst.market_id, spec.market_id)
            if lst.quote_currency.upper() != spec.quote_currency.upper():
                add(Severity.CRITICAL, "quote_currency", lst.quote_currency, spec.quote_currency)
            if lst.multiplier != spec.multiplier:
                add(Severity.CRITICAL, "multiplier", lst.multiplier, spec.multiplier)
            if lst.tick_size != spec.tick_size:
                add(Severity.CRITICAL, "tick_size", lst.tick_size, spec.tick_size)
            if lst.lot_size != spec.lot_size:
                add(Severity.CRITICAL, "lot_size", lst.lot_size, spec.lot_size)
            if spec.min_notional is None:
                add(Severity.WARN, "min_notional", lst.min_notional, None, "venue publishes no minimum (not compared)")
            elif lst.min_notional != spec.min_notional:
                add(Severity.CRITICAL, "min_notional", lst.min_notional, spec.min_notional)
            if lst.fee_class != spec.fee_class:
                add(Severity.CRITICAL, "fee_class", lst.fee_class, spec.fee_class)
            elif spec.maker_bps is not None and spec.taker_bps is not None:
                tier = registry.fee_tier(lst.venue, sym)
                if tier.maker_bps != spec.maker_bps or tier.taker_bps != spec.taker_bps:
                    add(Severity.CRITICAL, "fees_bps", f"{tier.maker_bps}/{tier.taker_bps}",
                        f"{spec.maker_bps.normalize()}/{spec.taker_bps.normalize()}")
    return SyncReport(fetched_ms, tuple(findings), tuple(checked))


def ensure_consistent(report: SyncReport) -> SyncReport:
    """Fail fast: raise :class:`RegistrySyncError` listing every CRITICAL finding."""
    if not report.ok:
        lines = [f"{f.canonical_symbol}/{f.venue.name}.{f.field}: configured={f.configured} live={f.live} {f.note}"
                 for f in report.critical]
        raise RegistrySyncError("registry spec mismatch vs live REST — refusing to start:\n  " + "\n  ".join(lines))
    return report


# ------------------------------------------------------------------------------------------------ config file
@dataclass(frozen=True)
class UniverseEntry:
    canonical_symbol: str
    asset_class: AssetClass
    natives: tuple[tuple[VenueId, str], ...]


def build_config(universe: Iterable[UniverseEntry], live: Mapping[VenueId, Mapping[str, LiveSpec]], fetched_ms: int,
                 source: str) -> dict[str, Any]:
    """Config document (JSON-serialisable, every number a string) built from LIVE specs only."""
    instruments = []
    for u in universe:
        listings = []
        for venue, native in u.natives:
            spec = live.get(venue, {}).get(native)
            if spec is None:
                raise RegistrySyncError(f"{u.canonical_symbol}: {venue.name} {native} not found in live REST")
            mn = spec.min_notional if spec.min_notional is not None else HL_MIN_NOTIONAL_FALLBACK
            listings.append({"venue": venue.value, "native_symbol": native, "quote_currency": spec.quote_currency,
                             "multiplier": _s(spec.multiplier), "tick_size": _s(spec.tick_size),
                             "lot_size": _s(spec.lot_size), "min_notional": _s(mn),
                             "min_notional_source": "rest" if spec.min_notional is not None else
                             "fallback $10 (TODO: VERIFY_FROM_DOCS — HL publishes no minimum)",
                             "market_id": spec.market_id, "fee_class": spec.fee_class})
        instruments.append({"canonical_symbol": u.canonical_symbol, "asset_class": u.asset_class.value,
                            "listings": listings})
    return {"schema": CONFIG_SCHEMA, "fetched_ms": fetched_ms, "source": source, "instruments": instruments}


def registry_from_config(doc: Mapping[str, Any], lighter_tier: str = "standard",
                         symbols: Iterable[str] | None = None) -> InstrumentRegistry:
    if doc.get("schema") != CONFIG_SCHEMA:
        raise RegistrySyncError(f"unsupported instrument config schema {doc.get('schema')!r}")
    want = None if symbols is None else {s.upper() for s in symbols}
    reg = InstrumentRegistry(lighter_tier)
    seen = set()
    for inst in doc["instruments"]:
        sym = str(inst["canonical_symbol"]).upper()
        if want is not None and sym not in want:
            continue
        seen.add(sym)
        listings = tuple(VenueInstrument(
            VenueId(x["venue"]), str(x["native_symbol"]), str(x["quote_currency"]), D(x["multiplier"]),
            D(x["tick_size"]), D(x["lot_size"]), D(x["min_notional"]), market_id=x.get("market_id"),
            fee_class=str(x["fee_class"])) for x in inst["listings"])
        reg.register(CanonicalInstrument(sym, AssetClass(inst["asset_class"]), listings))
    if want is not None and want - seen:
        raise RegistrySyncError(f"symbols not in instrument config: {sorted(want - seen)}")
    return reg


def load_config(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text())


__all__ = ["CONFIG_SCHEMA", "LiveSpec", "RegistrySyncError", "Severity", "SyncFinding", "SyncReport", "UniverseEntry",
           "build_config", "compare", "ensure_consistent", "hip3_fee_scale", "load_config", "parse_all",
           "parse_arcus_specs", "parse_hl_specs", "parse_lighter_specs", "registry_from_config"]
