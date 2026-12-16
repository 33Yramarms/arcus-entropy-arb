"""Phase 12: market-universe parsers and overlap stats on mocked public payloads."""
from __future__ import annotations

import importlib.util
import json
from decimal import Decimal
from pathlib import Path

import pytest

from trader_core.clock import utc_iso
from trader_core.live_transport import ENTROPY_DEX, IsolatedBody, MarketUniverseBodies
from trader_core.market_universe import UNKNOWN, VenuePayload, build_audit, render_text

ROOT = Path(__file__).resolve().parents[1]
STAMP = "2026-12-12T00:00:00.000Z"
ARCUS_URL = "https://arcus.example/v1/markets"
META_URL = "POST https://hl.example/info {\"type\":\"metaAndAssetCtxs\",\"dex\":\"io\"}"
SPOT_URL = "POST https://hl.example/info {\"type\":\"spotMeta\"}"
DEX_URL = "POST https://hl.example/info {\"type\":\"perpDexs\"}"
LIGHTER_URL = "https://lighter.example/api/v1/orderBookDetails"


def _arcus(symbol: str, base: str, **extra: object) -> dict:
    row = {
        "marketDisplayName": symbol, "baseAsset": base, "quoteAsset": "USD", "type": "PERPETUAL",
        "category": "CRYPTO", "status": "ONLINE", "tickSize": "0.1", "stepSize": "0.001",
        "minOrderNotional": "5", "initialMarginFraction": "0.025",
    }
    row.update(extra)
    return row


def _payload(url: str, body: object, error: str | None = None) -> VenuePayload:
    return VenuePayload(url, body, error)


def _audit(**overrides: object) -> dict:
    arcus = {"markets": [
        _arcus("BTC-USD", "BTC"),
        _arcus("AAPL-USD", "AAPL", category="EQUITIES", status="POST_ONLY", tickSize="0.01",
               stepSize="0.0001", initialMarginFraction="0.1"),
        _arcus("NVDA-USD", "NVDA", category="EQUITIES", tickSize="0.01", initialMarginFraction="0.05"),
        _arcus("SPX-USD", "SPX", category="INDICES", status="OFFLINE", initialMarginFraction="0.1"),
        _arcus("EUR-USD", "EUR", category="FOREX", initialMarginFraction="0.02"),
        _arcus("XAU-USD", "XAU", category="COMMODITIES", initialMarginFraction="0.05"),
        _arcus("SOL-USD", "SOL", tickSize="0.001", stepSize="0.01", initialMarginFraction="0.05"),
        _arcus("WEIRD-USD", "WEIRD", category="WEATHER"),
        _arcus("NOBASE-USD", "NOBASE", baseAsset=None),
        _arcus("ZERO-USD", "ZERO", initialMarginFraction="0"),
        _arcus("FUT-USD", "FUT", type="FUTURES"),
        _arcus("SPOT-USD", "SPOT", type="SPOT"),
    ]}
    entropy = [{
        "collateralToken": 0,
        "universe": [
            {"name": "io:BTC", "szDecimals": 5, "maxLeverage": 40},
            {"name": "io:AAPL", "szDecimals": 3, "maxLeverage": 10, "isDelisted": True},
            {"name": "io:NVDA", "szDecimals": 3, "maxLeverage": 25},
            {"name": "io:ETH", "szDecimals": 4, "maxLeverage": 20},
            {"name": "io:", "szDecimals": 2, "maxLeverage": 5},
            {"name": "io:GOLD", "maxLeverage": 5},
            {"name": "io:BADFLAG", "szDecimals": 2, "maxLeverage": 3, "isDelisted": "maybe"},
        ],
    }, []]
    spot = {"tokens": [{"index": 0, "name": "USDC"}, {"index": 1, "name": "USDT"}]}
    dexs = [None, {"name": "io", "fullName": "EntropyIO"}]
    lighter = {
        "order_book_details": [
            {"symbol": "BTC", "market_type": "perp", "status": "active", "price_decimals": 1,
             "size_decimals": 5, "min_quote_amount": "10", "multiplier": "1",
             "min_initial_margin_fraction": 200, "quote_asset_id": 0, "base_asset_id": 1,
             "is_frozen": False},
            {"symbol": "AAPL", "market_type": "perp", "status": "active", "price_decimals": 3,
             "size_decimals": 3, "min_quote_amount": "10", "multiplier": "1",
             "min_initial_margin_fraction": 500, "is_frozen": True},
            {"symbol": "ETH", "market_type": "perp", "status": "active", "price_decimals": 2,
             "size_decimals": 4, "min_quote_amount": "10", "multiplier": "1",
             "min_initial_margin_fraction": 400},
            {"symbol": "SOL", "market_type": "perp", "status": "active", "price_decimals": 3,
             "size_decimals": 2, "min_quote_amount": "10", "multiplier": "1",
             "min_initial_margin_fraction": 500},
            {"symbol": "HIDDEN", "market_type": "perp", "status": "active", "price_decimals": 2,
             "size_decimals": 2, "min_quote_amount": "10", "multiplier": "1",
             "min_initial_margin_fraction": 1000, "market_config": {"hidden": True}},
            {"symbol": "OLD", "market_type": "perp", "status": "inactive", "price_decimals": 2,
             "size_decimals": 2, "min_quote_amount": "10", "multiplier": "1",
             "min_initial_margin_fraction": 1000},
            {"symbol": "NODEC", "market_type": "perp", "status": "active", "min_quote_amount": "10"},
            {"symbol": "REDUCE", "market_type": "perp", "status": "active", "price_decimals": 2,
             "size_decimals": 2, "min_quote_amount": "10", "multiplier": "2",
             "min_initial_margin_fraction": 0, "market_config": {"force_reduce_only": True}},
        ],
        "spot_order_book_details": [
            {"symbol": "ETH", "market_type": "spot", "status": "active", "price_decimals": 2,
             "size_decimals": 4, "min_quote_amount": "1", "multiplier": "1"},
        ],
    }
    payloads = {
        "arcus": _payload(ARCUS_URL, arcus),
        "entropy_meta": _payload(META_URL, entropy),
        "entropy_spot": _payload(SPOT_URL, spot),
        "entropy_dexes": _payload(DEX_URL, dexs),
        "lighter": _payload(LIGHTER_URL, lighter),
    }
    payloads.update(overrides)
    return build_audit(fetched_at_utc=STAMP, entropy_dex="io", **payloads)  # type: ignore[arg-type]


