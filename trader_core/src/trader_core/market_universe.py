"""Pure parsers for the Phase 12 read-only market-universe audit.

Payloads are the public bodies already fetched by ``live_transport.fetch_market_universe_bodies``:
Arcus ``GET /v1/markets``, Entropy on Hyperliquid ``metaAndAssetCtxs`` for dex ``io`` plus ``spotMeta``
and ``perpDexs``, and Lighter ``GET /api/v1/orderBookDetails`` (perps and spot, no filter).

A field the payload does not carry is the string ``UNKNOWN``. Missing multipliers, minimum notionals and
leverages are not filled with 0 or 1. Numeric text is ``Decimal``-formatted, never a binary float.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping

from trader_core.dec import D, ONE, dstr
from trader_core.registry import hl_steps

UNKNOWN = "UNKNOWN"
MARKET_FIELDS = (
    "exchange", "exchange_symbol", "underlying", "asset_class", "contract_type", "settlement_currency",
    "quote_currency", "contract_multiplier", "tick_size", "lot_size", "min_notional", "max_leverage",
    "funding_interval", "trading_status", "source_url", "fetched_at_utc",
)
# Arcus MarketCategory (docs get-markets): FOREX and COMMODITIES are not crypto / equity / index.
_ASSET = {"CRYPTO": "crypto", "EQUITIES": "equity", "INDICES": "index", "FOREX": "other", "COMMODITIES": "other"}
_CONTRACT = {"PERPETUAL": "perpetual", "PERP": "perpetual", "FUTURE": "futures", "FUTURES": "futures",
             "RWA": "rwa", "CFD": "cfd"}
_TRADABLE = {"arcus": "ONLINE", "entropy": "active", "lighter": "active"}
_EXCHANGES = ("arcus", "entropy", "lighter")
# Lighter min_initial_margin_fraction is an integer in 1/10_000 (phase0_probe.lighter).
_LIGHTER_MARGIN_UNIT = Decimal(10_000)
_ASSET_KEYS = ("category", "asset_class", "assetClass")
_CLASS_KEYS_LIGHTER = ("category", "asset_class", "assetClass")

ASSUMPTIONS = (
    "Missing payload fields are the string UNKNOWN. A missing multiplier, minimum notional or leverage is not filled with 0 or 1.",
    "Arcus asset_class comes from category: CRYPTO, EQUITIES, INDICES, FOREX, COMMODITIES. FOREX and COMMODITIES map to other. Any other category string stays UNKNOWN and is counted in unmapped_categories.",
    "us_equity_related counts asset_class equity and index only. A venue that does not publish a category contributes 0; the gap is in unknown_counts and field_gaps.",
    "Arcus contract_type comes from type (PERPETUAL -> perpetual) and quote_currency comes from quoteAsset. Lighter contract_type comes from market_type (perp -> perpetual). Values outside perpetual/futures/rwa/cfd, including spot, stay UNKNOWN and are counted in unmapped_market_types.",
    "Entropy asset_class stays UNKNOWN: meta rows do not carry a category, and dex io does not invent one. Entropy contract_type is perpetual only when meta.collateralToken resolves to a spotMeta token name and the row itself has no type. An unresolved collateral leaves contract_type UNKNOWN.",
    "Arcus max_leverage is 1/initialMarginFraction when that field is present and positive. Lighter max_leverage is 10000/min_initial_margin_fraction when that integral field is present and positive. Entropy uses maxLeverage when present. A zero or missing source stays UNKNOWN.",
    "Entropy tick_size and lot_size come from szDecimals via hl_steps. Lighter tick and lot are 10^(-price_decimals) and 10^(-size_decimals) when those keys are present.",
    "Arcus lot_size is stepSize and min_notional is minOrderNotional. Lighter min_notional is min_quote_amount. Entropy does not publish a minimum notional on this payload, so min_notional is UNKNOWN.",
    "Arcus quote_currency is quoteAsset. Its settlement currency is not on the market row, so settlement_currency stays UNKNOWN. Entropy settlement_currency is the spotMeta token name for meta.collateralToken. Entropy quote_currency stays UNKNOWN unless the row names a quote. Lighter base_asset_id and quote_asset_id are numeric ids, not currency codes, so both currency fields stay UNKNOWN unless a currency-name field is present.",
    "contract_multiplier is copied only from multiplier, contractMultiplier or contract_multiplier. quote_multiplier is not a contract multiplier. Absent means UNKNOWN.",
    "funding_interval is UNKNOWN unless the row has fundingIntervalHours (rendered as <n>h) or fundingInterval. A funding rate is not an interval.",
    "Omitted isDelisted, is_frozen, market_config.hidden and market_config.force_reduce_only follow the existing parsers: omission means not set. An explicit true sets trading_status to delisted, frozen, hidden or reduce_only.",
    "paused_or_untradable counts every row whose trading_status is not Arcus ONLINE or Entropy/Lighter active. UNKNOWN status is counted as status_unknown and is not treated as paused. Arcus POST_ONLY is untradable in that total; the status count still lists it on its own.",
    "Overlaps are exact uppercase underlyings. UNKNOWN underlyings are excluded. A listing counts even when it is not tradable.",
    "Lighter spot_order_book_details rows are included. A missing order_book_details or spot_order_book_details key is an error and is not skipped.",
)


@dataclass(frozen=True)
class VenuePayload:
    source_url: str
    body: Any
    error: str | None = None


@dataclass(frozen=True)
class ParsedVenue:
    rows: tuple[dict[str, str], ...]
    errors: tuple[str, ...]
    unmapped_market_types: tuple[tuple[str, int], ...]
    unmapped_categories: tuple[tuple[str, int], ...]


def _empty() -> ParsedVenue:
    return ParsedVenue((), (), (), ())


def _counts(raw: dict[str, int]) -> tuple[tuple[str, int], ...]:
    return tuple(sorted(raw.items()))


def _bump(counts: dict[str, int], key: str) -> None:
    counts[key] = counts.get(key, 0) + 1


def _integral(value: Any) -> int | None:
    if isinstance(value, bool) or value is None or value == "":
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        integral = value.to_integral_value()
        return int(integral) if value == integral else None
    if isinstance(value, str):
        try:
            parsed = D(value.strip())
        except (TypeError, ValueError):
            return None
        integral = parsed.to_integral_value()
        return int(integral) if parsed == integral else None
    return None


def _num(value: Any) -> str:
    if isinstance(value, bool) or value is None or value == "":
        return UNKNOWN
    try:
        if isinstance(value, Decimal):
            parsed = value
        elif isinstance(value, int):
            parsed = Decimal(value)
        elif isinstance(value, str):
            parsed = D(value.strip())
        else:
            return UNKNOWN
    except (TypeError, ValueError):
        return UNKNOWN
    if not parsed.is_finite():
        return UNKNOWN
    return dstr(parsed) or UNKNOWN


def _flag(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "false"):
            return lowered == "true"
        return None
    if isinstance(value, int) and value in (0, 1):
        return value == 1
    return None


def _tri(row: Mapping[str, Any], key: str) -> str:
    """``absent`` / ``true`` / ``false`` / ``unreadable`` for a boolean-like payload flag."""
    if key not in row or row[key] is None:
        return "absent"
    flag = _flag(row[key])
    if flag is True:
        return "true"
    if flag is False:
        return "false"
    return "unreadable"


def _symbol(row: Mapping[str, Any], key: str) -> str:
    if key not in row or not isinstance(row[key], str):
        return UNKNOWN
    text = row[key].strip()
    return text or UNKNOWN


def _upper(text: str) -> str:
    if text == UNKNOWN:
        return UNKNOWN
    cleaned = text.strip().upper()
    return cleaned or UNKNOWN


def _currency(row: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        if key in row and isinstance(row[key], str) and row[key].strip():
            return row[key].strip()
    return UNKNOWN


def _mapped(value: Any, table: Mapping[str, str], unmapped: dict[str, int]) -> str:
    if value is None or value == "":
        return UNKNOWN
    if not isinstance(value, str):
        _bump(unmapped, type(value).__name__)
        return UNKNOWN
    mapped = table.get(value.strip().upper())
    if mapped is None:
        _bump(unmapped, value.strip() or UNKNOWN)
        return UNKNOWN
    return mapped


def _from_keys(row: Mapping[str, Any], keys: tuple[str, ...], table: Mapping[str, str],
               unmapped: dict[str, int]) -> str:
    for key in keys:
        if key in row and row[key] not in (None, ""):
            return _mapped(row[key], table, unmapped)
    return UNKNOWN


def _keyed_num(row: Mapping[str, Any], key: str) -> str:
    if key not in row or row[key] in (None, ""):
        return UNKNOWN
    return _num(row[key])


def _funding(row: Mapping[str, Any]) -> str:
    for key in ("fundingIntervalHours", "funding_interval_hours"):
        if key in row and row[key] not in (None, ""):
            text = _num(row[key])
            return UNKNOWN if text == UNKNOWN else f"{text}h"
    for key in ("fundingInterval", "funding_interval"):
        if key in row and row[key] not in (None, ""):
            if isinstance(row[key], str):
                stripped = row[key].strip()
                if not stripped:
                    return UNKNOWN
                as_num = _num(stripped)
                return stripped if as_num == UNKNOWN else as_num
            return _num(row[key])
    return UNKNOWN


def _multiplier(row: Mapping[str, Any]) -> str:
    for key in ("multiplier", "contractMultiplier", "contract_multiplier"):
        if key in row and row[key] not in (None, ""):
            return _num(row[key])
    return UNKNOWN


def _step_from_decimals(value: Any) -> str:
    places = _integral(value)
    if places is None or places < 0 or places > 18:
        return UNKNOWN
    return dstr(ONE.scaleb(-places)) or UNKNOWN


def _market(**fields: str) -> dict[str, str]:
    row = {key: UNKNOWN for key in MARKET_FIELDS}
    for key, value in fields.items():
        if key not in row:
            raise KeyError(key)
        if not isinstance(value, str) or value == "":
            raise ValueError(f"{key} must be a non-empty string")
        row[key] = value
    return {key: row[key] for key in MARKET_FIELDS}


def _positive_inverse(value: Any) -> str:
    if isinstance(value, bool) or value is None or value == "":
        return UNKNOWN
    try:
        parsed = value if isinstance(value, Decimal) else D(value.strip() if isinstance(value, str) else value)
    except (TypeError, ValueError, AttributeError):
        return UNKNOWN
    if not parsed.is_finite() or parsed <= 0:
        return UNKNOWN
    return dstr(ONE / parsed) or UNKNOWN


def _arcus_leverage(row: Mapping[str, Any]) -> str:
    for key in ("maxLeverage", "max_leverage"):
        if key in row and row[key] not in (None, ""):
            return _num(row[key])
    if "initialMarginFraction" not in row:
        return UNKNOWN
    return _positive_inverse(row["initialMarginFraction"])


def _lighter_leverage(row: Mapping[str, Any]) -> str:
    for key in ("maxLeverage", "max_leverage"):
        if key in row and row[key] not in (None, ""):
            return _num(row[key])
    if "min_initial_margin_fraction" not in row:
        return UNKNOWN
    fraction = _integral(row["min_initial_margin_fraction"])
    if fraction is None or fraction <= 0:
        return UNKNOWN
    return dstr(_LIGHTER_MARGIN_UNIT / Decimal(fraction)) or UNKNOWN


def _entropy_status(asset: Mapping[str, Any]) -> str:
    flag = _tri(asset, "isDelisted")
    if flag == "unreadable":
        return UNKNOWN
    if flag == "true":
        return "delisted"
    return "active"


def _lighter_status(row: Mapping[str, Any]) -> str:
    frozen = _tri(row, "is_frozen")
    if frozen == "unreadable":
        return UNKNOWN
    if frozen == "true":
        return "frozen"
    if "market_config" in row and row["market_config"] is not None:
        cfg = row["market_config"]
        if not isinstance(cfg, Mapping):
            return UNKNOWN
        hidden = _tri(cfg, "hidden")
        if hidden == "unreadable":
            return UNKNOWN
        if hidden == "true":
            return "hidden"
        reduce_only = _tri(cfg, "force_reduce_only")
        if reduce_only == "unreadable":
            return UNKNOWN
        if reduce_only == "true":
            return "reduce_only"
    if "status" not in row:
        return UNKNOWN
    status = row["status"]
    if not isinstance(status, str) or not status.strip():
        return UNKNOWN
    return status.strip()


def _entropy_underlying(name: str) -> str:
    if name == UNKNOWN:
        return UNKNOWN
    base = name.split(":", 1)[1] if ":" in name else name
    return _upper(base)


def _entropy_steps(asset: Mapping[str, Any]) -> tuple[str, str]:
    if "szDecimals" not in asset or asset["szDecimals"] in (None, ""):
        return UNKNOWN, UNKNOWN
    places = _integral(asset["szDecimals"])
    if places is None or places < 0 or places > 18:
        return UNKNOWN, UNKNOWN
    tick, lot = hl_steps(places)
    return dstr(tick) or UNKNOWN, dstr(lot) or UNKNOWN


def parse_arcus(body: Any, *, source_url: str, fetched_at_utc: str) -> ParsedVenue:
    if not isinstance(body, Mapping) or "markets" not in body:
        return ParsedVenue((), ("Arcus /v1/markets body has no markets list",), (), ())
    markets = body["markets"]
    if not isinstance(markets, list):
        return ParsedVenue((), ("Arcus markets is not a list",), (), ())
    rows: list[dict[str, str]] = []
    errors: list[str] = []
    categories: dict[str, int] = {}
    types: dict[str, int] = {}
    for index, item in enumerate(markets):
        if not isinstance(item, Mapping):
            errors.append(f"markets[{index}] is not an object")
            continue
        symbol = _symbol(item, "marketDisplayName")
        underlying = _upper(_symbol(item, "baseAsset"))
        rows.append(_market(
            exchange="arcus", exchange_symbol=symbol, underlying=underlying,
            asset_class=_from_keys(item, ("category",), _ASSET, categories),
            contract_type=_from_keys(item, ("type",), _CONTRACT, types),
            settlement_currency=_currency(item, ("settlementAsset", "settlementCurrency", "collateralAsset")),
            quote_currency=_currency(item, ("quoteAsset",)),
            contract_multiplier=_multiplier(item), tick_size=_keyed_num(item, "tickSize"),
            lot_size=_keyed_num(item, "stepSize"), min_notional=_keyed_num(item, "minOrderNotional"),
            max_leverage=_arcus_leverage(item), funding_interval=_funding(item),
            trading_status=_arcus_status(item), source_url=source_url, fetched_at_utc=fetched_at_utc))
    return ParsedVenue(tuple(rows), tuple(errors), _counts(types), _counts(categories))


def _arcus_status(item: Mapping[str, Any]) -> str:
    if "status" not in item or not isinstance(item["status"], str) or not item["status"].strip():
        return UNKNOWN
    return item["status"].strip()


def parse_entropy(body: Any, *, settlement: str, source_url: str, fetched_at_utc: str) -> ParsedVenue:
    if not isinstance(body, list) or not body or not isinstance(body[0], Mapping):
        return ParsedVenue((), ("Entropy metaAndAssetCtxs body is not a [meta, ctxs] pair",), (), ())
    meta = body[0]
    if "universe" not in meta:
        return ParsedVenue((), ("Entropy meta is missing universe",), (), ())
    universe = meta["universe"]
    if not isinstance(universe, list):
        return ParsedVenue((), ("Entropy meta.universe is not a list",), (), ())
    rows: list[dict[str, str]] = []
    errors: list[str] = []
    categories: dict[str, int] = {}
    types: dict[str, int] = {}
    for index, asset in enumerate(universe):
        if not isinstance(asset, Mapping):
            errors.append(f"universe[{index}] is not an object")
            continue
        name = _symbol(asset, "name")
        tick, lot = _entropy_steps(asset)
        row_settlement = _currency(asset, ("settlementAsset", "settlementCurrency", "collateralAsset"))
        settlement_currency = row_settlement if row_settlement != UNKNOWN else settlement
        rows.append(_market(
            exchange="entropy", exchange_symbol=name, underlying=_entropy_underlying(name),
            asset_class=_from_keys(asset, _ASSET_KEYS, _ASSET, categories),
            contract_type=_entropy_contract_type(asset, settlement_currency, types),
            settlement_currency=settlement_currency,
            quote_currency=_currency(asset, ("quoteAsset", "quoteCurrency", "quote_currency")),
            contract_multiplier=_multiplier(asset), tick_size=tick, lot_size=lot,
            min_notional=_first_num(asset, ("minNotional", "min_notional", "minOrderNotional")),
            max_leverage=_keyed_num(asset, "maxLeverage"), funding_interval=_funding(asset),
            trading_status=_entropy_status(asset), source_url=source_url, fetched_at_utc=fetched_at_utc))
    return ParsedVenue(tuple(rows), tuple(errors), _counts(types), _counts(categories))


def _entropy_contract_type(asset: Mapping[str, Any], settlement: str, types: dict[str, int]) -> str:
    """Perpetual only after collateral resolution. An explicit type on the row still wins."""
    type_keys = ("type", "market_type", "contractType")
    if any(key in asset for key in type_keys):
        return _from_keys(asset, type_keys, _CONTRACT, types)
    if settlement != UNKNOWN:
        return "perpetual"
    return UNKNOWN


def _first_num(row: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        if key in row and row[key] not in (None, ""):
            return _num(row[key])
    return UNKNOWN


def parse_lighter(body: Any, *, source_url: str, fetched_at_utc: str) -> ParsedVenue:
    if not isinstance(body, Mapping):
        return ParsedVenue((), ("Lighter orderBookDetails body is not an object",), (), ())
    rows: list[dict[str, str]] = []
    errors: list[str] = []
    categories: dict[str, int] = {}
    types: dict[str, int] = {}
    for key in ("order_book_details", "spot_order_book_details"):
        if key not in body:
            errors.append(f"orderBookDetails is missing {key}")
            continue
        chunk = body[key]
        if chunk is None:
            errors.append(f"orderBookDetails {key} is null")
            continue
        if not isinstance(chunk, list):
            errors.append(f"orderBookDetails {key} is not a list")
            continue
        for index, item in enumerate(chunk):
            if not isinstance(item, Mapping):
                errors.append(f"{key}[{index}] is not an object")
                continue
            symbol = _symbol(item, "symbol")
            tick = _step_from_decimals(item["price_decimals"]) if "price_decimals" in item else UNKNOWN
            lot = _step_from_decimals(item["size_decimals"]) if "size_decimals" in item else UNKNOWN
            rows.append(_market(
                exchange="lighter", exchange_symbol=symbol, underlying=_upper(symbol),
                asset_class=_from_keys(item, _CLASS_KEYS_LIGHTER, _ASSET, categories),
                contract_type=_from_keys(item, ("market_type",), _CONTRACT, types),
                settlement_currency=_currency(item, ("settlementAsset", "settlementCurrency", "collateralAsset")),
                quote_currency=_currency(item, ("quoteAsset", "quote_asset", "quoteCurrency", "quote_currency")),
                contract_multiplier=_multiplier(item), tick_size=tick, lot_size=lot,
                min_notional=_keyed_num(item, "min_quote_amount"), max_leverage=_lighter_leverage(item),
                funding_interval=_funding(item), trading_status=_lighter_status(item),
                source_url=source_url, fetched_at_utc=fetched_at_utc))
    return ParsedVenue(tuple(rows), tuple(errors), _counts(types), _counts(categories))


def resolve_collateral(meta: Mapping[str, Any], spot: Any) -> tuple[str, str | None]:
    """spotMeta token name for ``meta.collateralToken``. Missing data stays UNKNOWN."""
    if "collateralToken" not in meta or meta["collateralToken"] in (None, ""):
        return UNKNOWN, "Entropy meta has no collateralToken; settlement_currency is UNKNOWN"
    token_id = _integral(meta["collateralToken"])
    if token_id is None:
        return UNKNOWN, "Entropy collateralToken is not an integer; settlement_currency is UNKNOWN"
    if not isinstance(spot, Mapping):
        return UNKNOWN, "spotMeta body is not an object; settlement_currency is UNKNOWN"
    tokens = spot.get("tokens") if "tokens" in spot else None
    if not isinstance(tokens, list):
        return UNKNOWN, "spotMeta has no tokens list; settlement_currency is UNKNOWN"
    for token in tokens:
        if not isinstance(token, Mapping):
            continue
        if _integral(token.get("index")) == token_id and isinstance(token.get("name"), str) and token["name"].strip():
            return token["name"].strip(), None
    return UNKNOWN, f"collateralToken {token_id} is not in spotMeta.tokens; settlement_currency is UNKNOWN"


def read_perp_dex_full_name(body: Any, dex: str) -> tuple[str, str | None]:
    if not isinstance(body, list):
        return UNKNOWN, "perpDexs body is not a list"
    for item in body:
        if isinstance(item, Mapping) and item.get("name") == dex:
            full = item.get("fullName")
            if isinstance(full, str) and full.strip():
                return full.strip(), None
            return UNKNOWN, f"perpDexs dex {dex!r} has no fullName"
    return UNKNOWN, f"perpDexs response has no dex named {dex!r}"


def _entropy_meta(body: Any) -> Mapping[str, Any] | None:
    if isinstance(body, list) and body and isinstance(body[0], Mapping):
        return body[0]
    return None


def _record(errors: list[dict[str, str]], exchange: str, source_url: str, message: str) -> None:
    errors.append({"exchange": exchange, "source_url": source_url, "error": message})


def _consume(errors: list[dict[str, str]], exchange: str, payload: VenuePayload, parsed: ParsedVenue) -> ParsedVenue:
    if payload.error:
        _record(errors, exchange, payload.source_url, payload.error)
        return _empty()
    if payload.body is None:
        _record(errors, exchange, payload.source_url, "response body is empty")
        return _empty()
    for message in parsed.errors:
        _record(errors, exchange, payload.source_url, message)
    return parsed


def _summarize(exchange: str, rows: tuple[dict[str, str], ...], errors: list[dict[str, str]]) -> dict[str, Any]:
    messages = [item["error"] for item in errors if item["exchange"] == exchange]
    counts = {name: 0 for name in ("crypto", "equity", "index", "other")}
    class_unknown = 0
    untradable = 0
    status_unknown = 0
    status_counts: dict[str, int] = {}
    unknown_counts = {key: 0 for key in MARKET_FIELDS}
    tradable = _TRADABLE[exchange]
    for row in rows:
        kind = row["asset_class"]
        if kind in counts:
            counts[kind] += 1
        elif kind == UNKNOWN:
            class_unknown += 1
        status = row["trading_status"]
        _bump(status_counts, status)
        if status == UNKNOWN:
            status_unknown += 1
        elif status != tradable:
            untradable += 1
        for key in MARKET_FIELDS:
            if row[key] == UNKNOWN:
                unknown_counts[key] += 1
    total = len(rows)
    gaps = [key for key in MARKET_FIELDS if total > 0 and unknown_counts[key] == total]
    return {
        "total": total,
        "crypto": counts["crypto"],
        "equity": counts["equity"],
        "index": counts["index"],
        "other": counts["other"],
        "asset_class_unknown": class_unknown,
        "us_equity_related": counts["equity"] + counts["index"],
        "paused_or_untradable": untradable,
        "status_unknown": status_unknown,
        "status_counts": dict(sorted(status_counts.items())),
        "unknown_counts": unknown_counts,
        "field_gaps": gaps,
        "error_count": len(messages),
        "errors": messages,
    }


def _underlyings(rows: tuple[dict[str, str], ...]) -> set[str]:
    return {row["underlying"] for row in rows if row["underlying"] != UNKNOWN}


def _overlap(left: set[str], right: set[str]) -> dict[str, Any]:
    names = sorted(left & right)
    return {"count": len(names), "underlyings": names}


def build_audit(*, fetched_at_utc: str, entropy_dex: str, arcus: VenuePayload, entropy_meta: VenuePayload,
                entropy_spot: VenuePayload, entropy_dexes: VenuePayload, lighter: VenuePayload) -> dict[str, Any]:
    """Standardize three payloads and compute per-venue counts plus underlying overlaps."""
    errors: list[dict[str, str]] = []
    arcus_parsed = parse_arcus(arcus.body, source_url=arcus.source_url, fetched_at_utc=fetched_at_utc) \
        if not arcus.error and arcus.body is not None else _empty()
    arcus_parsed = _consume(errors, "arcus", arcus, arcus_parsed)

    settlement = UNKNOWN
    meta = _entropy_meta(entropy_meta.body) if not entropy_meta.error else None
    if entropy_spot.error:
        _record(errors, "entropy", entropy_spot.source_url, entropy_spot.error)
    elif meta is not None:
        settlement, note = resolve_collateral(meta, entropy_spot.body)
        if note:
            _record(errors, "entropy", entropy_spot.source_url, note)
    entropy_parsed = parse_entropy(entropy_meta.body, settlement=settlement, source_url=entropy_meta.source_url,
                                   fetched_at_utc=fetched_at_utc) \
        if not entropy_meta.error and entropy_meta.body is not None else _empty()
    entropy_parsed = _consume(errors, "entropy", entropy_meta, entropy_parsed)

    if entropy_dexes.error:
        full_name = UNKNOWN
        _record(errors, "entropy", entropy_dexes.source_url, entropy_dexes.error)
    elif entropy_dexes.body is None:
        full_name = UNKNOWN
        _record(errors, "entropy", entropy_dexes.source_url, "response body is empty")
    else:
        full_name, note = read_perp_dex_full_name(entropy_dexes.body, entropy_dex)
        if note:
            _record(errors, "entropy", entropy_dexes.source_url, note)

    lighter_parsed = parse_lighter(lighter.body, source_url=lighter.source_url, fetched_at_utc=fetched_at_utc) \
        if not lighter.error and lighter.body is not None else _empty()
    lighter_parsed = _consume(errors, "lighter", lighter, lighter_parsed)

    parsed = {"arcus": arcus_parsed, "entropy": entropy_parsed, "lighter": lighter_parsed}
    summary = {name: _summarize(name, parsed[name].rows, errors) for name in _EXCHANGES}
    for name in _EXCHANGES:
        summary[name]["unmapped_market_types"] = dict(parsed[name].unmapped_market_types)
        summary[name]["unmapped_categories"] = dict(parsed[name].unmapped_categories)
    sets = {name: _underlyings(parsed[name].rows) for name in _EXCHANGES}
    markets = [row for name in _EXCHANGES for row in parsed[name].rows]
    markets.sort(key=lambda row: (row["exchange"], row["exchange_symbol"], row["underlying"]))
    return {
        "schema": 1,
        "fetched_at_utc": fetched_at_utc,
        "read_only": True,
        "assumptions": list(ASSUMPTIONS),
        "sources": {
            "arcus": arcus.source_url,
            "entropy_meta": entropy_meta.source_url,
            "entropy_spot_meta": entropy_spot.source_url,
            "entropy_perp_dexs": entropy_dexes.source_url,
            "lighter": lighter.source_url,
        },
        "entropy_dex": {"name": entropy_dex, "full_name": full_name},
        "errors": errors,
        "summary": summary,
        "overlaps": {
            "arcus_lighter": _overlap(sets["arcus"], sets["lighter"]),
            "arcus_entropy": _overlap(sets["arcus"], sets["entropy"]),
            "entropy_lighter": _overlap(sets["entropy"], sets["lighter"]),
            "all_three": _overlap(sets["arcus"] & sets["entropy"], sets["lighter"]),
        },
        "markets": markets,
    }


def _table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> list[str]:
    widths = [len(cell) for cell in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def fmt(cells: tuple[str, ...]) -> str:
        parts = []
        for index, cell in enumerate(cells):
            parts.append(cell.ljust(widths[index]) if index == 0 else cell.rjust(widths[index]))
        return "  ".join(parts)

    lines = [fmt(headers), fmt(tuple("-" * width for width in widths))]
    lines.extend(fmt(row) for row in rows)
    return lines


def render_text(report: Mapping[str, Any]) -> str:
    """Terminal summary: per-venue counts, field gaps, and underlying overlaps."""
    lines: list[str] = [f"phase12 market universe audit  fetched_at_utc={report['fetched_at_utc']}"]
    dex = report["entropy_dex"]
    lines.append(f"entropy dex {dex['name']} full_name={dex['full_name']}")
    errors = report["errors"]
    if not errors:
        lines.append("errors: none")
    else:
        lines.append("errors:")
        for item in errors:
            lines.append(f"  {item['exchange']}  {item['source_url']}  {item['error']}")
    lines.append("")
    headers = ("exchange", "total", "crypto", "equity", "index", "other", "class_unknown", "us_equity",
               "untradable", "status_unknown", "errors")
    table_rows = []
    for name in _EXCHANGES:
        summary = report["summary"][name]
        table_rows.append((
            name, str(summary["total"]), str(summary["crypto"]), str(summary["equity"]), str(summary["index"]),
            str(summary["other"]), str(summary["asset_class_unknown"]), str(summary["us_equity_related"]),
            str(summary["paused_or_untradable"]), str(summary["status_unknown"]), str(summary["error_count"])))
    lines.extend(_table(headers, table_rows))
    lines.append("")
    lines.append("us_equity = equity + index. class_unknown is not counted as crypto or us_equity.")
    lines.append("status counts:")
    for name in _EXCHANGES:
        counts = report["summary"][name]["status_counts"]
        text = " ".join(f"{key}={counts[key]}" for key in sorted(counts)) or "(none)"
        lines.append(f"  {name}: {text}")
    lines.append("unmapped raw categories / market types (stored as UNKNOWN):")
    any_unmapped = False
    for name in _EXCHANGES:
        summary = report["summary"][name]
        if summary["unmapped_categories"] or summary["unmapped_market_types"]:
            any_unmapped = True
            lines.append(f"  {name}: categories={summary['unmapped_categories']} "
                         f"market_types={summary['unmapped_market_types']}")
    if not any_unmapped:
        lines.append("  (none)")
    lines.append("fields UNKNOWN on every listed row:")
    any_gap = False
    for name in _EXCHANGES:
        gaps = report["summary"][name]["field_gaps"]
        if gaps:
            any_gap = True
            lines.append(f"  {name}: {', '.join(gaps)}")
    if not any_gap:
        lines.append("  (none)")
    lines.append("")
    lines.append("overlaps by underlying (UNKNOWN excluded; includes non-tradable listings):")
    labels = (("arcus_lighter", "Arcus x Lighter"), ("arcus_entropy", "Arcus x Entropy"),
              ("entropy_lighter", "Entropy x Lighter"), ("all_three", "Arcus x Entropy x Lighter"))
    for key, label in labels:
        block = report["overlaps"][key]
        shown = ", ".join(block["underlyings"]) if block["underlyings"] else "(none)"
        lines.append(f"  {label}: {block['count']}")
        lines.append(f"    {shown}")
    lines.append("")
    return "\n".join(lines)
