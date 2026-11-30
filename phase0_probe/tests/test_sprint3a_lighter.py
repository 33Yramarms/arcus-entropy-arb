"""Sprint 3A — Lighter book continuity (begin_nonce), per-market resubscribe, native ping only, single-venue fault
isolation, three-venue alignment and the no-look-ahead walk-forward back-test."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import pathlib
import random
from decimal import Decimal

import pytest

from phase0_probe import lighter_feed as lf
from phase0_probe.backtest import Params, decide, grid, simulate
from phase0_probe.book import BookIntegrityError, OrderBook
from phase0_probe.dec import D, loads
from phase0_probe.feeds import Backoff
from phase0_probe.funding import align_hourly
from phase0_probe.lighter import (FPM_CLASS, LIGHTER_FEE_TIERS, LIGHTER_WS, funding_row_hourly, parse_lighter,
                                  rwa_types_from_docs, tradable, ws_funding_pct_to_hourly)
from phase0_probe.lighter_book import LighterNonceGap, lighter_apply_snapshot, lighter_apply_update
from phase0_probe.lighter_feed import LighterFeed, ResubscribeStorm
from phase0_probe.supervisor import TaskHealth, supervise
from phase0_probe.three_venue_backtest import capital_per_notional, round_trip, walk_forward
from phase0_probe.three_venues import VenueMarket, align, name_variant_candidates, overlap_row, overlaps

ROOT = pathlib.Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "tests" / "fixtures" / "lighter_ws_sample_trimmed.jsonl"
H = 3_600_000
T0 = 1_796_000_400_000 // H * H


def lv(*pairs: tuple[str, str]) -> list[dict[str, str]]:
    return [{"price": p, "size": s} for p, s in pairs]


def snap(nonce: int, bids: list, asks: list) -> dict:
    return {"code": 0, "bids": bids, "asks": asks, "offset": 5, "nonce": nonce, "begin_nonce": 0,
            "last_updated_at": 1_796_058_509_919_409}


def upd(begin: int, nonce: int, bids: list | None = None, asks: list | None = None, offset: int = 7) -> dict:
    return {"code": 0, "bids": bids or [], "asks": asks or [], "offset": offset, "nonce": nonce, "begin_nonce": begin,
            "last_updated_at": 1_796_058_509_973_283}


def frame(typ: str, mid: int, ob: dict, ts: int = 1_796_058_510_000) -> dict:
    return {"channel": f"order_book:{mid}", "type": typ, "order_book": ob, "offset": ob["offset"], "timestamp": ts}


# --------------------------------------------------------------------------------------------- book continuity
def test_snapshot_then_contiguous_updates_and_zero_size_removal() -> None:
    b = OrderBook("lighter", "BTC")
    lighter_apply_snapshot(b, 1, snap(100, lv(("100.0", "1"), ("99.5", "2")), lv(("100.5", "3"))), 1000, 999)
    assert b.ready and b.last_seq == 100 and b.best_bid() == D("100.0") and isinstance(b.best_bid(), Decimal)
    lighter_apply_update(b, 1, upd(100, 180, bids=lv(("100.0", "0"), ("99.8", "4"))), 1050, 1049)
    assert b.last_seq == 180 and b.best_bid() == D("99.8") and D("100.0") not in b.bids
    # offset jumping wildly (API-server counter) is irrelevant as long as the nonce chain holds
    lighter_apply_update(b, 1, upd(180, 181, asks=lv(("100.4", "1")), offset=9_999_999), 1100, 1099)
    assert b.best_ask() == D("100.4") and b.valid


def test_nonce_gap_invalidates_and_raises_before_touching_levels() -> None:
    b = OrderBook("lighter", "BTC")
    lighter_apply_snapshot(b, 1, snap(100, lv(("100", "1")), lv(("101", "1"))), 1000, 999)
    with pytest.raises(LighterNonceGap) as ei:
        lighter_apply_update(b, 1, upd(101, 150, bids=lv(("100.9", "5"))), 1050, 1049)   # begin 101 != prev 100
    assert ei.value.expected == 100 and ei.value.got == 101
    assert not b.valid and not b.bids and b.last_seq is None


def test_offset_continuity_is_not_used() -> None:
    """Same offset / offset going backwards but correct begin_nonce -> accepted; correct offset +1 but wrong
    begin_nonce -> gap."""
    b = OrderBook("lighter", "ETH")
    lighter_apply_snapshot(b, 0, snap(10, lv(("10", "1")), lv(("11", "1"))) | {"offset": 50}, 1, 1)
    lighter_apply_update(b, 0, upd(10, 12, offset=3), 2, 2)
    with pytest.raises(LighterNonceGap):
        lighter_apply_update(b, 0, upd(13, 14, offset=4), 3, 3)


def test_update_before_snapshot_and_bad_payloads() -> None:
    b = OrderBook("lighter", "ETH")
    with pytest.raises(LighterNonceGap):
        lighter_apply_update(b, 0, upd(1, 2), 1, 1)
    lighter_apply_snapshot(b, 0, snap(10, lv(("10", "1")), lv(("11", "1"))), 1, 1)
    with pytest.raises(BookIntegrityError):                     # crossed after update
        lighter_apply_update(b, 0, upd(10, 11, bids=lv(("12", "1"))), 2, 2)
    b2 = OrderBook("lighter", "ETH")
    with pytest.raises(TypeError):
        lighter_apply_snapshot(b2, 0, snap(10, [], []) | {"nonce": "10"}, 1, 1)


def test_real_captured_ws_sample_replays_without_gaps() -> None:
    """tests/fixtures/lighter_ws_sample_trimmed.jsonl: trimmed live capture of 2026-12-01 (top-25 snapshot levels,
    first 60 book updates per market). Snapshot begin_nonce = 0, every update chains."""
    msgs = [loads(json.loads(line)["raw"]) for line in SAMPLE.read_text().splitlines() if line.strip()]
    events: list[tuple] = []
    f = LighterFeed({1: "BTC", 110: "NVDA"}, lambda *a: events.append(a))
    sends = []
    for i, m in enumerate(msgs):
        sends += f.handle(m, 1_000_000 + i)
    for st in f.markets.values():
        assert st.updates > 50 and st.gaps == 0 and st.book.ready
        assert st.book.best_bid() < st.book.best_ask()
        assert st.trade_frames > 0 and st.stats_frames > 0 and st.index_price is not None
    assert sends == [] and f.stats.gaps == 0
    snaps = [m for m in msgs if m.get("type") == "subscribed/order_book"]
    assert snaps and all(m["order_book"]["begin_nonce"] == 0 for m in snaps)


# --------------------------------------------------------------------------------------------- feed behaviour
def _feed() -> tuple[LighterFeed, list]:
    ev: list = []
    f = LighterFeed({1: "BTC", 110: "NVDA"}, lambda *a: ev.append(a))
    f.handle(frame("subscribed/order_book", 1, snap(100, lv(("100", "1")), lv(("101", "1")))), 1)
    f.handle(frame("subscribed/order_book", 110, snap(200, lv(("150", "1")), lv(("151", "1")))), 1)
    return f, ev


def test_gap_resubscribes_only_that_market_and_drops_until_new_snapshot() -> None:
    f, ev = _feed()
    out = f.handle(frame("update/order_book", 1, upd(999, 1000)), 10)
    assert out == [{"type": "unsubscribe", "channel": "order_book/1"}, {"type": "subscribe", "channel": "order_book/1"}]
    btc, nvda = f.markets[1], f.markets[110]
    assert not btc.book.valid and btc.awaiting_snapshot and btc.gaps == 1 and btc.resubscribes == 1
    assert nvda.book.ready and nvda.gaps == 0                          # the other market is untouched
    assert f.handle(frame("update/order_book", 110, upd(200, 201, bids=lv(("150.5", "2")))), 11) == []
    assert nvda.book.best_bid() == D("150.5")
    assert f.handle(frame("update/order_book", 1, upd(1000, 1001)), 12) == []      # in-flight update dropped
    assert btc.dropped_while_resyncing == 1 and not btc.book.valid
    f.handle(frame("subscribed/order_book", 1, snap(2000, lv(("99", "1")), lv(("100", "1")))), 13)
    assert btc.book.ready and btc.book.last_seq == 2000 and not btc.awaiting_snapshot
    f.handle(frame("update/order_book", 1, upd(2000, 2001)), 14)
    assert btc.updates == 1 and any(e[2] == "resubscribe" for e in ev)


def test_malformed_payload_resyncs_market_instead_of_crashing() -> None:
    f, _ = _feed()
    bad = upd(100, 101, bids=[{"price": "abc", "size": "1"}])
    out = f.handle(frame("update/order_book", 1, bad), 5)
    assert out[1] == {"type": "subscribe", "channel": "order_book/1"} and f.stats.extra["payload_errors"] == 1
    assert f.markets[110].book.ready


def test_resubscribe_storm_forces_reconnect() -> None:
    f, _ = _feed()
    with pytest.raises(ResubscribeStorm):
        for i in range(lf.RESUB_LIMIT + 1):
            f.handle(frame("subscribed/order_book", 1, snap(10 * i + 1, lv(("1", "1")), lv(("2", "1")))), i)
            f.handle(frame("update/order_book", 1, upd(-5, 9)), i)


def test_server_error_frames_and_unknown_channels_are_harmless() -> None:
    f, ev = _feed()
    assert f.handle({"error": {"code": 30003, "message": "Already Subscribed to : order_book:1"}}, 1) == []
    assert f.handle({"type": "unsubscribed", "channel": "order_book:1"}, 1) == []
    assert f.handle({"type": "connected", "session_id": "x"}, 1) == []
    assert f.handle(frame("update/order_book", 77, upd(1, 2)), 1) == []          # not our market
    assert f.stats.extra["server_errors"] == 1 and any(e[2] == "server_error" for e in ev)


def test_market_stats_funding_percent_to_fraction_and_trade_only_counted() -> None:
    f, _ = _feed()
    f.handle({"channel": "market_stats:1", "type": "update/market_stats", "market_stats": {
        "index_price": "58917.9", "mark_price": "58901.1", "current_funding_rate": "0.0012", "funding_rate": "-0.0022"}}, 1)
    st = f.markets[1]
    assert st.funding_current_hourly == D("0.000012") and st.funding_last_hourly == D("-0.000022")
    assert st.index_price == D("58917.9")
    f.handle({"channel": "trade:1", "type": "update/trade", "nonce": 5}, 2)
    assert st.trade_frames == 1


def test_keepalive_is_native_ping_frames_only() -> None:
    f, _ = _feed()
    msgs = f.subscribe_messages() + f.handle(frame("update/order_book", 1, upd(1, 2)), 3)
    assert all(m["type"] in ("subscribe", "unsubscribe") for m in msgs)
    assert len(f.subscribe_messages()) == 6 and {m["channel"] for m in f.subscribe_messages()} == {
        "order_book/1", "trade/1", "market_stats/1", "order_book/110", "trade/110", "market_stats/110"}
    src = (ROOT / "src" / "phase0_probe" / "lighter_feed.py").read_text()
    assert "ping_interval=PING_INTERVAL_S" in src and "ping_interval=None" not in src
    assert '"type": "ping"' not in src.replace('``{"type": "ping"}``', "")
    assert 0 < lf.PING_INTERVAL_S < 120 and lf.PING_TIMEOUT_S > 0                # server closes after 120 s silence
    assert LIGHTER_WS.endswith("/stream?readonly=true")


def test_session_sends_subscriptions_and_no_json_ping(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drive ``_session`` against a fake socket: capture connect kwargs + every text frame sent."""
    sent: list[str] = []
    kwargs: dict = {}
    stop = asyncio.Event()
    frames = [json.dumps(frame("subscribed/order_book", 1, snap(5, lv(("1", "1")), lv(("2", "1"))))),
              json.dumps(frame("update/order_book", 1, upd(6, 7)))]                 # gap -> resubscribe

    class FakeWS:
        async def __aenter__(self) -> "FakeWS":
            return self

        async def __aexit__(self, *a: object) -> None:
            return None

        async def send(self, text: str) -> None:
            sent.append(text)

        async def recv(self) -> str:
            if frames:
                return frames.pop(0)
            stop.set()
            await asyncio.sleep(0)
            return json.dumps({"type": "connected"})

    def fake_connect(url: str, **kw: object) -> FakeWS:
        kwargs.update(kw, url=url)
        return FakeWS()

    monkeypatch.setattr(lf.websockets, "connect", fake_connect)
    f = LighterFeed({1: "BTC"}, lambda *a: None, channels=("order_book",))
    asyncio.run(f._session(stop))
    assert kwargs["ping_interval"] == lf.PING_INTERVAL_S and kwargs["ping_timeout"] == lf.PING_TIMEOUT_S
    assert [json.loads(s) for s in sent] == [{"type": "subscribe", "channel": "order_book/1"},
                                             {"type": "unsubscribe", "channel": "order_book/1"},
                                             {"type": "subscribe", "channel": "order_book/1"}]
    assert not any("ping" in s for s in sent)


