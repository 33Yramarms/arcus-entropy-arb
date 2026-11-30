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


def test_src_is_scanned() -> None:
    names = {p.name for p in SRC}
    assert {"clock.py", "models.py", "registry.py", "aggregator.py", "evaluator.py", "risk.py", "storage.py",
            "arcus.py", "hyperliquid.py", "lighter.py", "base.py"} <= names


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
    for path in SRC:
        text = path.read_text()
        hits = [m.group(0) for m in BANNED.finditer(text)]
        assert not hits, f"{path}: {hits}"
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
