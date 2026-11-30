"""Sprint 4B paper replay: ladder reconstruction, ReplayAdapter in the real aggregator, end-to-end script (SIMULATED)."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

from conftest import A, H, L, T0, make_registry
from trader_core.aggregator import MultiVenueAggregator, VenueRuntimeConfig
from trader_core.clock import FakeClock
from trader_core.models import VenueHealth, VenueId
from trader_core.replay import (DISCLAIMER, ReplayAdapter, ReplayMetrics, group_summary_rows, ladder_from_summary,
                                synthetic_series)

D = Decimal
ROOT = Path(__file__).resolve().parents[1]


def test_ladder_from_summary_is_anchored_on_recorded_touch() -> None:
    bids, asks = ladder_from_summary(D("100.00"), D("100.02"), D(10_000), D(20_000), 5, 4, D("0.01"), D("0.1"),
                                     depth_haircut=D(1))
    assert [p for p, _ in bids] == [D("100.00"), D("99.99"), D("99.98"), D("99.97"), D("99.96")]
    assert [p for p, _ in asks] == [D("100.02"), D("100.03"), D("100.04"), D("100.05")]
    assert all(isinstance(s, Decimal) and s > 0 and (s / D("0.1")) % 1 == 0 for _, s in bids + asks)
    assert sum(p * s for p, s in asks) <= D(20_000)                       # never more than recorded depth


def test_group_summary_rows_and_health() -> None:
    rows = [(1, "arcus", "BTC", "health", "NOT_READY"), (1, "lighter", "BTC", "health", "HEALTHY"),
            (1, "lighter", "BTC", "best_bid", "1"), (1, "lighter", "BTC", "best_ask", "2"),
            (1, "lighter", "BTC", "bid_depth_usd", "10"), (1, "lighter", "BTC", "ask_depth_usd", "10")]
    out = group_summary_rows(rows)
    assert [(r.venue, r.healthy) for r in out] == [(VenueId.ARCUS, False), (VenueId.LIGHTER, True)]


def test_replay_adapter_drives_real_aggregator_health() -> None:
    clock = FakeClock(T0)
    reg = make_registry()
    ads = {A: ReplayAdapter(A, ["BTC-USD", "NVDA-USD"]), H: ReplayAdapter(H, ["BTC", "io:NVDA"]),
           L: ReplayAdapter(L, ["BTC", "NVDA"])}
    agg = MultiVenueAggregator(clock, reg, ads, {v: VenueRuntimeConfig() for v in VenueId})
    for v in VenueId:
        agg.on_connected(v)
    agg.on_message(L, {"type": "replay_book", "symbol": "BTC", "bids": [["100", "1"]], "asks": [["101", "1"]]})
    assert agg.health(L, "BTC") is VenueHealth.HEALTHY
    for _ in range(10):                                   # sample-and-hold: heartbeats keep the held sample proven
        clock.advance(500)
        agg.on_message(L, {"type": "replay_heartbeat"})
    assert agg.health(L, "BTC") is VenueHealth.HEALTHY
    clock.advance(2_001)
    assert agg.health(L, "BTC") is VenueHealth.STALE      # no heartbeat -> stale like any live venue
    agg.on_message(L, {"type": "replay_invalidate", "symbol": "BTC"})
    assert agg.health(L, "BTC") is VenueHealth.NOT_READY


def test_synthetic_series_is_deterministic_and_decimal() -> None:
    ticks = {(v, "BTC"): D("0.1") for v in (A, L)}
    a = synthetic_series({"BTC": D(60000)}, [A, L], ticks, start_ms=0, duration_ms=5_000, seed=3)
    b = synthetic_series({"BTC": D(60000)}, [A, L], ticks, start_ms=0, duration_ms=5_000, seed=3)
    assert a == b and len(a) == 10
    assert all(isinstance(p, Decimal) for _t, _v, _s, bids, asks in a for p, _ in bids + asks)
    assert all(bids[0][0] < asks[0][0] for _t, _v, _s, bids, asks in a)


def test_metrics_dict_separates_theoretical_and_simulated() -> None:
    d = ReplayMetrics("x", "dual", "low-wear").as_dict()
    assert d["disclaimer"] == DISCLAIMER and "SIMULATED" in DISCLAIMER
    assert {k for k in d if k.startswith("theoretical_")} and {k for k in d if k.startswith("simulated_")}
    assert not any("profit" in k for k in d)


def _smoke_db(path: Path) -> None:
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE book_snapshot_long (ts_ms INTEGER NOT NULL, venue TEXT NOT NULL, symbol TEXT NOT NULL, "
              "metric TEXT NOT NULL, value TEXT)")
    rows = []
    for i in range(30):
        ts = T0 + i * 5_000
        for v, bb, ba in (("arcus", "180.00", "180.02"), ("lighter", "180.01", "180.03"),
                          ("hyperliquid", "180.0", "180.1")):
            for m, val in (("health", "HEALTHY"), ("best_bid", bb), ("best_ask", ba), ("bid_depth_usd", "500000"),
                           ("ask_depth_usd", "500000"), ("levels_bid", "20"), ("levels_ask", "20")):
                rows.append((ts, v, "NVDA", m, val))
    c.executemany("INSERT INTO book_snapshot_long VALUES (?,?,?,?,?)", rows)
    c.commit()
    c.close()


def _run(args: list[str], out: Path) -> dict:
    cmd = [sys.executable, str(ROOT / "scripts" / "run_paper_replay.py"), *args, "--out-dir", str(out)]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=300, cwd=ROOT)
    assert p.returncode == 0, p.stderr
    assert "SIMULATED" in p.stdout
    rep = json.loads((out / "paper_report.json").read_text())
    assert rep["disclaimer"] == DISCLAIMER and (out / "paper_report.md").read_text().count("SIMULATED") >= 1
    return rep


def test_script_end_to_end_on_a_4a_style_sqlite(tmp_path: Path) -> None:
    db = tmp_path / "smoke.sqlite"
    _smoke_db(db)
    rep = _run(["--sqlite", str(db), "--symbols", "NVDA", "--preset", "green-poke-1", "--lighter-tier", "premium",
                "--modes", "dual", "--policy", "low-wear", "--every-s", "20", "--hold-s", "10"], tmp_path / "o1")
    assert rep["intents"]["approved"] >= 1 and rep["fills"] >= 4
    assert rep["simulated_round_trips"] >= 1 and rep["simulated_net_wear_bps"] is not None
    assert Decimal(rep["total_explicit_fees_usd"]) >= 0
    assert (tmp_path / "o1" / "paper_oms.sqlite").exists()


def test_script_synthetic_mode(tmp_path: Path) -> None:
    rep = _run(["--synthetic", "--duration-s", "60", "--symbols", "BTC,NVDA", "--modes", "all", "--policy",
                "low-wear", "--every-s", "15", "--hold-s", "10"], tmp_path / "o2")
    assert rep["source"].startswith("synthetic") and rep["orders"] >= 1