# --------------------------------------------------------------------------------------------- fault isolation
def test_one_venue_crashing_never_stops_the_others() -> None:
    async def scenario() -> tuple[int, int, TaskHealth, list]:
        stop = asyncio.Event()
        ev: list = []
        crashed_books = OrderBook("lighter", "BTC")
        crashed_books.valid = True
        counter = {"lighter": 0, "arcus": 0}

        async def bad_lighter() -> None:
            counter["lighter"] += 1
            crashed_books.valid = True
            raise RuntimeError("simulated Lighter outage")

        async def good_arcus() -> None:
            while not stop.is_set():
                counter["arcus"] += 1
                await asyncio.sleep(0.001)

        h = TaskHealth()
        fast = Backoff(base_ms=1, cap_ms=2, rng=random.Random(1))
        t1 = asyncio.create_task(supervise("lighter", bad_lighter, stop, lambda *a: ev.append(a), health=h,
                                           venue="lighter", on_crash=crashed_books.invalidate, backoff=fast))
        t2 = asyncio.create_task(supervise("arcus:BTC", good_arcus, stop, lambda *a: None, health=TaskHealth(),
                                           venue="arcus"))
        await asyncio.sleep(0.15)
        assert not t1.done() and not t2.done()
        assert not crashed_books.valid                                      # crash invalidated Lighter's book
        stop.set()
        await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2)
        return counter["lighter"], counter["arcus"], h, ev

    n_l, n_a, h, ev = asyncio.run(scenario())
    assert n_l >= 3 and h.crashes == n_l and n_a > 20
    assert all(e[0] == "lighter" and e[2] == "task_crash" for e in ev)


