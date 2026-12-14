"""Phase 13: canonical mapping and dual-venue hedge eligibility."""
from __future__ import annotations

import json

from trader_core.canonical_mapping import (ELIGIBLE, INCOMPATIBLE, UNKNOWN, USD_USDC_PARITY, WATCH_ONLY,
                                           build_canonical_universe, render_text)

STAMP = "2026-12-12T00:00:00.000Z"


def _market(exchange: str, symbol: str, underlying: str, **extra: str) -> dict[str, str]:
    row = {
        "exchange": exchange, "exchange_symbol": symbol, "underlying": underlying, "asset_class": "equity",
        "contract_type": "perpetual", "quote_currency": "USD", "settlement_currency": "USDC",
        "contract_multiplier": "1", "tick_size": "0.01", "lot_size": "0.001", "min_notional": "5",
        "funding_interval": "1h", "trading_status": "ONLINE" if exchange == "arcus" else "active",
        "fetched_at_utc": STAMP,
    }
    row.update(extra)
    return row


def _audit(*markets: dict[str, str]) -> dict:
    return {"fetched_at_utc": STAMP, "markets": list(markets)}


def _config() -> dict:
    return {"schema": 1, "instruments": [{
        "canonical_symbol": "NVDA",
        "asset_class": "us_equity_etf",
        "listings": [
            {"venue": "hyperliquid", "native_symbol": "io:NVDA", "quote_currency": "USDC", "multiplier": "1",
             "tick_size": "0.001", "lot_size": "0.001", "min_notional": "10", "fee_class": "io",
             "min_notional_source": "fallback $10 (TODO: VERIFY_FROM_DOCS)"},
            {"venue": "lighter", "native_symbol": "NVDA", "quote_currency": "USDC", "multiplier": "1",
             "tick_size": "0.001", "lot_size": "0.001", "min_notional": "10", "fee_class": "default",
             "min_notional_source": "rest"},
            {"venue": "hyperliquid", "native_symbol": "BTC", "quote_currency": "USDC", "multiplier": "1",
             "tick_size": "0.1", "lot_size": "0.00001", "min_notional": "10", "fee_class": "core",
             "min_notional_source": "fallback $10 (TODO: VERIFY_FROM_DOCS)"},
        ],
    }]}


def _pair(report: dict, key: str, underlying: str, symbol_a: str, symbol_b: str) -> dict:
    matches = [item for item in report["hedge_pairs"][key]["pairs"]
               if item["underlying"] == underlying and item["a"]["exchange_symbol"] == symbol_a
               and item["b"]["exchange_symbol"] == symbol_b]
    assert len(matches) == 1
    return matches[0]


def _instrument(report: dict, exchange: str, symbol: str) -> dict:
    matches = [row for row in report["instruments"] if row["exchange"] == exchange and row["exchange_symbol"] == symbol]
    assert len(matches) == 1
    return matches[0]


def test_config_fills_only_explicit_fields_and_leaves_defaults_unknown() -> None:
    report = build_canonical_universe(_audit(
        _market("entropy", "io:NVDA", "NVDA", asset_class=UNKNOWN, quote_currency=UNKNOWN,
                settlement_currency=UNKNOWN, contract_multiplier=UNKNOWN, min_notional=UNKNOWN,
                contract_type=UNKNOWN),
        _market("entropy", "BTC", "BTC", asset_class=UNKNOWN, quote_currency=UNKNOWN, min_notional=UNKNOWN,
                contract_multiplier=UNKNOWN),
        _market("lighter", "NVDA", "NVDA", quote_currency=UNKNOWN, settlement_currency=UNKNOWN,
                min_notional="10"),
    ), _config())
    entropy = _instrument(report, "entropy", "io:NVDA")
    assert entropy["asset_class"] == "equity"
    assert entropy["quote_currency"] == "USDC"
    assert entropy["canonical_asset_id"] == "NVDA"
    assert entropy["min_notional"] == UNKNOWN
    assert entropy["contract_multiplier"] == UNKNOWN
    assert entropy["contract_type"] == UNKNOWN
    assert entropy["metadata_source"] == "phase12_audit+instruments.json"
    assert any("io:NVDA" in note for note in report["skipped_min_notional"])
    # Hyperliquid core BTC must not fill an Entropy BTC row.
    core = _instrument(report, "entropy", "BTC")
    assert core["quote_currency"] == UNKNOWN and core["min_notional"] == UNKNOWN
    lighter = _instrument(report, "lighter", "NVDA")
    assert lighter["quote_currency"] == "USDC"
    assert lighter["min_notional"] == "10"
    assert lighter["settlement_currency"] == UNKNOWN