def _by(report: dict, exchange: str, symbol: str) -> dict:
    matches = [row for row in report["markets"] if row["exchange"] == exchange and row["exchange_symbol"] == symbol]
    assert len(matches) == 1, (exchange, symbol, len(matches))
    return matches[0]


def test_utc_iso_formats_integer_milliseconds() -> None:
    assert utc_iso(0) == "1970-01-01T00:00:00.000Z"
    assert utc_iso(1_500) == "1970-01-01T00:00:01.500Z"
    with pytest.raises(ValueError):
        utc_iso(True)  # type: ignore[arg-type]


def test_mocked_universe_counts_overlaps_and_does_not_invent_fields() -> None:
    report = _audit()
    assert report["errors"] == []
    assert report["entropy_dex"] == {"name": "io", "full_name": "EntropyIO"}
    arcus, entropy, lighter = (report["summary"][name] for name in ("arcus", "entropy", "lighter"))

    assert arcus["total"] == 12
    # WEIRD's category is outside the Arcus enum, so it is UNKNOWN rather than other.
    assert (arcus["crypto"], arcus["equity"], arcus["index"], arcus["other"], arcus["asset_class_unknown"]) == \
        (6, 2, 1, 2, 1)
    assert _by(report, "arcus", "WEIRD-USD")["asset_class"] == UNKNOWN
    assert arcus["us_equity_related"] == 3
    assert arcus["paused_or_untradable"] == 2
    assert arcus["status_counts"] == {"OFFLINE": 1, "ONLINE": 10, "POST_ONLY": 1}
    assert arcus["unmapped_categories"] == {"WEATHER": 1}
    assert arcus["unmapped_market_types"] == {"SPOT": 1}
    assert "contract_multiplier" in arcus["field_gaps"]
    assert "settlement_currency" in arcus["field_gaps"]
    assert "funding_interval" in arcus["field_gaps"]

    btc = _by(report, "arcus", "BTC-USD")
    assert btc["underlying"] == "BTC" and btc["quote_currency"] == "USD"
    assert btc["settlement_currency"] == UNKNOWN and btc["contract_multiplier"] == UNKNOWN
    assert btc["max_leverage"] == "40" and btc["tick_size"] == "0.1" and btc["min_notional"] == "5"
    assert btc["contract_type"] == "perpetual" and btc["trading_status"] == "ONLINE"
    assert _by(report, "arcus", "ZERO-USD")["max_leverage"] == UNKNOWN
    assert _by(report, "arcus", "FUT-USD")["contract_type"] == "futures"
    assert _by(report, "arcus", "NOBASE-USD")["underlying"] == UNKNOWN
    assert _by(report, "arcus", "AAPL-USD")["asset_class"] == "equity"
    assert _by(report, "arcus", "SPX-USD")["asset_class"] == "index"
    assert _by(report, "arcus", "EUR-USD")["asset_class"] == "other"
    assert _by(report, "arcus", "XAU-USD")["asset_class"] == "other"

    assert entropy["total"] == 7
    assert entropy["crypto"] == 0 and entropy["us_equity_related"] == 0
    assert entropy["asset_class_unknown"] == 7 and entropy["paused_or_untradable"] == 1
    assert entropy["status_unknown"] == 1
    assert entropy["status_counts"]["delisted"] == 1 and entropy["status_counts"]["active"] == 5
    for gap in ("asset_class", "quote_currency", "contract_multiplier", "min_notional", "funding_interval"):
        assert gap in entropy["field_gaps"]
    assert "contract_type" not in entropy["field_gaps"]
    assert "settlement_currency" not in entropy["field_gaps"]
    ebtc = _by(report, "entropy", "io:BTC")
    assert ebtc["underlying"] == "BTC" and ebtc["settlement_currency"] == "USDC"
    assert ebtc["contract_type"] == "perpetual"
    assert ebtc["quote_currency"] == UNKNOWN and ebtc["min_notional"] == UNKNOWN
    assert ebtc["contract_multiplier"] == UNKNOWN and ebtc["max_leverage"] == "40"
    assert ebtc["tick_size"] == "0.1" and ebtc["lot_size"] == "0.00001"
    assert _by(report, "entropy", "io:NVDA")["tick_size"] == "0.001"
    assert _by(report, "entropy", "io:GOLD")["tick_size"] == UNKNOWN
    assert _by(report, "entropy", "io:")["underlying"] == UNKNOWN
    assert _by(report, "entropy", "io:BADFLAG")["trading_status"] == UNKNOWN
    assert _by(report, "entropy", "io:AAPL")["trading_status"] == "delisted"

    assert lighter["total"] == 9
    assert lighter["asset_class_unknown"] == 9 and lighter["us_equity_related"] == 0
    assert lighter["paused_or_untradable"] == 4
    assert lighter["status_counts"]["active"] == 5
    assert lighter["unmapped_market_types"] == {"spot": 1}
    lbtc = _by(report, "lighter", "BTC")
    assert lbtc["underlying"] == "BTC" and lbtc["contract_type"] == "perpetual"
    assert lbtc["quote_currency"] == UNKNOWN and lbtc["settlement_currency"] == UNKNOWN
    assert lbtc["contract_multiplier"] == "1" and lbtc["max_leverage"] == "50"
    assert lbtc["tick_size"] == "0.1" and lbtc["lot_size"] == "0.00001" and lbtc["min_notional"] == "10"
    assert _by(report, "lighter", "AAPL")["trading_status"] == "frozen"
    assert _by(report, "lighter", "HIDDEN")["trading_status"] == "hidden"
    assert _by(report, "lighter", "REDUCE")["trading_status"] == "reduce_only"
    assert _by(report, "lighter", "REDUCE")["max_leverage"] == UNKNOWN
    assert _by(report, "lighter", "NODEC")["contract_multiplier"] == UNKNOWN
    assert _by(report, "lighter", "NODEC")["tick_size"] == UNKNOWN
    spot = [row for row in report["markets"] if row["exchange"] == "lighter" and row["exchange_symbol"] == "ETH"
            and row["contract_type"] == UNKNOWN]
    assert len(spot) == 1 and spot[0]["min_notional"] == "1"

    assert report["overlaps"]["arcus_lighter"]["underlyings"] == ["AAPL", "BTC", "SOL"]
    assert report["overlaps"]["arcus_entropy"]["underlyings"] == ["AAPL", "BTC", "NVDA"]
    assert report["overlaps"]["entropy_lighter"]["underlyings"] == ["AAPL", "BTC", "ETH"]
    assert report["overlaps"]["all_three"]["underlyings"] == ["AAPL", "BTC"]
    assert "UNKNOWN" not in report["overlaps"]["arcus_entropy"]["underlyings"]
    text = render_text(report)
    assert "Arcus x Entropy x Lighter: 2" in text
    assert "AAPL, BTC" in text
    assert "errors: none" in text

    encoded = json.dumps(report)
    decoded = json.loads(encoded)

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        else:
            assert type(node) in (str, int, bool), type(node)

    walk(decoded)
    assert Decimal(lbtc["max_leverage"]) == Decimal(50)
    assert lbtc["max_leverage"] != "0"
    assert ebtc["min_notional"] != "0" and ebtc["min_notional"] != "10"
    assert btc["contract_multiplier"] != "0" and btc["contract_multiplier"] != "1"


