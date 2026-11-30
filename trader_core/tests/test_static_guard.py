"""Static safety guard for trader_core (modelled on phase0_probe/tests/test_discovery_and_static.py):
no float anywhere in src, no system-time reads outside clock.py, no network / transaction / key material."""
from __future__ import annotations

import ast
import pathlib
import re
from decimal import Decimal

import pytest

from trader_core.dec import D, loads
from trader_core.models import FeeTier, OrderLevel

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = sorted((ROOT / "src").rglob("*.py"))
SCRIPTS = sorted((ROOT / "scripts").rglob("*.py"))
# Sprint 4A boundary: the transport is the ONLY module allowed to import network libraries / open sockets.
NETWORK_ALLOWED = {"live_transport.py"}


def test_src_is_scanned() -> None:
    names = {p.name for p in SRC}
    assert {"clock.py", "models.py", "registry.py", "aggregator.py", "evaluator.py", "risk.py", "storage.py",
            "arcus.py", "hyperliquid.py", "lighter.py", "base.py", "live_transport.py", "registry_sync.py",
            "hl_format.py", "presets.py", "instruments.py",
            # Sprint 4B
            "oms.py", "oms_store.py", "positions.py", "coordinator.py", "paper_exchange.py", "replay.py"} <= names


def test_no_float_anywhere_in_src() -> None:
    for path in SRC:
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            assert not (isinstance(node, ast.Constant) and isinstance(node.value, float)), f"float literal in {path}"
            if isinstance(node, ast.Name):
                assert node.id != "float", f"'float' referenced in {path}:{node.lineno}"
            if isinstance(node, ast.Attribute):
                assert node.attr not in ("fromfloat", "from_float", "as_integer_ratio"), f"{node.attr} in {path}"


def test_system_time_only_in_clock_module() -> None:
    for path in SRC:
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                if any(m in ("time", "datetime") for m in mods):
                    assert path.name == "clock.py" and mods == ["time"], f"time/datetime import in {path}"
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "time":
                assert path.name == "clock.py" and node.attr == "time_ns", f"time.{node.attr} in {path}"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "now_ms", f"free now_ms() call in {path}:{node.lineno} (use an injected Clock)"
            if isinstance(node, ast.Attribute) and node.attr in ("utcnow", "monotonic", "perf_counter"):
                raise AssertionError(f"{node.attr} in {path}")


BANNED = re.compile(r"placeOrder|cancelOrder|scheduleCancel|private_?key|signing|eth_account|nacl|ed25519|secp256k1|"
                    r"/exchange\b|\"action\"|api_?secret|sendTx|changeAccountTier|ctypes|cffi|\.so\b|mnemonic|"
                    r"seed_?phrase", re.IGNORECASE)
NETWORK_MODULES = {"websockets", "aiohttp", "requests", "httpx", "socket", "urllib", "http", "ssl", "asyncio.streams"}


def test_read_only_no_keys_no_transactions_no_network() -> None:
    for path in SRC + SCRIPTS:
        text = path.read_text()
        hits = [m.group(0) for m in BANNED.finditer(text)]
        assert not hits, f"{path}: {hits}"
    for path in SRC:
        if path.name in NETWORK_ALLOWED:
            continue
        text = path.read_text()
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    assert a.name.split(".")[0] not in NETWORK_MODULES, f"network import {a.name} in {path}"
            if isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] not in NETWORK_MODULES, f"network import in {path}"


def test_no_last_trade_price_inputs() -> None:
    for path in SRC:
        text = path.read_text()
        assert "lastTradePrice" not in text and "last_trade_price" not in text, path


def test_runtime_decimal_guards_refuse_float() -> None:
    v = loads('{"a": 0.1, "b": [1.5e-7, 2]}')
    assert isinstance(v["a"], Decimal) and isinstance(v["b"][0], Decimal)
    with pytest.raises(TypeError):
        D(0.1)
    with pytest.raises(TypeError):
        D(True)
    with pytest.raises(TypeError):
        OrderLevel(100.5, Decimal(1))          # type: ignore[arg-type]
    with pytest.raises(TypeError):
        FeeTier("x", Decimal(0), 2.8)          # type: ignore[arg-type]