def test_lighter_feed_run_reconnects_with_backoff_on_conn_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}
    stop = asyncio.Event()

    def boom(url: str, **kw: object) -> None:
        calls["n"] += 1
        if calls["n"] >= 3:
            stop.set()
        raise OSError("network down")

    monkeypatch.setattr(lf.websockets, "connect", boom)
    f = LighterFeed({1: "BTC"}, lambda *a: None)
    f.backoff = Backoff(base_ms=1, cap_ms=2, rng=random.Random(0))
    asyncio.run(asyncio.wait_for(f.run(stop), timeout=5))
    assert calls["n"] == 3 and f.stats.reconnects == 2 and not f.markets[1].book.valid


# --------------------------------------------------------------------------------------------- REST parsing
OBD = {"code": 200, "order_book_details": [
    {"symbol": "BTC", "market_id": 1, "market_type": "perp", "status": "active", "maker_fee": "0.0000",
     "taker_fee": "0.0000", "min_base_amount": "0.00007", "min_quote_amount": "10.000000", "size_decimals": 5,
     "price_decimals": 1, "multiplier": "1.000000000000000000", "quote_multiplier": 1,
     "default_initial_margin_fraction": 500, "min_initial_margin_fraction": 200, "maintenance_margin_fraction": 120,
     "funding_premium_multiplier": 100, "base_interest_rate": "0.0100", "mark_price": "58949.0",
     "index_price": "58966.4", "open_interest_usd": "1", "is_frozen": False, "market_deployer": "lighter",
     "market_config": {"trading_hours": "", "hidden": False}},
    {"symbol": "NVDA", "market_id": 110, "market_type": "perp", "status": "active", "maker_fee": "0.0000",
     "taker_fee": "0.0000", "min_base_amount": "0.025", "min_quote_amount": "10.000000", "size_decimals": 3,
     "price_decimals": 3, "multiplier": "1.000000000000000000", "default_initial_margin_fraction": 666,
     "min_initial_margin_fraction": 500, "maintenance_margin_fraction": 300, "funding_premium_multiplier": 50,
     "mark_price": "151.129", "index_price": "150.994", "market_config": {}},
    {"symbol": "NEWRWA", "market_id": 300, "market_type": "perp", "status": "inactive", "maker_fee": "0", "taker_fee": "0",
     "min_base_amount": "1", "min_quote_amount": "10", "size_decimals": 0, "price_decimals": 2,
     "default_initial_margin_fraction": 1000, "min_initial_margin_fraction": 1000, "maintenance_margin_fraction": 500,
     "funding_premium_multiplier": 50, "market_config": {}}]}


