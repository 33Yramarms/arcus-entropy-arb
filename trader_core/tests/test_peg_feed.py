"""Sprint 5A (1b): Kraken public Ticker peg feed — pure parsing, DEGRADED state machine, poller (fake fetch, no
network) and the RiskEngine ``max_stablecoin_depeg_bps`` breaker fed from it."""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from conftest import A, H, L, T0, World
from trader_core.clock import FakeClock
from trader_core.dec import loads
from trader_core.live_transport import PegPoller, kraken_ticker_fetcher
from trader_core.models import PAIR_ARCUS_HL, PAIR_HL_LIGHTER, TradeIntent
from trader_core.peg_feed import (KRAKEN_SOURCE, PEG_POLL_MS, PegFeed, PegParseError, kraken_ticker_query,
                                  parse_kraken_ticker)
from trader_core.risk import PortfolioState, RejectCode, RiskEngine, RiskLimits

D = Decimal


def _row(bid: str, ask: str) -> dict:
    return {"a": [ask, "1", "1.000"], "b": [bid, "1", "1.000"], "c": [bid, "10.0"], "v": ["1", "1"],
            "p": [bid, bid], "t": [1, 1], "l": [bid, bid], "h": [ask, ask], "o": bid}


def _body(usdc=("0.99970", "0.99980"), usdt=("0.99865", "0.99874"), usdg=("0.9999", "1.0000"),
          usdt_key: str = "USDTZUSD") -> dict:
    result = {}
    for key, v in (("USDCUSD", usdc), (usdt_key, usdt), ("USDGUSD", usdg)):
        if v is not None:
            result[key] = _row(*v)
    return {"error": [], "result": result}


# ------------------------------------------------------------------------------------------------- parsing
def test_parse_real_shaped_body_mid_decimal_and_internal_keys() -> None:
    body = loads(__import__("json").dumps(_body()))                       # JSON round trip, Decimal parse
    p = parse_kraken_ticker(body, T0)
    assert p.problems == () and p.state is not None and p.state.ts_ms == T0 and p.state.source == KRAKEN_SOURCE
    px = p.state.prices_usd
    assert px["USDC"] == D("0.99975") and px["USDT"] == D("0.998695") and px["USDG"] == D("0.99995")
    assert all(isinstance(v, Decimal) for v in px.values())


def test_usdt_altname_key_also_accepted() -> None:
    p = parse_kraken_ticker(_body(usdt_key="USDTUSD"), T0)
    assert p.state is not None and "USDT" in p.state.prices_usd


def test_query_uses_altnames() -> None:
    assert kraken_ticker_query() == "USDCUSD,USDTUSD,USDGUSD"
    assert kraken_ticker_query(("USDG",)) == "USDGUSD"


@pytest.mark.parametrize("body", [None, [], {"error": ["EQuery:Unknown asset pair"]}, {"error": []},
                                  {"error": [], "result": []}])
def test_unusable_body_raises(body) -> None:  # noqa: ANN001
    with pytest.raises(PegParseError):
        parse_kraken_ticker(body, T0)


@pytest.mark.parametrize("usdg,why", [
    (("1.0001", "0.9999"), "crossed"),
    (("0.9950", "1.0050"), "spread"),
    (("0", "1"), "non-positive"),
    (("x", "1"), "unparseable"),
])
def test_bad_rows_are_dropped_never_defaulted(usdg, why: str) -> None:  # noqa: ANN001
    p = parse_kraken_ticker(_body(usdg=usdg), T0)
    assert p.state is not None and "USDG" not in p.state.prices_usd          # never a fabricated 1.0
    assert any(why in x and x.startswith("USDG") for x in p.problems), p.problems


def test_missing_pair_reported_and_all_missing_gives_no_state() -> None:
    p = parse_kraken_ticker(_body(usdg=None), T0)
    assert p.state is not None and set(p.state.prices_usd) == {"USDC", "USDT"} and "USDG" in p.problems[0]
    empty = parse_kraken_ticker({"error": [], "result": {}}, T0)
    assert empty.state is None and len(empty.problems) == 3


def test_row_without_a_b_arrays() -> None:
    body = _body()
    body["result"]["USDCUSD"] = {"c": ["1", "1"]}
    p = parse_kraken_ticker(body, T0)
    assert "USDC" not in p.state.prices_usd and "missing a/b" in p.problems[0]


# ------------------------------------------------------------------------------------------------- PegFeed
def test_feed_good_degraded_recovered_cycle() -> None:
    f = PegFeed()
    assert f.due(0)
    f.on_body(_body(), T0)
    assert not f.degraded and f.successes == 1 and f.next_poll_ms == T0 + PEG_POLL_MS == T0 + 30_000
    assert not f.due(T0 + 29_999) and f.due(T0 + 30_000)
    good = f.snapshot()
    f.on_failure("ClientConnectorError: boom", T0 + 30_000)
    assert f.degraded and f.snapshot() is good and f.consecutive_failures == 1     # last good kept (ages out in risk)
    assert f.events[-1][1:3] == ("WARNING", "peg_degraded") and "boom" in f.events[-1][3]
    f.on_body({"error": ["EService:Unavailable"]}, T0 + 60_000)
    assert f.degraded and f.failures == 2 and "Unavailable" in f.degraded_reason
    f.on_body(_body(), T0 + 90_000)
    assert not f.degraded and f.consecutive_failures == 0 and f.snapshot().ts_ms == T0 + 90_000
    assert f.events[-1][1:3] == ("INFO", "peg_recovered")