def test_funding_interval_hours_are_rendered_with_a_unit() -> None:
    report = _audit(entropy_meta=_payload(META_URL, [{
        "collateralToken": 0,
        "universe": [{"name": "io:BTC", "szDecimals": 5, "maxLeverage": 40, "fundingIntervalHours": 1}],
    }, []]))
    assert _by(report, "entropy", "io:BTC")["funding_interval"] == "1h"
    assert "funding_interval" not in report["summary"]["entropy"]["field_gaps"]


def test_one_venue_failure_is_recorded_and_the_others_remain() -> None:
    report = _audit(arcus=_payload(ARCUS_URL, None, "TimeoutError: timed out"))
    assert report["summary"]["arcus"]["total"] == 0
    assert report["summary"]["arcus"]["error_count"] == 1
    assert report["summary"]["entropy"]["total"] == 7
    assert report["summary"]["lighter"]["total"] == 9
    assert any(item["exchange"] == "arcus" and "TimeoutError" in item["error"] for item in report["errors"])
    assert report["overlaps"]["arcus_lighter"]["underlyings"] == []
    assert "ETH" in report["overlaps"]["entropy_lighter"]["underlyings"]
    text = render_text(report)
    assert "TimeoutError: timed out" in text


def test_missing_lighter_list_and_unknown_dex_are_errors_not_skips() -> None:
    report = _audit(
        lighter=_payload(LIGHTER_URL, {"order_book_details": [
            {"symbol": "BTC", "market_type": "perp", "status": "active", "price_decimals": 1,
             "size_decimals": 5, "min_quote_amount": "10", "multiplier": "1",
             "min_initial_margin_fraction": 200}]}),
        entropy_dexes=_payload(DEX_URL, [{"name": "other", "fullName": "Other"}]))
    assert report["summary"]["lighter"]["total"] == 1
    assert any("spot_order_book_details" in item["error"] for item in report["errors"])
    assert report["entropy_dex"]["full_name"] == UNKNOWN
    assert any("no dex named 'io'" in item["error"] for item in report["errors"])
    assert report["summary"]["entropy"]["total"] == 7