def test_parse_lighter_units_and_classes() -> None:
    docs = rwa_types_from_docs(ROOT / "docs_snapshot" / "lighter" / "trading_real-world-assets-rwas_market-specifications.md")
    assert docs["NVDA"] == "equity" and docs["DRAM"] == "index" and docs["SPY"] == "etf" and docs["GEV"] == "equity"
    ms = {m.symbol: m for m in parse_lighter(OBD, docs)}
    btc, nv, new = ms["BTC"], ms["NVDA"], ms["NEWRWA"]
    assert btc.max_leverage == D(50) and btc.default_leverage == D(20) and btc.min_imf == D("0.02")   # docs: 50x / 2 %
    assert btc.asset_class == "crypto" and btc.class_source == "funding_premium_multiplier"
    assert nv.asset_class == "equity" and nv.class_source == "docs_rwa_table" and nv.max_leverage == D(20)
    assert new.asset_class == "rwa" and not tradable(new) and tradable(btc)
    assert btc.amount_step == D("0.00001") and btc.price_step == D("0.1") and btc.min_quote_amount == D(10)
    assert FPM_CLASS[1] == "preipo_prelaunch"


def test_funding_row_sign_units_and_timestamp() -> None:
    assert funding_row_hourly({"timestamp": 1796058000, "value": "0.7", "rate": "0.0012", "direction": "long"}) == \
        (1_796_058_000_000, D("0.000012"))
    assert funding_row_hourly({"timestamp": 1796058000, "value": "0.00001413", "rate": "0.0022",
                               "direction": "short"})[1] == D("-0.000022")          # == WS funding_rate "-0.0022"
    with pytest.raises(ValueError):
        funding_row_hourly({"timestamp": 1, "value": "0", "rate": "0", "direction": "up"})
    assert ws_funding_pct_to_hourly("-0.0022") == D("-0.000022") and ws_funding_pct_to_hourly(None) is None


