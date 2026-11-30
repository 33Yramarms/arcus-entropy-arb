"""SQLite WAL write-ahead store for the OMS (single writer; local file I/O only, no network).

Separate database file from the market-data ``storage.py`` (different durability needs and a different writer):

* PRAGMAs: ``journal_mode=WAL``, ``synchronous=FULL`` (an order row must survive power loss before the request is
  sent — stronger than the market-data store's NORMAL), ``busy_timeout=2000`` (hard cap 2000 ms, same rule as
  ``storage.py``), ``foreign_keys=ON``.
* Every :meth:`commit` / :meth:`commit_fill` is ONE ``BEGIN IMMEDIATE`` … ``COMMIT`` transaction; on ANY exception it
  executes an explicit ``ROLLBACK`` and raises :class:`trader_core.oms.PersistError` (the OMS then refuses to send).
* The connection is opened with ``check_same_thread=True``: only the owner thread can write (single writer).
* Fills: ``PRIMARY KEY (venue, trade_id)`` + ``INSERT OR IGNORE``; a duplicate report changes NOTHING (the order row
  is only updated in the same transaction when the fill row was really inserted).
* Recovery: committed transactions are recovered by SQLite from the WAL after a kill (no close / no checkpoint);
  :meth:`open` re-checks ``schema_version`` and runs ``PRAGMA quick_check``.

Schema (``OMS_SCHEMA_VERSION`` = 1, all numbers as exact Decimal TEXT):

  oms_meta(key PK, value)                       schema_version, created_ms
  oms_orders(client_order_id PK, intent_id, group_id, role, leg, attempt, venue, symbol, native_symbol, side, qty,
             price, order_type, tif, reduce_only, expiry_ms, risk_ref, status, filled_qty, filled_notional, fees_usd,
             created_ms, updated_ms, submitted_ms, client_order_index UNIQUE, nonce, cancel_nonce, exchange_order_id,
             reason)
  oms_fills(venue, trade_id, client_order_id -> oms_orders, qty, price, fee_usd, liquidity, ts_ms,
            PRIMARY KEY (venue, trade_id))
  oms_cursors(name PK, value INTEGER)           lighter.client_order_index, lighter.nonce
  oms_events(id PK AUTOINCREMENT, client_order_id, ts_ms, from_status, to_status, detail)   append-only audit
  oms_groups(group_id PK, intent_id, symbol, flow, buy_venue, sell_venue, primary_venue, hedge_venue, target_qty,
             status, created_ms, updated_ms, detail)
"""
from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping, Sequence

from trader_core.dec import dstr
from trader_core.models import Side, VenueId
from trader_core.oms import (FillReport, GroupRecord, LegRole, OrderRequest, OrderSnapshot, OrderStatus, OrderType,
                             PersistError, StoredState, TimeInForce)

OMS_SCHEMA_VERSION = 1
MAX_BUSY_TIMEOUT_MS = 2_000

