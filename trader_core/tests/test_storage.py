"""(6) Async-queue SQLite WAL persistence: PRAGMAs, long-table rows, concurrent read/write without blocking the
event loop, safe close (flush + TRUNCATE checkpoint) and recovery after an abnormal stop."""
from __future__ import annotations

import asyncio
import os
import pathlib
import shutil
import sqlite3
import threading
import time
from decimal import Decimal
from types import MappingProxyType

import pytest

from conftest import A, L, T0, World
from trader_core.evaluator import BasisStats, evaluate_all
from trader_core.models import ALL_PAIRS, PAIR_ARCUS_LIGHTER, TradeIntent
from trader_core.risk import KillSwitch, PortfolioState, RiskEngine, RiskLimits
from trader_core.storage import MAX_BUSY_TIMEOUT_MS, SCHEMA_VERSION, AsyncStore, SchemaVersionError, connect

D = Decimal


def _q(path: pathlib.Path, sql: str) -> list[tuple]:
    db = sqlite3.connect(str(path))
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


def test_pragmas_and_busy_timeout_cap(tmp_path: pathlib.Path) -> None:
    db = connect(str(tmp_path / "p.sqlite"))
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert db.execute("PRAGMA synchronous").fetchone()[0] == 1                  # NORMAL
    assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 2_000 == MAX_BUSY_TIMEOUT_MS
    db.close()
    with pytest.raises(ValueError):
        connect(str(tmp_path / "q.sqlite"), busy_timeout_ms=30_000)            # Sprint 2's 30 s is refused
    with pytest.raises(ValueError):
        AsyncStore(str(tmp_path / "r.sqlite"), World().clock, busy_timeout_ms=2_001)


def test_long_table_rows_for_books_rankings_risk_and_events(tmp_path: pathlib.Path) -> None:
    w = World()
    path = tmp_path / "s.sqlite"

    async def run() -> AsyncStore:
        st = await AsyncStore(str(path), w.clock).open()
        state = w.agg.state()
        basis = {(s, p): BasisStats(D(0), D(0), 50) for s in ("BTC", "NVDA") for p in ALL_PAIRS}
        res = evaluate_all(state, w.registry, [D(500)], basis)
        assert st.record_books(state) == 6 * 9
        assert st.record_rankings(res, top_n=3) == 2 * 3 * 17
        ks = KillSwitch()
        ks.engage("test")
        it = TradeIntent("i-9", "BTC", PAIR_ARCUS_LIGHTER, A, L, D(5_000), D(5_000), D(9), D(1), T0)
        dec = RiskEngine(RiskLimits(), w.registry, ks).evaluate(it, state, PortfolioState(MappingProxyType({}), D(0), 0))
        assert st.record_risk(it, dec) == len(dec.reject_reasons) >= 3
        st.record_event("startup", "unit test", venue="arcus")
        await st.close()
        return st

    st = asyncio.run(run())
    assert st.stats.dropped_rows == 0 and st.stats.written == st.stats.enqueued
    assert _q(path, "SELECT value FROM meta WHERE key='schema_version'") == [(str(SCHEMA_VERSION),)]
    assert _q(path, "SELECT value FROM book_snapshot_long WHERE venue='lighter' AND symbol='BTC' AND "
                    "metric='best_bid'") == [("59999",)]
    top = _q(path, "SELECT rank, symbol, pair, metric, value FROM opportunity_rank_long WHERE view='ARBITRAGE' "
                   "AND rank=1 AND metric='net_bps'")
    assert len(top) == 1 and Decimal(top[0][4]) is not None
    codes = {r[0] for r in _q(path, "SELECT reason_code FROM risk_reject WHERE intent_id='i-9'")}
    assert {"KILL_SWITCH", "NOTIONAL_LIMIT", "SLIPPAGE_LIMIT"} <= codes
    assert _q(path, "SELECT kind, venue FROM system_event") == [("startup", "arcus")]
    types = {r[0] for r in _q(path, "SELECT typeof(value) FROM book_snapshot_long WHERE value IS NOT NULL")}
    assert types == {"text"}                                                       # exact Decimal text, never REAL
    assert os.path.getsize(str(path) + "-wal") == 0 if os.path.exists(str(path) + "-wal") else True