def test_feed_partial_snapshot_missing_required_coin_is_degraded() -> None:
    f = PegFeed()
    f.on_body(_body(usdg=None), T0)
    assert f.degraded and "USDG" in f.degraded_reason and "USDG" not in f.snapshot().prices_usd


def test_feed_usdt_problem_alone_degrades_but_keeps_required() -> None:
    f = PegFeed()
    f.on_body(_body(usdt=("1.1", "0.9")), T0)                                # crossed USDT row
    assert f.degraded and set(f.snapshot().prices_usd) == {"USDC", "USDG"}


# ------------------------------------------------------------------------------------------------- poller (no net)
def test_poller_with_fake_fetch_success_and_exception() -> None:
    clock = FakeClock(T0)
    feed = PegFeed()
    seen: list[tuple[str, str]] = []
    bodies: list = [_body(), RuntimeError("dns down"), _body()]

    async def fetch():  # noqa: ANN202
        b = bodies.pop(0)
        if isinstance(b, Exception):
            raise b
        return b

    poller = PegPoller(feed, clock, fetch=fetch, event_tap=lambda lvl, kind, d: seen.append((lvl, kind)))

    async def go() -> None:
        await poller.poll_once()
        clock.advance(30_000)
        await poller.poll_once()
        clock.advance(30_000)
        await poller.poll_once()
    asyncio.run(go())
    assert seen == [("WARNING", "peg_degraded"), ("INFO", "peg_recovered")]
    assert feed.successes == 2 and feed.failures == 1 and not feed.degraded


def test_poller_run_polls_on_cadence_until_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    import trader_core.live_transport as lt
    monkeypatch.setattr(lt, "RECV_POLL_MS", 5)
    clock = FakeClock(T0)
    feed = PegFeed(poll_ms=30_000)
    calls: list[int] = []

    async def fetch():  # noqa: ANN202
        calls.append(clock.now_ms())
        return _body()

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(PegPoller(feed, clock, fetch=fetch).run(stop))
        await asyncio.sleep(0.05)
        clock.advance(10_000)
        await asyncio.sleep(0.05)
        clock.advance(20_000)
        await asyncio.sleep(0.2)
        stop.set()
        await asyncio.wait_for(task, 2)
    asyncio.run(go())
    assert calls == [T0, T0 + 30_000]


def test_default_fetcher_targets_public_kraken_ticker_only() -> None:
    f = kraken_ticker_fetcher()
    url = f.__closure__[0].cell_contents if f.__closure__ else ""
    assert url == "https://api.kraken.com/0/public/Ticker?pair=USDCUSD,USDTUSD,USDGUSD"


# ------------------------------------------------------------------------------------------------- risk wiring
def _intent(pair=PAIR_ARCUS_HL, buy=A, sell=H) -> TradeIntent:
    return TradeIntent("i-peg", "BTC", pair, buy, sell, D(500), D(500), D(2), D(1), T0)


def test_risk_engine_uses_feed_snapshot(world: World) -> None:
    eng = RiskEngine(RiskLimits(max_stablecoin_depeg_bps=D(30), require_peg_data=True), world.registry)
    st, f = world.agg.state(), PegFeed()
    assert RejectCode.STABLECOIN_DEPEG.value in eng.evaluate(_intent(), st, PortfolioState(), f.snapshot()).reject_reasons
    f.on_body(_body(), T0)
    assert eng.evaluate(_intent(), st, PortfolioState(), f.snapshot()).approved
    f.on_body(_body(usdg=("0.9955", "0.9960")), T0)                         # USDG ~42 bps below 1 USD
    d = eng.evaluate(_intent(), st, PortfolioState(), f.snapshot())
    assert not d.approved and RejectCode.STABLECOIN_DEPEG.value in d.reject_reasons and "USDG" in " ".join(d.details)


def test_usdt_depeg_is_irrelevant_to_usdc_usdg_pairs(world: World) -> None:
    eng = RiskEngine(RiskLimits(max_stablecoin_depeg_bps=D(30), require_peg_data=True), world.registry)
    f = PegFeed()
    f.on_body(_body(usdt=("0.9700", "0.9701")), T0)                          # USDT 3% off: nobody settles in it
    assert eng.evaluate(_intent(), world.agg.state(), PortfolioState(), f.snapshot()).approved


def test_same_collateral_pair_ignores_peg_and_failed_feed_ages_out(world: World) -> None:
    eng = RiskEngine(RiskLimits(require_peg_data=True, max_peg_age_ms=60_000), world.registry)
    f = PegFeed()
    st = world.agg.state()
    assert eng.evaluate(_intent(PAIR_HL_LIGHTER, H, L), st, PortfolioState(), f.snapshot()).approved   # USDC/USDC
    f.on_body(_body(), T0 - 60_001)
    f.on_failure("timeout", T0)
    d = eng.evaluate(_intent(), st, PortfolioState(), f.snapshot())
    assert f.degraded and not d.approved and "age" in d.details[0]