DDL = (
    "CREATE TABLE IF NOT EXISTS oms_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS oms_orders (client_order_id TEXT PRIMARY KEY, intent_id TEXT NOT NULL,"
    " group_id TEXT NOT NULL, role TEXT NOT NULL, leg INTEGER NOT NULL, attempt INTEGER NOT NULL, venue TEXT NOT NULL,"
    " symbol TEXT NOT NULL, native_symbol TEXT NOT NULL, side TEXT NOT NULL, qty TEXT NOT NULL, price TEXT NOT NULL,"
    " order_type TEXT NOT NULL, tif TEXT NOT NULL, reduce_only INTEGER NOT NULL, expiry_ms INTEGER NOT NULL,"
    " risk_ref TEXT NOT NULL, status TEXT NOT NULL, filled_qty TEXT NOT NULL, filled_notional TEXT NOT NULL,"
    " fees_usd TEXT NOT NULL, created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL, submitted_ms INTEGER,"
    " client_order_index INTEGER UNIQUE, nonce INTEGER, cancel_nonce INTEGER, exchange_order_id TEXT, reason TEXT)",
    "CREATE INDEX IF NOT EXISTS ix_oms_orders_status ON oms_orders (status)",
    "CREATE INDEX IF NOT EXISTS ix_oms_orders_group ON oms_orders (group_id)",
    "CREATE TABLE IF NOT EXISTS oms_fills (venue TEXT NOT NULL, trade_id TEXT NOT NULL,"
    " client_order_id TEXT NOT NULL REFERENCES oms_orders(client_order_id), qty TEXT NOT NULL, price TEXT NOT NULL,"
    " fee_usd TEXT NOT NULL, liquidity TEXT NOT NULL, ts_ms INTEGER NOT NULL, PRIMARY KEY (venue, trade_id))",
    "CREATE TABLE IF NOT EXISTS oms_cursors (name TEXT PRIMARY KEY, value INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS oms_events (id INTEGER PRIMARY KEY AUTOINCREMENT, client_order_id TEXT NOT NULL,"
    " ts_ms INTEGER NOT NULL, from_status TEXT NOT NULL, to_status TEXT NOT NULL, detail TEXT)",
    "CREATE TABLE IF NOT EXISTS oms_groups (group_id TEXT PRIMARY KEY, intent_id TEXT NOT NULL, symbol TEXT NOT NULL,"
    " flow TEXT NOT NULL, buy_venue TEXT NOT NULL, sell_venue TEXT NOT NULL, primary_venue TEXT, hedge_venue TEXT,"
    " target_qty TEXT NOT NULL, status TEXT NOT NULL, created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL,"
    " detail TEXT)",
)
_ORDER_COLS = ("client_order_id", "intent_id", "group_id", "role", "leg", "attempt", "venue", "symbol", "native_symbol",
               "side", "qty", "price", "order_type", "tif", "reduce_only", "expiry_ms", "risk_ref", "status",
               "filled_qty", "filled_notional", "fees_usd", "created_ms", "updated_ms", "submitted_ms",
               "client_order_index", "nonce", "cancel_nonce", "exchange_order_id", "reason")
_GROUP_COLS = ("group_id", "intent_id", "symbol", "flow", "buy_venue", "sell_venue", "primary_venue", "hedge_venue",
               "target_qty", "status", "created_ms", "updated_ms", "detail")


class OmsSchemaError(RuntimeError):
    pass


def _order_row(o: OrderSnapshot) -> tuple:
    r = o.request
    return (o.client_order_id, r.intent_id, r.group_id, r.role.value, r.leg, r.attempt, r.venue.value,
            r.canonical_symbol, r.native_symbol, r.side.value, dstr(r.qty), dstr(r.price), r.order_type.value,
            r.tif.value, int(r.reduce_only), r.expiry_ms, r.risk_ref, o.status.value, dstr(o.filled_qty),
            dstr(o.filled_notional), dstr(o.fees_usd), o.created_ms, o.updated_ms, o.submitted_ms,
            o.client_order_index, o.nonce, o.cancel_nonce, o.exchange_order_id, o.reason)


def _order_from(row: sqlite3.Row) -> OrderSnapshot:
    req = OrderRequest(intent_id=row["intent_id"], group_id=row["group_id"], role=LegRole(row["role"]), leg=row["leg"],
                       attempt=row["attempt"], venue=VenueId(row["venue"]), canonical_symbol=row["symbol"],
                       native_symbol=row["native_symbol"], side=Side(row["side"]), qty=Decimal(row["qty"]),
                       price=Decimal(row["price"]), order_type=OrderType(row["order_type"]), tif=TimeInForce(row["tif"]),
                       risk_ref=row["risk_ref"], reduce_only=bool(row["reduce_only"]), expiry_ms=row["expiry_ms"])
    return OrderSnapshot(row["client_order_id"], req, OrderStatus(row["status"]), Decimal(row["filled_qty"]),
                         Decimal(row["filled_notional"]), Decimal(row["fees_usd"]), row["created_ms"], row["updated_ms"],
                         row["submitted_ms"], row["client_order_index"], row["nonce"], row["cancel_nonce"],
                         row["exchange_order_id"], row["reason"] or "")