def test_concurrent_readers_never_block_writer_or_event_loop(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "c.sqlite"
    w = World()
    reader_errors: list[str] = []
    reads: list[int] = []
    stop = threading.Event()

    def reader() -> None:
        db = connect(str(path))
        while not stop.is_set():
            try:
                db.execute("BEGIN")
                reads.append(db.execute("SELECT count(*) FROM system_event").fetchone()[0])
                db.execute("COMMIT")
            except sqlite3.Error as exc:                                         # pragma: no cover - failure path
                reader_errors.append(repr(exc))
        db.close()

    async def run() -> tuple[AsyncStore, int]:
        st = await AsyncStore(str(path), w.clock, batch_size=250).open()
        threads = [threading.Thread(target=reader) for _ in range(3)]
        for t in threads:
            t.start()
        max_gap_ns = 0
        last = time.perf_counter_ns()
        for i in range(40):                                                        # 40 bursts x 500 rows
            for j in range(500):
                st.record_event("tick", f"{i}-{j}", ts_ms=T0 + i)
            await asyncio.sleep(0)
            now = time.perf_counter_ns()
            max_gap_ns = max(max_gap_ns, now - last)
            last = now
        await st.flush()
        stop.set()
        for t in threads:
            t.join()
        await st.close()
        return st, max_gap_ns

    st, gap = asyncio.run(run())
    assert reader_errors == [] and len(reads) > 0 and max(reads) <= 20_000
    assert st.stats.written == 20_000 and st.stats.dropped_rows == 0 and st.stats.batches >= 2
    assert gap < 1_000_000_000                                                     # loop never stalled ~1 s on disk
    assert _q(path, "SELECT count(*) FROM system_event") == [(20_000,)]


def test_reader_holding_write_lock_drops_batch_within_two_seconds(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "l.sqlite"
    w = World()

    async def run() -> AsyncStore:
        st = await AsyncStore(str(path), w.clock, max_retries=0).open()
        blocker = connect(str(path))
        blocker.execute("BEGIN IMMEDIATE")                                        # foreign writer holds the lock
        t0 = time.perf_counter_ns()
        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)

        tk = asyncio.create_task(ticker())
        st.record_event("blocked", "x")
        await st.flush()
        elapsed_ms = (time.perf_counter_ns() - t0) // 1_000_000
        tk.cancel()
        blocker.execute("ROLLBACK")
        blocker.close()
        assert 1_500 <= elapsed_ms < 4_000                                        # bounded by busy_timeout=2000
        assert ticks > 50                                                          # loop kept running meanwhile
        st.record_event("after", "y")
        await st.close()
        return st

    st = asyncio.run(run())
    assert st.stats.dropped_rows == 1 and "locked" in (st.last_error or "")
    assert _q(path, "SELECT kind FROM system_event") == [("after",)]


def test_abnormal_stop_recovers_committed_rows_from_wal(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "crash.sqlite"
    crash_copy = tmp_path / "crash_copy.sqlite"
    w = World()

    async def crash() -> None:
        st = await AsyncStore(str(path), w.clock).open()
        for i in range(1_000):
            st.record_event("pre_crash", str(i))
        await st.flush()                                                           # committed into the WAL
        assert os.path.getsize(str(path) + "-wal") > 0
        # "power loss": snapshot the files exactly as they are on disk (no close, no checkpoint)
        shutil.copy(path, crash_copy)
        shutil.copy(str(path) + "-wal", str(crash_copy) + "-wal")
        st._writer.cancel()                                                        # kill the writer abruptly
        st.record_event("lost", "never written")

    asyncio.run(crash())

    async def reopen(p: pathlib.Path) -> AsyncStore:
        st = await AsyncStore(str(p), w.clock).open()                             # quick_check + schema check
        st.record_event("post_restart", "ok")
        await st.close()
        return st

    asyncio.run(reopen(crash_copy))
    assert _q(crash_copy, "SELECT count(*) FROM system_event WHERE kind='pre_crash'") == [(1_000,)]
    assert _q(crash_copy, "SELECT count(*) FROM system_event WHERE kind='post_restart'") == [(1,)]
    assert _q(crash_copy, "PRAGMA integrity_check") == [("ok",)]
    asyncio.run(reopen(path))                                                      # original file after the kill
    assert _q(path, "SELECT count(*) FROM system_event WHERE kind='pre_crash'") == [(1_000,)]
    assert _q(path, "SELECT count(*) FROM system_event WHERE kind='lost'") == [(0,)]


def test_close_flushes_queue_and_truncates_wal(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "f.sqlite"
    w = World()

    async def run() -> AsyncStore:
        st = await AsyncStore(str(path), w.clock, batch_size=7).open()
        for i in range(100):
            st.record_event("e", str(i))
        await st.close()                                                           # no explicit flush
        await st.close()                                                           # idempotent
        assert st.record_event("late", "") == 0 and st.stats.dropped_rows == 1   # intake closed
        return st

    st = asyncio.run(run())
    assert _q(path, "SELECT count(*) FROM system_event") == [(100,)]
    assert st.stats.batches >= 100 // 7
    wal = pathlib.Path(str(path) + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0                             # wal_checkpoint(TRUNCATE)


def test_schema_version_mismatch_is_refused(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "v.sqlite"
    w = World()

    async def make() -> None:
        st = await AsyncStore(str(path), w.clock).open()
        await st.close()

    asyncio.run(make())
    db = sqlite3.connect(str(path))
    db.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
    db.commit()
    db.close()
    with pytest.raises(SchemaVersionError):
        asyncio.run(make())