def test_fee_tiers_match_docs() -> None:
    s, p = LIGHTER_FEE_TIERS["standard"], LIGHTER_FEE_TIERS["premium"]
    assert (s["maker"], s["taker"], s["taker_latency_ms"]) == (D(0), D(0), 300)
    assert (p["maker"] * 10_000, p["taker"] * 10_000, p["taker_latency_ms"]) == (D("0.4"), D("2.8"), 140)


# --------------------------------------------------------------------------------------------- 3-venue alignment
def vm(venue: str, base: str, cls: str, px: str, f: str | None = None) -> VenueMarket:
    return VenueMarket(venue, base, base, cls, "q", D(px), D(px), D(10), None, D(0), D(0),
                       D(f) if f else None, D(10))


def test_three_venue_overlaps_classes_and_mismatch_guard() -> None:
    by = align([vm("arcus", "BTC", "crypto", "59000"), vm("hl_core", "BTC", "crypto", "59070"),
                vm("lighter", "BTC", "crypto", "59071"),
                vm("arcus", "NVDA", "equity", "151.68"), vm("hl_io", "NVDA", "rwa_io", "151.73"),
                vm("lighter", "NVDA", "equity", "151.71"),
                vm("hl_core", "ETH", "crypto", "1636"), vm("lighter", "ETH", "crypto", "1637"),
                vm("arcus", "QNT", "equity", "50"), vm("lighter", "QNT", "crypto", "70"),
                vm("arcus", "KPEPE", "crypto", "0.004"), vm("lighter", "1000PEPE", "crypto", "0.004"),
                vm("arcus", "TSLA", "equity", "408"), vm("hl_io", "SOXL", "rwa_io", "50")])
    sets = overlaps(by)
    assert sets["arcus_lighter"] == ["BTC", "NVDA", "QNT"]                 # TSLA: Arcus only
    assert sets["hl_lighter"] == ["BTC", "ETH", "NVDA"] and sets["io_lighter"] == ["NVDA"]
    assert sets["arcus_hl_lighter"] == ["BTC", "NVDA"] and sets["arcus_hl_control"] == ["BTC", "NVDA"]
    r = overlap_row("BTC", by["BTC"])
    assert r["hl_leg"] == "hl_core" and r["group"] == "crypto" and not r["price_mismatch"]
    assert r["oracle_arcus_vs_lighter_bps"] == (D(59000) - D(59071)) / D(59071) * 10_000
    n = overlap_row("NVDA", by["NVDA"])
    assert n["hl_leg"] == "hl_io" and n["class"] == "equity" and n["group"] == "us_equity_etf"
    q = overlap_row("QNT", by["QNT"])
    assert q["price_mismatch"] and q["class_conflict"]                   # 2857 bps apart + crypto vs equity
    cand = name_variant_candidates(by)
    assert cand and cand[0]["a"] == "1000PEPE" and cand[0]["merged"] is False
    assert "1000PEPE" not in sets["arcus_lighter"] and "KPEPE" not in sets["arcus_lighter"]


