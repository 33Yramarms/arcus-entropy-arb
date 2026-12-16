"""Phase 13 canonical instrument registry and dual-venue hedge compatibility.

Pure and offline. Rows start from a Phase 12 audit snapshot. A field that is ``UNKNOWN`` there is filled
only from a matching ``config/instruments.json`` listing when that file states the value explicitly.
``min_notional`` is copied only when ``min_notional_source`` is ``rest``. The config's multiplier of 1 is
not copied: Arcus and Entropy do not publish a multiplier, and that 1 is a registry default. Settlement
currency is never copied from quote currency.

Hedge candidates are same-underlying listing pairs on Arcus×Lighter, Arcus×Entropy and Entropy×Lighter.
Each pair is emitted in both directions. Untradable books and spot-versus-perp pairs are ``INCOMPATIBLE``.
Unknown contract type, quote or settlement keeps a tradable same-type pair at ``WATCH_ONLY``.
An Entropy row whose settlement currency was resolved stays a perpetual. A verified Arcus USD-quoted
perpetual may pass the settlement check against a verified Entropy USDC-settled perpetual of the same
asset class; that pair records ``quote_parity_note`` ``USD_USDC_PARITY``. Lighter is not part of that rule.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

UNKNOWN = "UNKNOWN"
ELIGIBLE = "ELIGIBLE"
WATCH_ONLY = "WATCH_ONLY"
INCOMPATIBLE = "INCOMPATIBLE"
USD_USDC_PARITY = "USD_USDC_PARITY"

REGISTRY_FIELDS = (
    "canonical_asset_id", "exchange", "exchange_symbol", "underlying", "asset_class", "contract_type",
    "quote_currency", "settlement_currency", "contract_multiplier", "tick_size", "lot_size", "min_notional",
    "funding_interval", "trading_status", "metadata_source", "last_updated",
)
PAIR_KEYS = (
    ("arcus", "lighter", "arcus_lighter", "Arcus x Lighter"),
    ("entropy", "lighter", "entropy_lighter", "Entropy x Lighter"),
    ("arcus", "entropy", "arcus_entropy", "Arcus x Entropy"),
)
# Printed in the order the phase asks for.
PRINT_ORDER = ("arcus_lighter", "arcus_entropy", "entropy_lighter")

_CONFIG_CLASS = {"crypto": "crypto", "us_equity_etf": "equity", "equity": "equity", "index": "index", "other": "other"}
_TRADABLE = {"online", "active"}
_UNTRADABLE = {
    "offline", "post_only", "delisted", "inactive", "reduce_only", "frozen", "hidden",
    "waiting-for-settlement", "in-settlement", "settled",
}
_SPOT = "spot"

POLICY = (
    "Phase 12 values are kept. instruments.json fills a field only when the audit value is UNKNOWN.",
    "min_notional is copied only when min_notional_source is rest. Fallback amounts are not copied.",
    "contract_multiplier is not copied from instruments.json.",
    "settlement_currency is not copied from quote_currency.",
    "Hyperliquid core listings (fee_class core) are not applied to Entropy rows.",
    "asset_class us_equity_etf from the config maps to equity, the Phase 12 vocabulary.",
    "A missing contract type, quote or settlement is WATCH_ONLY. A non-tradable status or a spot/perp mix is INCOMPATIBLE.",
    "Entropy with a resolved settlement currency and no contract type is a perpetual.",
    "Arcus quote USD and Entropy settlement USDC pass the currency check when both are the same asset class and both are perpetual. The pair records USD_USDC_PARITY. Lighter is excluded.",
    "Both directions are emitted. Structural eligibility is the same for Long A/Short B and Short A/Long B.",
)


@dataclass(frozen=True)
class ConfigListing:
    canonical_symbol: str
    asset_class: str | None
    quote_currency: str | None
    tick_size: str | None
    lot_size: str | None
    min_notional: str | None
    min_notional_source: str


def _text(value: Any) -> str:
    if value is None or value == "":
        return UNKNOWN
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return UNKNOWN
    text = str(value).strip()
    return text or UNKNOWN


def _optional_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text == UNKNOWN:
        return None
    return text


def _config_venue(listing: Mapping[str, Any]) -> str | None:
    venue = listing.get("venue")
    native = listing.get("native_symbol")
    if not isinstance(native, str) or not native.strip():
        return None
    fee = listing.get("fee_class")
    if venue == "arcus":
        return "arcus"
    if venue == "lighter":
        return "lighter"
    if venue == "hyperliquid" and (fee == "io" or native.strip().startswith("io:")):
        return "entropy"
    return None


def index_config(doc: Mapping[str, Any]) -> dict[tuple[str, str], ConfigListing]:
    """Match key is ``(arcus|entropy|lighter, native symbol)``. Hyperliquid core is omitted."""
    out: dict[tuple[str, str], ConfigListing] = {}
    for inst in doc.get("instruments") or []:
        if not isinstance(inst, Mapping):
            continue
        canonical = _optional_text(inst.get("canonical_symbol"))
        if canonical is None:
            continue
        canonical = canonical.upper()
        asset = _CONFIG_CLASS.get(str(inst.get("asset_class") or "").strip())
        for listing in inst.get("listings") or []:
            if not isinstance(listing, Mapping):
                continue
            venue = _config_venue(listing)
            native = listing.get("native_symbol")
            if venue is None or not isinstance(native, str):
                continue
            source = listing.get("min_notional_source")
            source_text = source.strip() if isinstance(source, str) else ""
            notional = _optional_text(listing.get("min_notional")) if source_text == "rest" else None
            out[(venue, native.strip())] = ConfigListing(
                canonical, asset, _optional_text(listing.get("quote_currency")),
                _optional_text(listing.get("tick_size")), _optional_text(listing.get("lot_size")),
                notional, source_text)
    return out


def _blank_row() -> dict[str, str]:
    return {key: UNKNOWN for key in REGISTRY_FIELDS}


def enrich_market(market: Mapping[str, Any], config: Mapping[tuple[str, str], ConfigListing],
                  last_updated: str) -> tuple[dict[str, str], tuple[str, ...], str | None]:
    """Return ``(row, filled_fields, skipped_min_notional_note)``."""
    row = _blank_row()
    for key in ("exchange", "exchange_symbol", "underlying", "asset_class", "contract_type", "quote_currency",
                "settlement_currency", "contract_multiplier", "tick_size", "lot_size", "min_notional",
                "funding_interval", "trading_status"):
        row[key] = _text(market.get(key))
    stamp = _text(market.get("fetched_at_utc"))
    row["last_updated"] = stamp if stamp != UNKNOWN else last_updated
    if row["underlying"] != UNKNOWN:
        row["canonical_asset_id"] = row["underlying"]
    filled: list[str] = []
    note = None
    hit = config.get((row["exchange"], row["exchange_symbol"]))
    if hit is not None:
        if row["underlying"] in (UNKNOWN, hit.canonical_symbol):
            if row["canonical_asset_id"] == UNKNOWN:
                row["canonical_asset_id"] = hit.canonical_symbol
                filled.append("canonical_asset_id")
        if row["asset_class"] == UNKNOWN and hit.asset_class:
            row["asset_class"] = hit.asset_class
            filled.append("asset_class")
        for key, value in (("quote_currency", hit.quote_currency), ("tick_size", hit.tick_size),
                           ("lot_size", hit.lot_size)):
            if row[key] == UNKNOWN and value:
                row[key] = value
                filled.append(key)
        if row["min_notional"] == UNKNOWN:
            if hit.min_notional:
                row["min_notional"] = hit.min_notional
                filled.append("min_notional")
            elif hit.min_notional_source and hit.min_notional_source != "rest":
                note = (f"skipped instruments.json min_notional for {row['exchange']} {row['exchange_symbol']} "
                        f"(source is not rest)")
    if row["exchange"] == "entropy" and row["contract_type"] == UNKNOWN and row["settlement_currency"] != UNKNOWN:
        row["contract_type"] = "perpetual"
    row["metadata_source"] = "phase12_audit+instruments.json" if filled else "phase12_audit"
    return {key: row[key] for key in REGISTRY_FIELDS}, tuple(filled), note


def _status_reasons(row: Mapping[str, str]) -> tuple[list[str], list[str]]:
    status = row["trading_status"]
    label = status.casefold()
    who = f"{row['exchange']} {row['exchange_symbol']}"
    if label in _TRADABLE:
        return [], []
    if status == UNKNOWN or label == "unknown":
        return [], [f"trading status unknown: {who}"]
    if label in _UNTRADABLE:
        return [f"non-tradable status: {who} is {status}"], []
    return [f"non-tradable status: {who} is {status}"], []


def _type_reasons(a: Mapping[str, str], b: Mapping[str, str]) -> tuple[list[str], list[str]]:
    left, right = a["contract_type"], b["contract_type"]
    left_l, right_l = left.casefold(), right.casefold()
    blocks: list[str] = []
    watches: list[str] = []
    if left_l == _SPOT or right_l == _SPOT:
        blocks.append(
            "spot market cannot be paired with a different contract for same-underlying perpetual arbitrage: "
            f"{a['exchange']} {a['exchange_symbol']} ({left}) vs {b['exchange']} {b['exchange_symbol']} ({right})")
        return blocks, watches
    if left == UNKNOWN or right == UNKNOWN:
        if left == UNKNOWN:
            watches.append(f"contract type unknown: {a['exchange']} {a['exchange_symbol']}")
        if right == UNKNOWN:
            watches.append(f"contract type unknown: {b['exchange']} {b['exchange_symbol']}")
        return blocks, watches
    if left_l != right_l:
        blocks.append(f"contract type mismatch: {left} vs {right}")
    return blocks, watches


def _currency_reasons(row: Mapping[str, str], field: str, code: str) -> list[str]:
    if row[field] == UNKNOWN:
        return [f"{code}: {row['exchange']} {row['exchange_symbol']}"]
    return []


def _is_perpetual(row: Mapping[str, str]) -> bool:
    return row["contract_type"].casefold() == "perpetual"


def _quote_parity(a: Mapping[str, str], b: Mapping[str, str]) -> tuple[Mapping[str, str], Mapping[str, str]] | None:
    """Arcus USD quote with Entropy USDC settlement, same class, both perpetuals. Lighter never qualifies."""
    if a["exchange"] == "arcus" and b["exchange"] == "entropy":
        arcus, entropy = a, b
    elif a["exchange"] == "entropy" and b["exchange"] == "arcus":
        arcus, entropy = b, a
    else:
        return None
    if not _is_perpetual(arcus) or not _is_perpetual(entropy):
        return None
    if arcus["asset_class"] == UNKNOWN or arcus["asset_class"] != entropy["asset_class"]:
        return None
    if arcus["quote_currency"].casefold() != "usd" or entropy["settlement_currency"].casefold() != "usdc":
        return None
    return arcus, entropy


def _class_reasons(a: Mapping[str, str], b: Mapping[str, str]) -> list[str]:
    if a["asset_class"] != UNKNOWN and b["asset_class"] != UNKNOWN and a["asset_class"] != b["asset_class"]:
        return [f"asset class mismatch: {a['asset_class']} vs {b['asset_class']}"]
    return []


def _codes(reasons: list[str]) -> list[str]:
    codes = []
    for reason in reasons:
        if reason.startswith("non-tradable status"):
            codes.append("non_tradable_status")
        elif reason.startswith("trading status unknown"):
            codes.append("trading_status_unknown")
        elif reason.startswith("spot market cannot"):
            codes.append("spot_perp_isolated")
        elif reason.startswith("contract type mismatch"):
            codes.append("contract_type_mismatch")
        elif reason.startswith("contract type unknown"):
            codes.append("contract_type_unknown")
        elif reason.startswith("settlement currency unknown"):
            codes.append("settlement_currency_unknown")
        elif reason.startswith("quote currency unknown"):
            codes.append("quote_currency_unknown")
        elif reason.startswith("asset class mismatch"):
            codes.append("asset_class_mismatch")
        else:
            codes.append("other")
    return codes


def evaluate_pair(a: Mapping[str, str], b: Mapping[str, str]) -> dict[str, Any]:
    """Eligibility for one listing pair. Both directions share this structural result."""
    blocks, watches = _status_reasons(a)
    more_blocks, more_watches = _status_reasons(b)
    blocks.extend(more_blocks)
    watches.extend(more_watches)
    type_blocks, type_watches = _type_reasons(a, b)
    blocks.extend(type_blocks)
    watches.extend(type_watches)
    parity = _quote_parity(a, b)
    for row, field, label in (
            (a, "settlement_currency", "settlement currency unknown"),
            (b, "settlement_currency", "settlement currency unknown"),
            (a, "quote_currency", "quote currency unknown"),
            (b, "quote_currency", "quote currency unknown")):
        if parity is not None and row["exchange"] == "arcus" and field == "settlement_currency":
            continue
        if parity is not None and row["exchange"] == "entropy" and field == "quote_currency":
            continue
        watches.extend(_currency_reasons(row, field, label))
    blocks.extend(_class_reasons(a, b))
    reasons = blocks + watches
    if blocks:
        eligibility = INCOMPATIBLE
    elif watches:
        eligibility = WATCH_ONLY
    else:
        eligibility = ELIGIBLE
    return {
        "eligibility": eligibility, "reasons": reasons, "reason_codes": _codes(reasons),
        "quote_parity_note": USD_USDC_PARITY if parity is not None else None,
    }


def _leg(row: Mapping[str, str]) -> dict[str, str]:
    return {"exchange": row["exchange"], "exchange_symbol": row["exchange_symbol"],
            "canonical_asset_id": row["canonical_asset_id"], "contract_type": row["contract_type"],
            "trading_status": row["trading_status"], "quote_currency": row["quote_currency"],
            "settlement_currency": row["settlement_currency"], "asset_class": row["asset_class"]}


def build_hedge_pairs(rows: list[Mapping[str, str]]) -> dict[str, Any]:
    by: dict[str, dict[str, list[Mapping[str, str]]]] = {"arcus": {}, "entropy": {}, "lighter": {}}
    for row in rows:
        if row["exchange"] not in by or row["underlying"] == UNKNOWN:
            continue
        by[row["exchange"]].setdefault(row["underlying"], []).append(row)
    groups: dict[str, Any] = {}
    for left, right, key, _label in PAIR_KEYS:
        commons = sorted(set(by[left]) & set(by[right]))
        pairs = []
        counts = {ELIGIBLE: 0, WATCH_ONLY: 0, INCOMPATIBLE: 0}
        reason_counts: dict[str, int] = {}
        eligible_underlyings: list[str] = []
        for underlying in commons:
            for a in sorted(by[left][underlying], key=lambda item: item["exchange_symbol"]):
                for b in sorted(by[right][underlying], key=lambda item: item["exchange_symbol"]):
                    decision = evaluate_pair(a, b)
                    counts[decision["eligibility"]] += 1
                    for code in dict.fromkeys(decision["reason_codes"]):
                        reason_counts[code] = reason_counts.get(code, 0) + 1
                    if decision["eligibility"] == ELIGIBLE and underlying not in eligible_underlyings:
                        eligible_underlyings.append(underlying)
                    directions = []
                    for name, long_row, short_row in (
                            (f"long_{left}_short_{right}", a, b), (f"short_{left}_long_{right}", b, a)):
                        directions.append({
                            "direction": name,
                            "long_exchange": long_row["exchange"], "long_symbol": long_row["exchange_symbol"],
                            "short_exchange": short_row["exchange"], "short_symbol": short_row["exchange_symbol"],
                            "eligibility": decision["eligibility"], "reasons": list(decision["reasons"]),
                            "reason_codes": list(decision["reason_codes"]),
                        })
                    pairs.append({
                        "underlying": underlying,
                        "canonical_asset_id": a["canonical_asset_id"],
                        "a": _leg(a), "b": _leg(b), "directions": directions,
                        "eligibility": decision["eligibility"], "reasons": list(decision["reasons"]),
                        "reason_codes": list(decision["reason_codes"]),
                        "quote_parity_note": decision["quote_parity_note"],
                    })
        groups[key] = {
            "underlying_intersections": len(commons),
            "listing_pairs": len(pairs),
            "eligible": counts[ELIGIBLE],
            "watch_only": counts[WATCH_ONLY],
            "incompatible": counts[INCOMPATIBLE],
            "reason_counts": dict(sorted(reason_counts.items(), key=lambda item: (-item[1], item[0]))),
            "eligible_underlyings": eligible_underlyings,
            "pairs": pairs,
        }
    return groups


def build_canonical_universe(audit: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(audit, Mapping) or not isinstance(audit.get("markets"), list):
        raise ValueError("phase 12 audit has no markets list")
    last_updated = _text(audit.get("fetched_at_utc"))
    indexed = index_config(config)
    instruments: list[dict[str, str]] = []
    fill_counts: dict[str, int] = {}
    skipped: list[str] = []
    for market in audit["markets"]:
        if not isinstance(market, Mapping):
            raise ValueError("phase 12 markets entry is not an object")
        row, filled, note = enrich_market(market, indexed, last_updated)
        instruments.append(row)
        for field in filled:
            fill_counts[field] = fill_counts.get(field, 0) + 1
        if note:
            skipped.append(note)
    instruments.sort(key=lambda row: (row["canonical_asset_id"], row["exchange"], row["exchange_symbol"]))
    return {
        "schema": 1,
        "last_updated": last_updated,
        "read_only": True,
        "policy": list(POLICY),
        "fill_counts": dict(sorted(fill_counts.items())),
        "skipped_min_notional": skipped,
        "instruments": instruments,
        "hedge_pairs": build_hedge_pairs(instruments),
    }


def render_text(report: Mapping[str, Any]) -> str:
    lines = [f"phase13 canonical universe  last_updated={report['last_updated']}",
             f"instruments: {len(report['instruments'])}"]
    fills = report["fill_counts"]
    fill_text = ", ".join(f"{key}={fills[key]}" for key in sorted(fills)) or "(none)"
    lines.append(f"instruments.json fills: {fill_text}")
    lines.append(f"skipped non-rest min_notional: {len(report['skipped_min_notional'])}")
    lines.append("")
    pairs = report["hedge_pairs"]
    for key in PRINT_ORDER:
        group = pairs[key]
        label = next(item[3] for item in PAIR_KEYS if item[2] == key)
        lines.append(label)
        lines.append(f"  underlying intersections: {group['underlying_intersections']}")
        lines.append(f"  listing pairs: {group['listing_pairs']}")
        lines.append(f"  ELIGIBLE: {group['eligible']}")
        lines.append(f"  WATCH_ONLY: {group['watch_only']}")
        lines.append(f"  INCOMPATIBLE: {group['incompatible']}")
        if group["reason_counts"]:
            reasons = " ".join(f"{code}={group['reason_counts'][code]}" for code in group["reason_counts"])
            lines.append(f"  reasons: {reasons}")
        else:
            lines.append("  reasons: (none)")
        names = ", ".join(group["eligible_underlyings"]) if group["eligible_underlyings"] else "(none)"
        lines.append(f"  ELIGIBLE underlyings: {names}")
        lines.append("")
    return "\n".join(lines)
