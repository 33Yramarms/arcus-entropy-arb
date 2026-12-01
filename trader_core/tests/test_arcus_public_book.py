"""Official Arcus testnet public mid / specs parsers (offline sanitized fixtures)."""
from decimal import Decimal
from pathlib import Path

from trader_core.exec_arcus import parse_bbo_mid, parse_book_mid_from_levels
from trader_core.dec import loads as dec_loads
from trader_core.registry_sync import parse_arcus_specs

FIX = Path(__file__).resolve().parent / "fixtures"


def test_sanitized_markets_fixture_has_live_btc_usd_spec_fields() -> None:
    body = dec_loads((FIX / "arcus_testnet_markets_BTC-USD_sanitized.json").read_text())
    specs = parse_arcus_specs(body)
    live = specs["BTC-USD"]
    assert live.market_id == 1
    assert live.tick_size == Decimal("0.1")
    assert live.lot_size == Decimal("0.00000001")
    assert live.min_notional == Decimal("5")
    assert dict(live.extra)["minOrderSize"] == "0.0001"
    # src / this fixture must not feed a tape price into mid
    raw = (FIX / "arcus_testnet_markets_BTC-USD_sanitized.json").read_text()
    assert "lastTradePrice" not in raw and "last_trade_price" not in raw


def test_sanitized_bbo_and_ws_baseline_share_the_same_mid() -> None:
    bbo = dec_loads((FIX / "arcus_testnet_bbo_BTC-USD_sanitized.json").read_text())
    ws = dec_loads((FIX / "arcus_testnet_ws_baseline_BTC-USD_sanitized.json").read_text())
    mid_bbo = parse_bbo_mid(bbo)
    mid_ws = parse_book_mid_from_levels(ws["contents"])
    assert mid_bbo == mid_ws == Decimal("60500.0")