# --------------------------------------------------------------------------------------------- back-test
def _rows(n: int, seed: int) -> list[tuple[int, Decimal, Decimal]]:
    rng = random.Random(seed)
    return [(T0 + i * H, D(rng.randint(-30, 30)) / D(1_000_000), D(rng.randint(-40, 60)) / D(1_000_000))
            for i in range(n)]


def test_three_venue_alignment_of_lighter_seconds_with_arcus_us_and_hl_ms() -> None:
    lighter = [funding_row_hourly({"timestamp": (T0 + i * H) // 1000, "value": "0", "rate": "0.0012",
                                   "direction": "long"}) for i in range(3)]
    hl = [(T0 + i * H + 7, D("0.00001")) for i in range(1, 4)]                 # HL stamps a few ms after the hour
    rows = align_hourly(hl, lighter)
    assert [t for t, _, _ in rows] == [T0 + H, T0 + 2 * H] and rows[0][2] == D("0.000012")


def test_no_lookahead_future_rates_never_change_past_decisions() -> None:
    rows = _rows(240, 7)
    p = Params("A", 3, D("0.12"), D(0))
    base = simulate(rows, p, D("0.0002"))
    j = 150
    tampered = rows[:j] + [(t, a * 50, b * -50) for t, a, b in rows[j:]]
    alt = simulate(tampered, p, D("0.0002"))
    ev_b = [e for e in base.events if e[0] <= j]
    ev_a = [e for e in alt.events if e[0] <= j]
    assert ev_b == ev_a                                           # decisions up to j identical (j uses diff < j)
    with pytest.raises(AssertionError):
        decide(5, [r[0] for r in rows], [b - a for _, a, b in rows][:6], 0, p, lambda _t: True)


