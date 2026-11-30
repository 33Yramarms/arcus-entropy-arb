"""Asynchronous long-table SQLite persistence (WAL) that never blocks the event loop on disk I/O.

Fixes the Sprint 2 leftover (``busy_timeout`` up to 30 s executed ON the event loop): here every SQLite call runs in
a worker thread via ``asyncio.to_thread``; producers only ``put_nowait`` into a bounded ``asyncio.Queue``.

* PRAGMAs: ``journal_mode=WAL``, ``synchronous=NORMAL``, ``busy_timeout=2000`` (hard cap: > 2000 ms is refused).
* Batching: the writer takes everything already queued (up to ``batch_size`` rows) and commits it in ONE
  transaction; while a batch is being written in the worker thread, new rows accumulate for the next batch. A batch that fails with ``sqlite3.OperationalError`` (e.g. locked > 2 s) is retried
  ``max_retries`` times, then counted in ``dropped_rows`` and reported as a system event — never raised into the loop.
* Back-pressure: the queue is bounded; when it is full new rows are dropped and counted (``dropped_rows``) instead of
  blocking the producer (market-data path must not stall on disk).
* Shutdown: :meth:`close` stops intake, flushes everything queued, runs ``PRAGMA wal_checkpoint(TRUNCATE)`` and
  closes. After an abnormal stop (process killed, no close) the committed batches are recovered by SQLite from the
  WAL on the next open; :meth:`open` re-validates ``schema_version`` and runs ``PRAGMA quick_check``.

Schema (``SCHEMA_VERSION`` = 1; long / narrow tables so new metrics need no migration; all numbers as exact
Decimal TEXT, never REAL):

  meta(key TEXT PRIMARY KEY, value TEXT)                              -- schema_version, created_ms, writer
  book_snapshot_long(ts_ms, venue, symbol, metric, value)             -- best_bid, best_ask, bid_depth_usd,
                                                                         ask_depth_usd, levels_bid, levels_ask,
                                                                         seq, age_ms, health
  opportunity_rank_long(ts_ms, view, rank, symbol, pair, buy_venue, sell_venue, q_usd, status, metric, value)
                                                                      -- net_bps, risk_adjusted_net_bps,
                                                                         round_trip_wear_bps, fees_bps, ...
  risk_reject(ts_ms, intent_id, symbol, pair, buy_venue, sell_venue, reason_code, detail)   -- one row per code
  system_event(ts_ms, level, venue, symbol, kind, detail)
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable

from trader_core.aggregator import AggregatorState
from trader_core.clock import Clock
from trader_core.dec import dstr
from trader_core.evaluator import EvaluationResult, View
from trader_core.models import RiskDecision, TradeIntent

log = logging.getLogger("trader_core.storage")
SCHEMA_VERSION = 1
MAX_BUSY_TIMEOUT_MS = 2_000

DDL = (
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS book_snapshot_long (ts_ms INTEGER NOT NULL, venue TEXT NOT NULL, symbol TEXT NOT NULL,"
    " metric TEXT NOT NULL, value TEXT)",
    "CREATE INDEX IF NOT EXISTS ix_book_ts ON book_snapshot_long (symbol, venue, ts_ms)",
    "CREATE TABLE IF NOT EXISTS opportunity_rank_long (ts_ms INTEGER NOT NULL, view TEXT NOT NULL, rank INTEGER NOT NULL,"
    " symbol TEXT NOT NULL, pair TEXT NOT NULL, buy_venue TEXT NOT NULL, sell_venue TEXT NOT NULL, q_usd TEXT NOT NULL,"
    " status TEXT NOT NULL, metric TEXT NOT NULL, value TEXT)",
    "CREATE INDEX IF NOT EXISTS ix_opp_ts ON opportunity_rank_long (view, ts_ms, rank)",
    "CREATE TABLE IF NOT EXISTS risk_reject (ts_ms INTEGER NOT NULL, intent_id TEXT NOT NULL, symbol TEXT NOT NULL,"
    " pair TEXT NOT NULL, buy_venue TEXT NOT NULL, sell_venue TEXT NOT NULL, reason_code TEXT NOT NULL, detail TEXT)",
    "CREATE INDEX IF NOT EXISTS ix_risk_ts ON risk_reject (ts_ms, reason_code)",
    "CREATE TABLE IF NOT EXISTS system_event (ts_ms INTEGER NOT NULL, level TEXT NOT NULL, venue TEXT, symbol TEXT,"
    " kind TEXT NOT NULL, detail TEXT)",
    "CREATE INDEX IF NOT EXISTS ix_event_ts ON system_event (ts_ms, kind)",
)
INSERT = {
    "book": "INSERT INTO book_snapshot_long VALUES (?,?,?,?,?)",
    "opp": "INSERT INTO opportunity_rank_long VALUES (?,?,?,?,?,?,?,?,?,?,?)",
    "risk": "INSERT INTO risk_reject VALUES (?,?,?,?,?,?,?,?)",
    "event": "INSERT INTO system_event VALUES (?,?,?,?,?,?)",
}
OPP_METRICS = ("net_bps", "risk_adjusted_net_bps", "round_trip_wear_bps", "open_spread_bps", "basis_now_bps",
               "basis_center_bps", "basis_dispersion_bps", "open_cross_bps", "close_cross_bps", "fees_bps",
               "slippage_bps", "latency_penalty_bps", "base_qty", "open_buy_vwap", "open_sell_vwap",
               "close_sell_vwap", "close_buy_vwap")
_STOP = object()


class SchemaVersionError(RuntimeError):
    pass


@dataclass
class StoreStats:
    enqueued: int = 0
    written: int = 0
    batches: int = 0
    dropped_rows: int = 0
    retries: int = 0


def connect(path: str, busy_timeout_ms: int = MAX_BUSY_TIMEOUT_MS) -> sqlite3.Connection:
    """Open a connection with the mandated PRAGMAs (usable by readers too)."""
    if not isinstance(busy_timeout_ms, int) or busy_timeout_ms < 0 or busy_timeout_ms > MAX_BUSY_TIMEOUT_MS:
        raise ValueError(f"busy_timeout must be 0..{MAX_BUSY_TIMEOUT_MS} ms")
    db = sqlite3.connect(path, timeout=busy_timeout_ms // 1000, check_same_thread=False, isolation_level=None)
    db.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
    mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    if str(mode).lower() != "wal":
        db.close()
        raise RuntimeError(f"could not enable WAL (journal_mode={mode})")
    db.execute("PRAGMA synchronous=NORMAL")
    return db


class AsyncStore:
    def __init__(self, path: str, clock: Clock, *, batch_size: int = 500, queue_max: int = 100_000, busy_timeout_ms: int = MAX_BUSY_TIMEOUT_MS, max_retries: int = 2) -> None:
        if busy_timeout_ms > MAX_BUSY_TIMEOUT_MS:
            raise ValueError(f"busy_timeout {busy_timeout_ms} ms > {MAX_BUSY_TIMEOUT_MS} ms cap")
        self.path, self.clock = path, clock
        self.batch_size = batch_size
        self.busy_timeout_ms, self.max_retries = busy_timeout_ms, max_retries
        self.queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=queue_max)
        self.stats = StoreStats()
        self._db: sqlite3.Connection | None = None
        self._writer: asyncio.Task[None] | None = None
        self._closing = False
        self.last_error: str | None = None

    # ------------------------------------------------------------------ lifecycle
    async def open(self) -> "AsyncStore":
        self._db = await asyncio.to_thread(self._open_sync)
        self._writer = asyncio.create_task(self._run(), name="trader_core.storage.writer")
        return self

    def _open_sync(self) -> sqlite3.Connection:
        db = connect(self.path, self.busy_timeout_ms)
        ok = db.execute("PRAGMA quick_check").fetchone()[0]
        if ok != "ok":
            db.close()
            raise RuntimeError(f"quick_check failed: {ok}")
        db.execute("BEGIN")
        for stmt in DDL:
            db.execute(stmt)
        row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None:
            db.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            db.execute("INSERT INTO meta VALUES ('created_ms', ?)", (str(self.clock.now_ms()),))
        elif int(row[0]) != SCHEMA_VERSION:
            db.execute("ROLLBACK")
            db.close()
            raise SchemaVersionError(f"schema_version {row[0]} != {SCHEMA_VERSION}")
        db.execute("COMMIT")
        return db

    async def close(self) -> None:
        """Stop intake, flush the queue, checkpoint (TRUNCATE) and close. Idempotent."""
        if self._db is None:
            return
        self._closing = True
        if self._writer is not None and not self._writer.done():
            await self.queue.put(_STOP)
            await self._writer
        db, self._db = self._db, None
        await asyncio.to_thread(self._close_sync, db)

    @staticmethod
    def _close_sync(db: sqlite3.Connection) -> None:
        try:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            db.close()

    async def flush(self) -> None:
        """Wait until everything enqueued so far is committed (or dropped)."""
        await self.queue.join()

    # ------------------------------------------------------------------ producers (never block)
    def _put(self, table: str, rows: Iterable[tuple[Any, ...]]) -> int:
        n = 0
        for r in rows:
            if self._closing:
                self.stats.dropped_rows += 1
                continue
            try:
                self.queue.put_nowait((table, r))
                n += 1
            except asyncio.QueueFull:
                self.stats.dropped_rows += 1
        self.stats.enqueued += n
        return n

    def record_books(self, state: AggregatorState) -> int:
        rows = []
        ts = state.now_ms
        for (venue, sym), h in sorted(state.health.items(), key=lambda kv: (kv[0][1], kv[0][0].value)):
            rows.append((ts, venue.value, sym, "health", h.value))
            b = state.books.get((venue, sym))
            if b is None:
                continue
            rows += [(ts, venue.value, sym, "best_bid", dstr(b.best_bid)),
                     (ts, venue.value, sym, "best_ask", dstr(b.best_ask)),
                     (ts, venue.value, sym, "bid_depth_usd", dstr(b.depth_usd("bid"))),
                     (ts, venue.value, sym, "ask_depth_usd", dstr(b.depth_usd("ask"))),
                     (ts, venue.value, sym, "levels_bid", str(len(b.bids))),
                     (ts, venue.value, sym, "levels_ask", str(len(b.asks))),
                     (ts, venue.value, sym, "seq", None if b.seq is None else str(b.seq)),
                     (ts, venue.value, sym, "age_ms", str(b.age_ms(ts)))]
        return self._put("book", rows)

    def record_rankings(self, result: EvaluationResult, top_n: int = 20) -> int:
        rows = []
        for view in View:
            for rank, o in enumerate(result.view(view)[:top_n], start=1):
                head = (result.ts_ms, view.value, rank, o.canonical_symbol, o.pair.label, o.buy_venue.value,
                        o.sell_venue.value, dstr(o.q_usd), o.status.value)
                for m in OPP_METRICS:
                    rows.append(head + (m, dstr(getattr(o, m))))
        return self._put("opp", rows)

    def record_risk(self, intent: TradeIntent, decision: RiskDecision) -> int:
        if decision.approved:
            return 0
        rows = []
        for code in decision.reject_reasons:
            det = "; ".join(d for d in decision.details if d.startswith(code + ":"))
            rows.append((decision.ts_ms, intent.intent_id, intent.canonical_symbol, intent.pair.label,
                         intent.buy_venue.value, intent.sell_venue.value, code, det))
        return self._put("risk", rows)

    def record_event(self, kind: str, detail: str = "", *, level: str = "INFO", venue: str | None = None,
                     symbol: str | None = None, ts_ms: int | None = None) -> int:
        ts = self.clock.now_ms() if ts_ms is None else ts_ms
        return self._put("event", [(ts, level, venue, symbol, kind, detail)])

    # ------------------------------------------------------------------ writer
    async def _run(self) -> None:
        stop = False
        while not stop:
            item = await self.queue.get()
            batch: list[tuple[str, tuple[Any, ...]]] = []
            done = 1
            if item is _STOP:
                stop = True
            else:
                batch.append(item)
            while not stop and len(batch) < self.batch_size:
                try:
                    nxt = self.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                done += 1
                if nxt is _STOP:
                    stop = True
                else:
                    batch.append(nxt)
            if stop:                                   # drain whatever is still queued behind the sentinel
                while True:
                    try:
                        nxt = self.queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    done += 1
                    if nxt is not _STOP:
                        batch.append(nxt)
            try:
                if batch:
                    await self._commit_with_retry(batch)
            finally:
                for _ in range(done):
                    self.queue.task_done()

    async def _commit_with_retry(self, batch: list[tuple[str, tuple[Any, ...]]]) -> None:
        for attempt in range(self.max_retries + 1):
            try:
                await asyncio.to_thread(self._write_batch, batch)
                self.stats.written += len(batch)
                self.stats.batches += 1
                return
            except sqlite3.Error as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                if attempt < self.max_retries:
                    self.stats.retries += 1
                    continue
                self.stats.dropped_rows += len(batch)
                log.warning("storage batch of %d rows dropped after %d attempts: %s", len(batch), attempt + 1, exc)

    def _write_batch(self, batch: list[tuple[str, tuple[Any, ...]]]) -> None:
        db = self._db
        if db is None:
            raise sqlite3.OperationalError("store is closed")
        grouped: dict[str, list[tuple[Any, ...]]] = {}
        for table, row in batch:
            grouped.setdefault(table, []).append(row)
        db.execute("BEGIN IMMEDIATE")
        try:
            for table, rows in grouped.items():
                db.executemany(INSERT[table], rows)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