def test_spot_is_isolated_from_perpetual_in_both_directions() -> None:
    report = build_canonical_universe(_audit(
        _market("arcus", "ETH-USD", "ETH"),
        _market("lighter", "ETH", "ETH", contract_type="spot"),
    ), {"instruments": []})
    pair = _pair(report, "arcus_lighter", "ETH", "ETH-USD", "ETH")
    assert pair["eligibility"] == INCOMPATIBLE
    assert "spot_perp_isolated" in pair["reason_codes"]
    directions = {item["direction"]: item for item in pair["directions"]}
    assert set(directions) == {"long_arcus_short_lighter", "short_arcus_long_lighter"}
    assert all(item["eligibility"] == INCOMPATIBLE for item in directions.values())
    assert report["hedge_pairs"]["arcus_lighter"]["eligible_underlyings"] == []


def test_untradable_statuses_are_incompatible() -> None:
    markets = [
        _market("arcus", "AAA-USD", "AAA", trading_status="OFFLINE"),
        _market("lighter", "AAA", "AAA"),
        _market("entropy", "io:BBB", "BBB", trading_status="delisted"),
        _market("arcus", "BBB-USD", "BBB"),
        _market("lighter", "CCC", "CCC", trading_status="inactive"),
        _market("entropy", "io:CCC", "CCC"),
        _market("lighter", "DDD", "DDD", trading_status="reduce_only"),
        _market("entropy", "io:DDD", "DDD"),
    ]
    report = build_canonical_universe(_audit(*markets), {"instruments": []})
    assert _pair(report, "arcus_lighter", "AAA", "AAA-USD", "AAA")["eligibility"] == INCOMPATIBLE
    assert _pair(report, "arcus_entropy", "BBB", "BBB-USD", "io:BBB")["eligibility"] == INCOMPATIBLE
    ccc = _pair(report, "entropy_lighter", "CCC", "io:CCC", "CCC")
    ddd = _pair(report, "entropy_lighter", "DDD", "io:DDD", "DDD")
    assert ccc["eligibility"] == INCOMPATIBLE and "inactive" in " ".join(ccc["reasons"])
    assert ddd["eligibility"] == INCOMPATIBLE and "reduce_only" in " ".join(ddd["reasons"])
    assert all(len(item["directions"]) == 2 for item in (ccc, ddd))


def test_verified_arcus_entropy_underlyings_are_eligible() -> None:
    report = build_canonical_universe(_audit(
        _market("arcus", "NVDA-USD", "NVDA", quote_currency="USD", settlement_currency=UNKNOWN, asset_class="equity"),
        _market("entropy", "io:NVDA", "NVDA", contract_type=UNKNOWN, quote_currency=UNKNOWN,
                settlement_currency="USDC", asset_class=UNKNOWN),
        _market("arcus", "MU-USD", "MU", quote_currency="USD", settlement_currency=UNKNOWN, asset_class="equity"),
        _market("entropy", "io:MU", "MU", contract_type=UNKNOWN, quote_currency=UNKNOWN,
                settlement_currency="USDC", asset_class="equity"),
        _market("lighter", "NVDA", "NVDA", settlement_currency=UNKNOWN, quote_currency=UNKNOWN),
        _market("lighter", "MU", "MU", settlement_currency=UNKNOWN, quote_currency=UNKNOWN),
    ), _config())
    for underlying, symbol in (("NVDA", "io:NVDA"), ("MU", "io:MU")):
        pair = _pair(report, "arcus_entropy", underlying, f"{underlying}-USD", symbol)
        assert pair["eligibility"] == ELIGIBLE
        assert pair["quote_parity_note"] == USD_USDC_PARITY
        assert pair["reason_codes"] == []
        assert _instrument(report, "entropy", symbol)["contract_type"] == "perpetual"
    for underlying, symbol in (("NVDA", "NVDA"), ("MU", "MU")):
        lighter = _pair(report, "arcus_lighter", underlying, f"{underlying}-USD", symbol)
        assert lighter["eligibility"] == WATCH_ONLY
        assert lighter["quote_parity_note"] is None
        assert "settlement_currency_unknown" in lighter["reason_codes"]
    assert report["hedge_pairs"]["arcus_entropy"]["eligible_underlyings"] == ["MU", "NVDA"]
    assert report["hedge_pairs"]["arcus_lighter"]["eligible_underlyings"] == []