def test_walk_forward_params_depend_on_in_sample_only() -> None:
    data = {"X": _rows(200, 1), "Y": _rows(200, 2)}
    cap = {"X": capital_per_notional(D("0.05"), D("0.02")), "Y": capital_per_notional(D("0.1"), D("0.05"))}
    rt = {"X": round_trip(D(0), D(0), D(2)), "Y": round_trip(D(0), D(0), D(2))}
    wf = walk_forward(data, cap, rt, ("A",))
    tampered = {s: r[:100] + [(t, b, a) for t, a, b in r[100:]] for s, r in data.items()}   # swap OOS legs
    wf2 = walk_forward(tampered, cap, rt, ("A",))
    assert wf["in_sample"]["params"] == wf2["in_sample"]["params"]
    assert wf["split"]["X"] == {"in_sample_h": 100, "out_of_sample_h": 100, "oos_first_hour_ms": T0 + 100 * H}
    oos = wf["out_of_sample"]["portfolio"]
    assert {"roe_annualized_pct_capital_always_allocated", "avg_holding_h", "reversals",
            "median_breakeven_h_in_position"} <= set(oos)
    assert len([p for p in grid() if p.strategy == "A"]) == 16


def test_cost_model_tiers_and_capital() -> None:
    assert round_trip(D(0), D(0), D("2.0")) == D("0.0002")                   # a) 0.0 bps + 2.0 bps
    assert round_trip(D(0), D(0), D("4.0")) == D("0.0004")
    assert round_trip(D("0.00015"), D(0), D("2.0")) * 10_000 == D("5.0")   # Arcus crypto maker 1.5 bp per side
    assert capital_per_notional(D("0.075"), D("0.05")) == D("0.1875")
    spec = importlib.util.spec_from_file_location("bt3", ROOT / "scripts" / "backtest_three_venues_funding.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    rec = {"arcus": {"maker_fee": D(0), "taker_fee": D("0.000225")}, "hl": {"maker_fee": D("0.00003"),
                                                                            "taker_fee": D("0.00009")},
           "lighter": {"maker_fee": D(0), "taker_fee": D(0)}}
    a = mod.tiers_for("arcus_lighter", rec)
    assert [v * 10_000 for v in a.values()] == [D("2.0"), D("4.0"), D("2.8"), D("7.6")]
    b = mod.tiers_for("hl_lighter", rec)
    assert [v * 10_000 for v in b.values()] == [D("2.6"), D("3.8"), D("5.8"), D("8.2")]


# --------------------------------------------------------------------------------------------- static guard scope
def test_static_guard_scans_the_new_modules() -> None:
    spec = importlib.util.spec_from_file_location("static_guard", ROOT / "tests" / "test_discovery_and_static.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    names = {p.name for p in mod.CODE}
    new = {"lighter.py", "lighter_book.py", "lighter_feed.py", "supervisor.py", "three_venues.py",
           "three_venue_backtest.py", "discover_three_venues.py", "backtest_three_venues_funding.py",
           "probe_three_venues_latency.py"}
    assert new <= names                                   # float / signing / trade-tape guards cover them
    for path in mod.CODE:
        if path.name in new:
            text = path.read_text()
            assert "last_trade_price" not in text and "sendTx" not in text and "SignerClient" not in text, path
