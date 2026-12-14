"""Sprint 4A: startup REST spec check (pure parsers + comparison) on trimmed LIVE REST bodies (2026-12-01)."""
from __future__ import annotations

import copy
import json
import pathlib
from decimal import Decimal

import pytest

from trader_core.instruments import DEFAULT_UNIVERSE
from trader_core.models import VenueId
from trader_core.registry_sync import (RegistrySyncError, Severity, build_config, compare, ensure_consistent,
                                       hip3_fee_scale, load_config, parse_all, registry_from_config)

D = Decimal
A, H, L = VenueId.ARCUS, VenueId.HYPERLIQUID, VenueId.LIGHTER
ROOT = pathlib.Path(__file__).resolve().parents[1]
FIX = json.loads((ROOT / "tests" / "fixtures" / "rest_specs_trimmed.json").read_text(), parse_float=Decimal)
CONFIG = ROOT / "config" / "instruments.json"


def _live(fix=FIX):
    return parse_all(fix["arcus_markets"], fix["hl_meta"], fix["hl_spot_meta"], fix["lighter_order_book_details"])


def test_parsers_read_the_observed_live_fields() -> None:
    live = _live()
    nv_a, nv_h, nv_l = live[A]["NVDA-USD"], live[H]["io:NVDA"], live[L]["NVDA"]
    assert (nv_a.tick_size, nv_a.lot_size, nv_a.min_notional, nv_a.market_id, nv_a.quote_currency) == \
        (D("0.01"), D("0.0000001"), D(5), 28, "USD")
    assert (nv_a.maker_bps, nv_a.taker_bps, nv_a.fee_class) == (D(0), D("2.25"), "equity")
    assert dict(nv_a.extra)["contract_type"] == "perpetual"
    assert dict(nv_a.extra)["quote_asset"] == "USD"
    assert live[A]["BTC-USD"].fee_class == "crypto" and live[A]["BTC-USD"].taker_bps == D("4.5")
    # HL: szDecimals 3 -> 6-3 = 3 max decimals, lot 0.001; collateralToken 0 -> spotMeta "USDC"; io fee scale
    assert (nv_h.tick_size, nv_h.lot_size, nv_h.quote_currency, nv_h.min_notional) == (D("0.001"), D("0.001"), "USDC",
                                                                                          None)
    assert (nv_h.maker_bps, nv_h.taker_bps) == (D("0.30"), D("0.90"))
    assert dict(nv_h.extra)["settlement_currency"] == "USDC"
    assert dict(nv_h.extra)["contract_type"] == "perpetual"
    assert "contract_type" not in dict(nv_l.extra)
    assert live[H]["BTC"].maker_bps == D("1.5") and live[H]["BTC"].lot_size == D("0.00001")
    # Lighter NVDA LIVE: price_decimals 3 / size_decimals 3 / min_quote 10 / market 110 (Sprint 3B fixture used 0.01)
    assert (nv_l.tick_size, nv_l.lot_size, nv_l.min_notional, nv_l.market_id, nv_l.multiplier) == \
        (D("0.001"), D("0.001"), D(10), 110, D(1))
    assert dict(nv_l.extra)["min_base_amount"] == "0.025"
    assert live[L]["SNDK"].market_id == 11649 and live[L]["SNDK"].tick_size == D("0.01")


def test_hip3_fee_scale_formula() -> None:
    assert hip3_fee_scale(D("1.0"), True) == D("0.2")
    assert hip3_fee_scale(D("0.5"), False) == D("1.5")
    assert hip3_fee_scale(D("2"), False) == D(4)


def test_checked_in_config_matches_live_and_has_no_fabricated_values() -> None:
    doc = load_config(CONFIG)
    reg = registry_from_config(doc)
    assert set(reg.symbols()) == {u.canonical_symbol for u in DEFAULT_UNIVERSE}
    rep = ensure_consistent(compare(reg, _live(), 1))
    assert rep.ok and len(rep.checked) == 30
    assert {f.field for f in rep.findings} == {"min_notional"} and all(f.venue is H for f in rep.findings)
    nv = reg.listing(L, "NVDA")
    assert nv is not None and (nv.tick_size, nv.lot_size, nv.market_id) == (D("0.001"), D("0.001"), 110)