def test_unresolved_collateral_stays_unknown() -> None:
    report = _audit(entropy_spot=_payload(SPOT_URL, {"tokens": [{"index": 4, "name": "USDT"}]}))
    row = _by(report, "entropy", "io:BTC")
    assert row["settlement_currency"] == UNKNOWN
    assert row["contract_type"] == UNKNOWN
    assert any("collateralToken 0" in item["error"] for item in report["errors"])


def test_cli_writes_the_snapshot_without_calling_the_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = ROOT / "scripts" / "audit_market_universe.py"
    spec = importlib.util.spec_from_file_location("audit_market_universe", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.DEFAULT_OUT.parent.name == "reports"
    assert module.DEFAULT_OUT.name == "phase12_universe_audit.json"

    body = {"markets": [_arcus("BTC-USD", "BTC")]}
    bodies = MarketUniverseBodies(
        1_500,
        IsolatedBody(ARCUS_URL, body, None),
        IsolatedBody(META_URL, None, "ClientError: meta down"),
        IsolatedBody(SPOT_URL, None, "ClientError: spot down"),
        IsolatedBody(DEX_URL, None, "ClientError: dex down"),
        IsolatedBody(LIGHTER_URL, {"order_book_details": [], "spot_order_book_details": []}, None))

    async def fake(_clock: object) -> MarketUniverseBodies:
        return bodies

    monkeypatch.setattr(module, "fetch_market_universe_bodies", fake)
    out = tmp_path / "phase12_universe_audit.json"
    assert module.main(["--out", str(out)]) == 0
    saved = json.loads(out.read_text())
    assert saved["fetched_at_utc"] == "1970-01-01T00:00:01.500Z"
    assert saved["summary"]["arcus"]["total"] == 1
    assert saved["summary"]["lighter"]["total"] == 0
    assert saved["summary"]["lighter"]["error_count"] == 0
    assert saved["summary"]["entropy"]["total"] == 0
    assert ENTROPY_DEX == "io"
