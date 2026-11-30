"""Sprint 5A (2): live-book paper engine (LivePaperSession) and scripts/run_live_paper.py — OFFLINE: scripted /
recorded frames, FakeClock, fake websockets and fake REST fetchers. Nothing here touches the network."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from conftest import A, L, T0, World, arcus_book, arcus_delta, hl_snap, ladder, lighter_snap, lighter_upd
from test_paper_exchange import Env
from trader_core import live_transport as lt
from trader_core.clock import SystemClock
from trader_core.evaluator import EvaluatorConfig
from trader_core.live_paper import LIVE_DISCLAIMER, MAKER_TIMEOUT_REASON, LivePaperConfig, LivePaperSession, to_markdown
from trader_core.models import PAIR_ARCUS_HL, ExecutionMode, Side
from trader_core.oms import MemoryOmsStore, OrderSnapshot, OrderStatus, TimeInForce
from trader_core.risk import RiskLimits

D = Decimal
ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_live_paper.py"
LABEL = "LIVE-BOOK PAPER / SIMULATED"


def _script():  # noqa: ANN202
    spec = importlib.util.spec_from_file_location("run_live_paper", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["run_live_paper"] = mod
    spec.loader.exec_module(mod)
    return mod


# ------------------------------------------------------------------ engine on scripted live-like books
def _session(mode: ExecutionMode, **cfg: Any) -> tuple[World, LivePaperSession]:
    w = World()
    ev = EvaluatorConfig(execution_modes=(mode,))
    c = LivePaperConfig(**{"hold_ms": 4_000, "every_ms": 6_000, "warmup_ms": 1_000, "basis_min_samples": 1,
                           "pairs": (PAIR_ARCUS_HL,), **cfg})
    return w, LivePaperSession(w.clock, w.registry, w.agg, MemoryOmsStore(), evaluator=ev, limits=RiskLimits(),
                               config=c)


def _drive(w: World, s: LivePaperSession, ms: int, drain_ms: int = 20_000) -> None:
    end, last_tick = w.clock.now_ms() + ms, w.clock.now_ms()
    drain_end = None
    while True:
        now = w.clock.now_ms()
        if now - last_tick >= 250:
            w.tick_arcus()
            w.tick_hl()
            w.tick_lighter()
            last_tick = now
        s.step()
        if drain_end is None and now >= end:
            s.begin_drain()
            drain_end = now + drain_ms
        if drain_end is not None and (s.drained() or now >= drain_end):
            return
        w.clock.set(min(s.next_wake_ms(5), last_tick + 250))


def test_dual_taker_session_report_is_labelled_and_separates_theory_from_simulation() -> None:
    w, s = _session(ExecutionMode.DUAL_TAKER)
    _drive(w, s, 20_000)
    rep = s.finalize(mode="dual_taker", notes=["test"])
    assert rep["label"] == LABEL and rep["disclaimer"] == LIVE_DISCLAIMER and "SIMULATED" in rep["disclaimer"]
    assert rep["intents"]["approved"] >= 2 and rep["groups"]["by_status"].get("CLOSED", 0) >= 2
    assert {k for k in rep if k.startswith("theoretical_")} and {k for k in rep if k.startswith("simulated_")}
    assert not any(k.startswith(("profit", "pnl", "real")) for k in rep)
    st = rep["live_book_stats"]
    assert st["maker_primary_orders"] == 0 and st["maker_timeout_cancel_rate"] is None
    assert st["partial_fill_rate"] == rep["partial_fill_rate"]
    assert rep["risk"]["net_loss_streak"] == s.risk.consecutive_losses
    assert len(rep["risk"]["round_trips_net_usd"]) == rep["groups"]["by_status"]["CLOSED"]
    md = to_markdown(rep)
    assert md.startswith(f"# Live-book paper report ({LABEL})") and "Live-book execution statistics" in md
    assert s.oms.positions.net_base("BTC") == 0 and not s.oms.open_orders()
    rows = s.order_rows()
    assert rows and all(r["tif"] == "IOC" for r in rows) and s.event_rows()


def test_maker_mode_on_static_books_times_out_and_cancels() -> None:
    w, s = _session(ExecutionMode.MAKER_A_TAKER_B)
    _drive(w, s, 15_000)
    rep = s.finalize(mode="maker_a_taker_b", notes=[])
    st = rep["live_book_stats"]
    assert st["maker_primary_orders"] >= 1 and st["maker_timeout_cancels"] == st["maker_primary_orders"]
    assert st["maker_timeout_cancel_rate"] == "1.0000" and st["maker_fill_rate"] == "0.0000"
    reasons = {r["cancel_reason"] for r in s.order_rows() if r["cancel_reason"]}
    assert reasons == {MAKER_TIMEOUT_REASON}
    assert rep["groups"]["by_status"].get("ABORTED", 0) == st["maker_primary_orders"]
    assert s.oms.positions.net_base("BTC") == 0


def test_arbitrage_policy_never_opens_without_edge() -> None:
    w, s = _session(ExecutionMode.DUAL_TAKER, policy="arbitrage", min_net_bps=D(0))
    _drive(w, s, 8_000)
    rep = s.finalize(mode="dual_taker", notes=[])
    assert rep["intents"]["approved"] == 0 and rep["orders"] == 0 and rep["decisions"] > 0


def test_config_validation() -> None:
    with pytest.raises(ValueError):
        LivePaperConfig(policy="yolo")
    with pytest.raises(ValueError):
        LivePaperConfig(q_usd=D(0))


def test_blocked_venue_appears_in_report_and_stops_opens() -> None:
    w, s = _session(ExecutionMode.DUAL_TAKER)
    s.risk.block_venue_opens(A, "dms renewal failed 2x")
    _drive(w, s, 8_000)
    rep = s.finalize(mode="dual_taker", notes=[])
    assert rep["intents"]["approved"] == 0 and rep["intents"]["reject_codes"].get("VENUE_OPENS_BLOCKED", 0) >= 1
    assert rep["risk"]["blocked_venues"] == {"arcus": "dms renewal failed 2x"}


# ------------------------------------------------------------------ Lighter cancel-race counters (paper exchange)
def _cancel(e: Env, o: OrderSnapshot, cancel_nonce: int) -> None:
    e.ex.cancel(OrderSnapshot(o.client_order_id, o.request, OrderStatus.CANCELING, D(0), D(0), D(0), T0, T0, T0,
                              client_order_index=o.client_order_index, nonce=o.nonce, cancel_nonce=cancel_nonce))


def test_lighter_fill_inside_cancel_window_is_counted_standard() -> None:
    e = Env("standard")
    o = e.order(L, Side.BUY, "0.5", "999", TimeInForce.POST_ONLY)
    e.until(400)
    assert e.ex.venue_order(o.client_order_id).state == "resting"
    _cancel(e, o, 2)                                    # sent 400 -> arrives 553 -> executes 853 (300 ms bump)
    e.until(500)
    e.books.set(L, [("998.9", "5")], [("999", "0.2"), ("1000.1", "1")])   # touch trades through inside the window
    evs = e.until(510) + e.until(2_000)
    assert e.ex.fills_in_cancel_window_by_venue[L] == 1 and e.ex.cancel_race_lost_by_venue[L] == 0
    assert ("CANCELED", "canceled by user") in [(x.kind.value, x.reason) for x in evs]
    assert e.ex.venue_order(o.client_order_id).filled == D("0.2")


def test_lighter_cancel_lost_race_is_counted() -> None:
    e = Env("standard")
    o = e.order(L, Side.BUY, "0.5", "999", TimeInForce.POST_ONLY)
    e.until(400)
    _cancel(e, o, 2)
    e.until(500)
    e.books.set(L, [("998.9", "5")], [("999", "1"), ("1000.1", "1")])     # fully filled before the cancel executes
    e.until(510)
    e.until(2_000)
    assert e.ex.cancel_race_lost_by_venue[L] == 1 and e.ex.fills_in_cancel_window_by_venue[L] == 1


def test_premium_has_no_cancel_bump_so_the_window_is_latency_only() -> None:
    std, prem = Env("standard"), Env("premium")
    for e in (std, prem):
        o = e.order(L, Side.BUY, "0.5", "999", TimeInForce.POST_ONLY)
        e.until(400)
        _cancel(e, o, 2)
        e.until(720)                                    # premium cancel executed at 553; standard still pending
        e.books.set(L, [("998.9", "5")], [("999", "0.2"), ("1000.1", "1")])
        e.until(730)
        e.until(2_000)
    assert std.ex.fills_in_cancel_window_by_venue[L] == 1 and prem.ex.fills_in_cancel_window_by_venue[L] == 0


# ------------------------------------------------------------------ script: offline replay of a recording
def _recording(path: Path, seconds: int = 40) -> None:
    rows = []
    t = T0
    a_seq, l_nonce = 100, 1_000

    def add(v: str, ts: int, msg: dict) -> None:
        rows.append({"v": v, "t": ts, "raw": json.dumps(msg)})
    add("arcus", t, arcus_book("BTC-USD", a_seq, ladder("59999.9", "0.1"), ladder("60000.1", "0.1", down=False)))
    add("hyperliquid", t, hl_snap("BTC", ladder("59999.9", "0.1"), ladder("60000.1", "0.1", down=False), t=t))
    add("lighter", t, lighter_snap(1, l_nonce, ladder("59999.9", "0.1"), ladder("60000.1", "0.1", down=False)))
    rows.append({"peg": {"USDC": "0.99975", "USDG": "0.99995", "USDT": "0.9987"}, "t": t, "src": "kraken"})
    for k in range(1, seconds * 5):
        ts = t + k * 200
        a_seq += 1
        add("arcus", ts, arcus_delta("BTC-USD", a_seq))
        add("hyperliquid", ts, {"channel": "pong"})
        add("lighter", ts, lighter_upd(1, l_nonce, l_nonce + 7))
        l_nonce += 7
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def _args(mod, tmp: Path, *extra: str):  # noqa: ANN001, ANN202
    return mod.make_parser().parse_args(["--symbols", "BTC", "--preset", "green-poke-1", "--q-usd", "500",
                                         "--out-dir", str(tmp), "--hold-s", "4", "--every-s", "6", "--warmup-s", "1",
                                         "--drain-s", "20", "--basis-min-samples", "1", *extra])


@pytest.mark.parametrize("modes,tier", [("dual_taker", "standard"), ("maker_a_taker_b", "standard"),
                                        ("all", "premium")])
def test_run_recording_writes_the_4b_report_files(tmp_path: Path, modes: str, tier: str) -> None:
    mod = _script()
    rec = tmp_path / "frames.jsonl"
    _recording(rec)
    out = tmp_path / "out"
    rep = mod.run_recording(_args(mod, out, "--from-recording", str(rec), "--modes", modes,
                                  "--lighter-tier", tier, "--pairs", "arcus-lighter",
                                  "--latency-penalty-bps-per-ms", "0.02"))
    for f in ("paper_report.md", "paper_report.json", "orders.jsonl", "coordinator_events.jsonl", "paper_oms.sqlite"):
        assert (out / f).exists(), f
    j = json.loads((out / "paper_report.json").read_text())
    assert j["label"] == LABEL and j["source"].startswith("recording:") and "live_book_stats" in j
    assert any("latency_bps_per_ms=0.02" in n for n in j["notes"]) and any(f"lighter_tier={tier}" in n for n in j["notes"])
    assert rep["decisions"] > 0
    md = (out / "paper_report.md").read_text()
    assert LABEL in md and "theoretical_net_bps_avg" in md and "simulated_realized_pnl_usd" in md
    con = sqlite3.connect(out / "paper_oms.sqlite")
    n = con.execute("select count(*) from oms_orders").fetchone()[0]
    con.close()
    assert n == j["orders"] == len((out / "orders.jsonl").read_text().splitlines())


def test_run_recording_is_deterministic(tmp_path: Path) -> None:
    mod = _script()
    rec = tmp_path / "frames.jsonl"
    _recording(rec, 20)
    reps = [mod.run_recording(_args(mod, tmp_path / f"o{i}", "--from-recording", str(rec), "--modes", "dual_taker"))
            for i in range(2)]
    strip = [{k: v for k, v in r.items() if k not in ("oms_db", "source", "notes")} for r in reps]
    assert strip[0] == strip[1]


def test_cli_choices_cover_the_brief() -> None:
    mod = _script()
    p = mod.make_parser()
    a = p.parse_args(["--duration-s", "60", "--symbols", "NVDA,BTC,SNDK", "--preset", "green-poke-1",
                      "--lighter-tier", "premium", "--policy", "arbitrage", "--modes", "maker_b_taker_a",
                      "--q-usd", "250", "--latency-penalty-bps-per-ms", "0.005", "--out-dir", "x"])
    assert (a.duration_s, a.lighter_tier, a.policy, a.modes, a.q_usd, a.latency_penalty_bps_per_ms) == \
        (60, "premium", "arbitrage", "maker_b_taker_a", "250", "0.005")
    for bad in (["--modes", "taker_taker"], ["--policy", "x"], ["--lighter-tier", "gold"]):
        with pytest.raises(SystemExit):
            p.parse_args(bad)
    with pytest.raises(SystemExit):
        mod.parse_pairs("arcus-binance")
    assert mod.parse_pairs("all") is None and len(mod.parse_pairs("arcus-lighter,hyperliquid-lighter")) == 2


# ------------------------------------------------------------------ script: run_live with fake sockets / fetchers
class StreamWS:
    """Fake websocket: an initial script, then an endless stream produced by ``gen`` every ~5 ms."""

    def __init__(self, first: list[dict], gen) -> None:  # noqa: ANN001
        self.first, self.gen, self.sent = list(first), gen, []

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def recv(self) -> str:
        if self.first:
            return json.dumps(self.first.pop(0))
        await asyncio.sleep(0.005)
        return json.dumps(self.gen())


class StreamConnect:
    def __init__(self) -> None:
        self.urls: list[str] = []
        self.a_seq, self.l_nonce = 100, 1_000

    def _arcus(self) -> dict:
        self.a_seq += 1
        return arcus_delta("BTC-USD", self.a_seq)

    def _lighter(self) -> dict:
        n = self.l_nonce
        self.l_nonce += 7
        return lighter_upd(1, n, n + 7)

    def __call__(self, url: str, **kw: Any):  # noqa: ANN204
        self.urls.append(url)
        bids, asks = ladder("59999.9", "0.1"), ladder("60000.1", "0.1", down=False)
        if url == lt.ARCUS_WS:
            ws = StreamWS([arcus_book("BTC-USD", self.a_seq, bids, asks)], self._arcus)
        elif url == lt.HL_WS:
            ws = StreamWS([hl_snap("BTC", bids, asks, t=SystemClock().now_ms())], lambda: {"channel": "pong"})
        else:
            ws = StreamWS([lighter_snap(1, self.l_nonce, bids, asks)], self._lighter)

        class Ctx:
            async def __aenter__(self) -> StreamWS:
                return ws

            async def __aexit__(self, *a: Any) -> None:
                return None
        return Ctx()


def test_run_live_offline_with_fake_transport(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _script()
    fc = StreamConnect()
    monkeypatch.setattr(lt.websockets, "connect", fc)
    monkeypatch.setattr(lt, "RECV_POLL_MS", 100)
    peg_calls, hl_calls = [], []

    async def peg_fetch() -> dict:
        peg_calls.append(1)
        return {"error": [], "result": {k: {"a": [a, "1", "1"], "b": [b, "1", "1"]} for k, b, a in (
            ("USDCUSD", "0.9997", "0.9998"), ("USDTZUSD", "0.9986", "0.9987"), ("USDGUSD", "0.9999", "1.0000"))}}

    async def hl_fetch(coin: str) -> dict:
        hl_calls.append(coin)
        raise OSError("offline test: no REST")

    out = tmp_path / "live"
    args = _args(mod, out, "--duration-s", "3", "--skip-spec-check", "--modes", "dual_taker", "--pairs",
                 "arcus-lighter", "--drain-s", "3", "--warmup-s", "0", "--every-s", "1", "--hold-s", "1",
                 "--record-frames")
    rep = asyncio.run(mod.run_live(args, peg_fetch=peg_fetch, hl_fetch=hl_fetch))
    assert set(fc.urls) == {lt.ARCUS_WS, lt.HL_WS, lt.LIGHTER_WS} and lt.LIGHTER_WS.endswith("?readonly=true")
    assert rep["label"] == LABEL and rep["source"].startswith("live read-only websockets")
    feeds = rep["feeds"]
    assert feeds["spec_check"].startswith("spec check skipped") and feeds["peg"]["successes"] >= 1
    assert feeds["peg"]["last"]["USDG"] == "0.99995" and not feeds["peg"]["degraded"]
    assert peg_calls and rep["decisions"] > 0
    for f in ("paper_report.md", "paper_report.json", "orders.jsonl", "coordinator_events.jsonl", "paper_oms.sqlite",
              "frames.jsonl"):
        assert (out / f).exists(), f
    frames = [json.loads(x) for x in (out / "frames.jsonl").read_text().splitlines()]
    assert len(frames) > 100 and any("peg" in r for r in frames) and {r["v"] for r in frames if "v" in r} == {"arcus", "hyperliquid",
                                                                                          "lighter"}
    # the recording replays offline through the same engine
    rep2 = mod.run_recording(_args(mod, tmp_path / "replay", "--from-recording", str(out / "frames.jsonl"),
                                   "--modes", "dual_taker", "--pairs", "arcus-lighter"))
    assert rep2["label"] == LABEL and rep2["decisions"] > 0
    assert rep["intents"]["approved"] >= 1 and rep["live_book_stats"]["maker_primary_orders"] == 0