def test_build_config_roundtrip_from_live_only() -> None:
    doc = build_config(DEFAULT_UNIVERSE, _live(), 123, "fixture")
    assert json.loads(json.dumps(doc)) == doc            # JSON-safe: every number is a string / int id
    reg = registry_from_config(doc, lighter_tier="premium", symbols=["nvda", "BTC"])
    assert reg.symbols() == ("BTC", "NVDA") and reg.lighter_tier == "premium"
    assert compare(reg, _live(), 123).ok
    with pytest.raises(RegistrySyncError):
        registry_from_config(doc, symbols=["DOGE"])
    with pytest.raises(RegistrySyncError):
        registry_from_config({**doc, "schema": 99})


def _mutated(path: list, value) -> dict:
    fix = copy.deepcopy(FIX)
    node = fix
    for k in path[:-1]:
        node = node[k]
    node[path[-1]] = value
    return fix


def _lighter_idx(sym: str) -> int:
    return next(i for i, m in enumerate(FIX["lighter_order_book_details"]["order_book_details"]) if m["symbol"] == sym)


def _arcus_idx(name: str) -> int:
    return next(i for i, m in enumerate(FIX["arcus_markets"]["markets"]) if m["marketDisplayName"] == name)


@pytest.mark.parametrize("path,value,field", [
    (["lighter_order_book_details", "order_book_details", "NVDA", "price_decimals"], 2, "tick_size"),
    (["lighter_order_book_details", "order_book_details", "NVDA", "size_decimals"], 4, "lot_size"),
    (["lighter_order_book_details", "order_book_details", "NVDA", "min_quote_amount"], "25.000000", "min_notional"),
    (["lighter_order_book_details", "order_book_details", "NVDA", "market_id"], 999, "market_id"),
    (["lighter_order_book_details", "order_book_details", "NVDA", "multiplier"], "100.0", "multiplier"),
    (["lighter_order_book_details", "order_book_details", "NVDA", "status"], "inactive", "status"),
    (["lighter_order_book_details", "order_book_details", "NVDA", "is_frozen"], True, "status"),
    (["arcus_markets", "markets", "NVDA-USD", "tickSize"], "0.02", "tick_size"),
    (["arcus_markets", "markets", "NVDA-USD", "minOrderNotional"], "10", "min_notional"),
    (["arcus_markets", "markets", "NVDA-USD", "effectiveTakerFeePpm"], 450, "fees_bps"),
    (["arcus_markets", "markets", "NVDA-USD", "status"], "OFFLINE", "status"),
    (["arcus_markets", "markets", "NVDA-USD", "quoteAsset"], "USDT", "quote_currency"),
    (["hl_meta", "io", 0, "collateralToken"], 7, "quote_currency"),
])
def test_each_critical_drift_refuses_to_start(path: list, value, field: str) -> None:
    p = list(path)
    if p[0] == "lighter_order_book_details":
        p[2] = _lighter_idx(p[2])
    elif p[0] == "arcus_markets":
        p[2] = _arcus_idx(p[2])
    reg = registry_from_config(load_config(CONFIG), symbols=["NVDA"])
    rep = compare(reg, _live(_mutated(p, value)), 1)
    assert not rep.ok and field in {f.field for f in rep.critical}
    assert all(f.severity is Severity.CRITICAL for f in rep.critical)
    with pytest.raises(RegistrySyncError, match=field):
        ensure_consistent(rep)


def test_hl_szdecimals_and_growth_mode_drift() -> None:
    fix = copy.deepcopy(FIX)
    nv = next(u for u in fix["hl_meta"]["io"][0]["universe"] if u["name"] == "io:NVDA")
    nv["szDecimals"] = 2
    nv["growthMode"] = "disabled"                      # fees 10x higher than configured io class
    reg = registry_from_config(load_config(CONFIG), symbols=["NVDA"])
    fields = {f.field for f in compare(reg, _live(fix), 1).critical}
    assert {"tick_size", "lot_size", "fees_bps"} <= fields


def test_missing_listing_is_critical() -> None:
    fix = copy.deepcopy(FIX)
    fix["lighter_order_book_details"]["order_book_details"] = [
        m for m in fix["lighter_order_book_details"]["order_book_details"] if m["symbol"] != "SNDK"]
    rep = compare(registry_from_config(load_config(CONFIG)), _live(fix), 1)
    assert [(f.canonical_symbol, f.venue, f.field) for f in rep.critical] == [("SNDK", L, "listing")]