# ------------------------------------------------------------------ Sprint 4A: Sans-I/O boundary
PURE_MODULES = {"models.py", "evaluator.py", "risk.py", "registry.py", "registry_sync.py", "hl_format.py", "presets.py",
                "aggregator.py", "dec.py", "clock.py", "instruments.py",
                # Sprint 4B: execution stack is Sans-I/O too (no network, no file I/O, no storage import)
                "oms.py", "positions.py", "coordinator.py", "paper_exchange.py", "replay.py"}
ASYNCIO_NET_ATTRS = {"open_connection", "start_server", "create_connection", "create_datagram_endpoint",
                     "sock_connect", "getaddrinfo", "open_unix_connection", "start_unix_server", "create_server"}


def _imports(tree: ast.AST) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            out.add(node.module or "")
    return out


def test_network_io_only_in_live_transport() -> None:
    users = set()
    for path in SRC:
        mods = {m.split(".")[0] for m in _imports(ast.parse(path.read_text()))}
        if mods & NETWORK_MODULES:
            users.add(path.name)
    assert users == NETWORK_ALLOWED, users


def test_adapters_and_pure_modules_are_sans_io() -> None:
    adapters = [p for p in SRC if p.parent.name == "adapters"]
    assert len(adapters) == 5
    pure = [p for p in SRC if p.name in PURE_MODULES and p.parent.name == "trader_core"] + adapters
    assert len(pure) == len(PURE_MODULES) + 5
    for path in pure:
        tree = ast.parse(path.read_text())
        mods = _imports(tree)
        assert not {m.split(".")[0] for m in mods} & NETWORK_MODULES, path
        assert "trader_core.live_transport" not in mods, f"{path} imports the transport"
        assert "trader_core.storage" not in mods or path.name not in PURE_MODULES, f"{path} imports storage"
        if path.parent.name == "adapters":
            assert "asyncio" not in mods, f"adapter {path.name} imports asyncio (adapters are synchronous state machines)"
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr not in ASYNCIO_NET_ATTRS, f"{path}:{node.lineno} uses asyncio network API {node.attr}"
            if isinstance(node, ast.Name):
                assert node.id not in ("open",) or path.name == "registry_sync.py", f"file I/O in {path}"


# ------------------------------------------------------------------ Sprint 4B: execution stack boundaries
SQLITE_ALLOWED = {"storage.py", "oms_store.py"}          # local file persistence only (never network)
GATEWAY_METHODS = {"submit", "cancel", "query", "poll"}


def test_sqlite_only_in_the_two_stores() -> None:
    users = {p.name for p in SRC if "sqlite3" in {m.split(".")[0] for m in _imports(ast.parse(p.read_text()))}}
    assert users == SQLITE_ALLOWED, users


def test_paper_exchange_is_the_only_gateway_implementation() -> None:
    """The OMS talks to an abstract ExchangeGateway; this sprint the ONLY concrete implementation is PaperExchange
    (no class anywhere else in src implements submit/cancel/query/poll)."""
    impls = []
    for path in SRC:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ClassDef):
                methods = {n.name for n in node.body if isinstance(n, ast.FunctionDef)}
                if GATEWAY_METHODS <= methods:
                    impls.append((path.name, node.name))
    assert sorted(impls) == [("oms.py", "ExchangeGateway"), ("paper_exchange.py", "PaperExchange")], impls


def test_execution_stack_never_touches_transport_or_network() -> None:
    for name in ("oms.py", "oms_store.py", "positions.py", "coordinator.py", "paper_exchange.py", "replay.py"):
        path = next(p for p in SRC if p.name == name)
        mods = _imports(ast.parse(path.read_text()))
        assert not {m.split(".")[0] for m in mods} & NETWORK_MODULES, name
        assert "trader_core.live_transport" not in mods, name
    replay = (ROOT / "scripts" / "run_paper_replay.py").read_text()
    mods = _imports(ast.parse(replay))
    assert not {m.split(".")[0] for m in mods} & NETWORK_MODULES and "trader_core.live_transport" not in mods


def test_oms_refuses_orders_without_risk_approval_static() -> None:
    """Every OrderRequest reaches the store only through OrderManager.reserve, which checks the RiskDecision."""
    text = next(p for p in SRC if p.name == "oms.py").read_text()
    reserve = text[text.index("    def reserve("):text.index("    # ------------------------------------------------------------------ submit")]
    assert "RiskNotApproved" in reserve and "decision.approved" in reserve and "risk_ref" in reserve