def _group_row(g: GroupRecord) -> tuple:
    return (g.group_id, g.intent_id, g.canonical_symbol, g.flow, g.buy_venue.value, g.sell_venue.value,
            None if g.primary_venue is None else g.primary_venue.value,
            None if g.hedge_venue is None else g.hedge_venue.value, dstr(g.target_qty), g.status, g.created_ms,
            g.updated_ms, g.detail)


def _group_from(row: sqlite3.Row) -> GroupRecord:
    pv, hv = row["primary_venue"], row["hedge_venue"]
    return GroupRecord(row["group_id"], row["intent_id"], row["symbol"], row["flow"], VenueId(row["buy_venue"]),
                       VenueId(row["sell_venue"]), None if pv is None else VenueId(pv),
                       None if hv is None else VenueId(hv), Decimal(row["target_qty"]), row["status"],
                       row["created_ms"], row["updated_ms"], row["detail"] or "")


class SqliteOmsStore:
    def __init__(self, path: str | Path, *, busy_timeout_ms: int = MAX_BUSY_TIMEOUT_MS, created_ms: int = 0) -> None:
        if busy_timeout_ms > MAX_BUSY_TIMEOUT_MS or busy_timeout_ms < 0:
            raise ValueError(f"busy_timeout must be within [0, {MAX_BUSY_TIMEOUT_MS}] ms")
        self.path = str(path)
        self.busy_timeout_ms = busy_timeout_ms
        self.conn: sqlite3.Connection | None = None
        self.created_ms = created_ms
        self.fail_next = 0                        # fault injection (tests): raise inside the next N transactions

    def open(self) -> SqliteOmsStore:
        c = sqlite3.connect(self.path, isolation_level=None, check_same_thread=True,
                            timeout=self.busy_timeout_ms // 1000)
        c.row_factory = sqlite3.Row
        c.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        mode = c.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            raise OmsSchemaError(f"could not enable WAL (journal_mode={mode})")
        c.execute("PRAGMA synchronous=FULL")
        c.execute("PRAGMA foreign_keys=ON")
        ok = c.execute("PRAGMA quick_check").fetchone()[0]
        if ok != "ok":
            raise OmsSchemaError(f"quick_check failed: {ok}")
        c.execute("BEGIN IMMEDIATE")
        try:
            for stmt in DDL:
                c.execute(stmt)
            row = c.execute("SELECT value FROM oms_meta WHERE key='schema_version'").fetchone()
            if row is None:
                c.execute("INSERT INTO oms_meta VALUES ('schema_version', ?)", (str(OMS_SCHEMA_VERSION),))
                c.execute("INSERT INTO oms_meta VALUES ('created_ms', ?)", (str(self.created_ms),))
            elif row[0] != str(OMS_SCHEMA_VERSION):
                raise OmsSchemaError(f"OMS schema_version {row[0]} != {OMS_SCHEMA_VERSION}")
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            c.close()
            raise
        self.conn = c
        return self

    def pragmas(self) -> dict[str, object]:
        assert self.conn is not None
        return {k: self.conn.execute(f"PRAGMA {k}").fetchone()[0]
                for k in ("journal_mode", "synchronous", "busy_timeout", "foreign_keys")}

    # ------------------------------------------------------------------ transactional writes
    def _tx(self, fn: Callable[[sqlite3.Connection], object]) -> object:
        c = self.conn
        if c is None:
            raise PersistError("store not open")
        try:
            c.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise PersistError(f"cannot begin transaction: {exc}") from exc
        try:
            out = fn(c)
            if self.fail_next > 0:
                self.fail_next -= 1
                raise sqlite3.OperationalError("injected failure before COMMIT")
            c.execute("COMMIT")
            return out
        except BaseException as exc:
            try:
                c.execute("ROLLBACK")                # explicit rollback: nothing of this transaction persists
            except sqlite3.Error:
                pass
            if isinstance(exc, (sqlite3.Error, ValueError, TypeError)):
                raise PersistError(f"{type(exc).__name__}: {exc} (rolled back)") from exc
            raise

    def commit(self, *, orders: Sequence[OrderSnapshot] = (), cursors: Mapping[str, int] | None = None,
               events: Sequence[tuple[str, int, str, str, str]] = (), groups: Sequence[GroupRecord] = ()) -> None:
        def run(c: sqlite3.Connection) -> None:
            ph = ",".join("?" * len(_ORDER_COLS))
            for o in orders:
                c.execute(f"INSERT OR REPLACE INTO oms_orders ({','.join(_ORDER_COLS)}) VALUES ({ph})", _order_row(o))
            for k, v in (cursors or {}).items():
                c.execute("INSERT INTO oms_cursors VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                          (k, v))
            c.executemany("INSERT INTO oms_events (client_order_id, ts_ms, from_status, to_status, detail)"
                          " VALUES (?,?,?,?,?)", list(events))
            gph = ",".join("?" * len(_GROUP_COLS))
            for g in groups:
                c.execute(f"INSERT OR REPLACE INTO oms_groups ({','.join(_GROUP_COLS)}) VALUES ({gph})", _group_row(g))
        self._tx(run)

    def commit_fill(self, fill: FillReport, order: OrderSnapshot,
                    events: Sequence[tuple[str, int, str, str, str]] = ()) -> bool:
        def run(c: sqlite3.Connection) -> bool:
            cur = c.execute("INSERT OR IGNORE INTO oms_fills VALUES (?,?,?,?,?,?,?,?)",
                            (fill.venue.value, fill.trade_id, fill.client_order_id, dstr(fill.qty), dstr(fill.price),
                             dstr(fill.fee_usd), fill.liquidity, fill.ts_ms))
            if cur.rowcount == 0:
                return False                         # duplicate (venue, trade_id): write nothing else
            ph = ",".join("?" * len(_ORDER_COLS))
            c.execute(f"INSERT OR REPLACE INTO oms_orders ({','.join(_ORDER_COLS)}) VALUES ({ph})", _order_row(order))
            c.executemany("INSERT INTO oms_events (client_order_id, ts_ms, from_status, to_status, detail)"
                          " VALUES (?,?,?,?,?)", list(events))
            return True
        return bool(self._tx(run))

    # ------------------------------------------------------------------ reads
    def load(self) -> StoredState:
        c = self.conn
        if c is None:
            raise PersistError("store not open")
        orders = tuple(_order_from(r) for r in c.execute("SELECT * FROM oms_orders ORDER BY created_ms, client_order_id"))
        fills = tuple(FillReport(VenueId(r["venue"]), r["trade_id"], r["client_order_id"], Decimal(r["qty"]),
                                 Decimal(r["price"]), Decimal(r["fee_usd"]), r["liquidity"], r["ts_ms"])
                      for r in c.execute("SELECT * FROM oms_fills ORDER BY ts_ms, venue, trade_id"))
        cursors = MappingProxyType({r["name"]: r["value"] for r in c.execute("SELECT * FROM oms_cursors")})
        groups = tuple(_group_from(r) for r in c.execute("SELECT * FROM oms_groups ORDER BY created_ms, group_id"))
        return StoredState(orders, fills, cursors, groups)

    def count(self, table: str) -> int:
        assert self.conn is not None and table in ("oms_orders", "oms_fills", "oms_events", "oms_groups", "oms_cursors")
        return int(self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    def close(self, checkpoint: bool = True) -> None:
        if self.conn is None:
            return
        if checkpoint:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.conn.close()
        self.conn = None

    def kill(self) -> None:
        """Test helper: abandon the connection WITHOUT close / checkpoint (simulates a killed process: the WAL file
        stays on disk with every committed transaction; a new store on the same path must recover from it)."""
        if self.conn is not None:
            _ZOMBIES.append(self.conn)            # keep it un-closed (a close would checkpoint the WAL)
            self.conn = None


_ZOMBIES: list[sqlite3.Connection] = []


__all__ = ["MAX_BUSY_TIMEOUT_MS", "OMS_SCHEMA_VERSION", "OmsSchemaError", "SqliteOmsStore"]