def test_unresolved_fields_and_lighter_stay_watch_only() -> None:
    report = build_canonical_universe(_audit(
        _market("arcus", "NVDA-USD", "NVDA", settlement_currency=UNKNOWN, asset_class=UNKNOWN),
        _market("entropy", "io:NVDA", "NVDA", contract_type=UNKNOWN, settlement_currency=UNKNOWN,
                quote_currency=UNKNOWN, asset_class=UNKNOWN),
        _market("lighter", "NVDA", "NVDA", settlement_currency=UNKNOWN, quote_currency=UNKNOWN),
    ), {"instruments": []})
    entropy = _pair(report, "arcus_entropy", "NVDA", "NVDA-USD", "io:NVDA")
    assert entropy["eligibility"] == WATCH_ONLY
    assert entropy["quote_parity_note"] is None
    assert "contract_type_unknown" in entropy["reason_codes"]
    assert "settlement_currency_unknown" in entropy["reason_codes"]
    lighter = _pair(report, "arcus_lighter", "NVDA", "NVDA-USD", "NVDA")
    assert lighter["eligibility"] == WATCH_ONLY
    assert lighter["quote_parity_note"] is None
    assert "NVDA" not in report["hedge_pairs"]["arcus_entropy"]["eligible_underlyings"]


def test_fully_specified_perpetuals_are_eligible_in_both_directions() -> None:
    report = build_canonical_universe(_audit(
        _market("arcus", "NVDA-USD", "NVDA", quote_currency="USD", settlement_currency="USD"),
        _market("lighter", "NVDA", "NVDA", quote_currency="USDC", settlement_currency="USDC"),
        _market("entropy", "io:NVDA", "NVDA", quote_currency="USDC", settlement_currency="USDC"),
    ), {"instruments": []})
    for key, symbol_b in (("arcus_lighter", "NVDA"), ("arcus_entropy", "io:NVDA")):
        pair = _pair(report, key, "NVDA", "NVDA-USD", symbol_b)
        assert pair["eligibility"] == ELIGIBLE and pair["reasons"] == []
        if key == "arcus_entropy":
            assert pair["quote_parity_note"] == USD_USDC_PARITY
        else:
            assert pair["quote_parity_note"] is None
        assert [item["direction"] for item in pair["directions"]] == [
            f"long_{key.split('_')[0]}_short_{key.split('_')[1]}",
            f"short_{key.split('_')[0]}_long_{key.split('_')[1]}",
        ]
        assert {item["eligibility"] for item in pair["directions"]} == {ELIGIBLE}
    text = render_text(report)
    assert "ELIGIBLE underlyings: NVDA" in text
    encoded = json.loads(json.dumps(report))
    assert encoded["hedge_pairs"]["arcus_lighter"]["eligible"] == 1


def test_contract_type_mismatch_is_incompatible() -> None:
    report = build_canonical_universe(_audit(
        _market("arcus", "CL-USD", "CL", contract_type="futures"),
        _market("lighter", "CL", "CL", contract_type="perpetual"),
    ), {"instruments": []})
    pair = _pair(report, "arcus_lighter", "CL", "CL-USD", "CL")
    assert pair["eligibility"] == INCOMPATIBLE
    assert "contract_type_mismatch" in pair["reason_codes"]
