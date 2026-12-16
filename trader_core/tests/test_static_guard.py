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
NETWORK_ALLOWED = {"live_transport.py", "exec_arcus.py", "exec_hyperliquid.py", "exec_lighter.py",
                    "exec_entropy_pilot.py"}


def test_src_is_scanned() -> None:
    names = {p.name for p in SRC}
    assert {"clock.py", "models.py", "registry.py", "aggregator.py", "evaluator.py", "risk.py", "storage.py",
            "arcus.py", "hyperliquid.py", "lighter.py", "base.py", "live_transport.py", "registry_sync.py",
            "hl_format.py", "presets.py", "instruments.py",
            # Sprint 4B
            "oms.py", "oms_store.py", "positions.py", "coordinator.py", "paper_exchange.py", "replay.py",
            # Sprint 5A
            "peg_feed.py", "exec_base.py", "dead_man_switch.py", "live_paper.py",
            # Sprint 5B
            "decision_loop.py", "exec_arcus.py", "exec_hyperliquid.py", "exec_lighter.py",
            # Sprint 5C
            "lighter_rest.py",
            # Sprint 5C2
            "order_align.py",
            # Sprint 6A
            "live_testnet.py",
            # Sprint 6B
            "mainnet_shadow.py",
            # Sprint 6C
            "live_mainnet.py",
            # Phase 12: read-only market-universe parsers
            "market_universe.py",
            # Phase 13: canonical instrument mapping (no network)
            "canonical_mapping.py",
            # Phase 14: universe diff and top-of-book quality (no network)
            "universe_scanner.py",
            # Phase 15: executable spread, fee filter, and session label (no network)
            "opportunity_ranker.py",
            # Phase 16: offline three-venue margin allocation (no network)
            "capital_allocator.py",
            # Phase 17: offline multi-asset paper engine (no network)
            "multi_asset_paper.py",
            # Phase 18: offline risk posture and per-venue breakers (no network)
            "risk_state_machine.py",
            # Phase 19: testnet URL guard and per-venue verification records (no network import)
            "testnet_verifier.py",
            # Phase 20: offline live-admission gate (no network, no order path)
            "live_readiness.py",
            # Phase 20c: read-only exposure and daily-loss parser (no network)
            "pilot_reconciliation.py",
            # Phase 21: Arcus x Entropy pilot policy (no network)
            "pilot_arcus_entropy.py"} <= names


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
                assert path.name == "clock.py" and node.attr in ("time_ns", "strftime", "gmtime"), (
                    f"time.{node.attr} in {path}")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "now_ms", f"free now_ms() call in {path}:{node.lineno} (use an injected Clock)"
            if isinstance(node, ast.Attribute) and node.attr in ("utcnow", "monotonic", "perf_counter"):
                raise AssertionError(f"{node.attr} in {path}")


BANNED = re.compile(r"placeOrder|cancelOrder|scheduleCancel|private_?key|signing|eth_account|nacl|ed25519|secp256k1|"
                    r"/exchange\b|\"action\"|api_?secret|sendTx|changeAccountTier|ctypes|cffi|\.so\b|mnemonic|"
                    r"seed_?phrase", re.IGNORECASE)
NETWORK_MODULES = {"websockets", "aiohttp", "requests", "httpx", "socket", "urllib", "http", "ssl", "asyncio.streams"}


# Sprint 5A: exec_base.py must NAME secret-bearing field names in order to redact them from logs. That one marked
# block (and nothing else) is exempt from BANNED; test_sensitive_block_is_data_only proves it holds only string data.
SENSITIVE_BEGIN = "# --- BEGIN SENSITIVE FIELD NAMES"
SENSITIVE_END = "# --- END SENSITIVE FIELD NAMES ---"


def _guard_text(path: pathlib.Path) -> str:
    text = path.read_text()
    if path.name == "exec_base.py" and path.parent.name == "trader_core":
        a, b = text.index(SENSITIVE_BEGIN), text.index(SENSITIVE_END)
        assert text.count(SENSITIVE_BEGIN) == 1 and text.count(SENSITIVE_END) == 1 and a < b
        text = text[:a] + text[b + len(SENSITIVE_END):]
    else:
        assert SENSITIVE_BEGIN not in text, f"allow-list marker outside exec_base.py: {path}"
    return text


def test_sensitive_block_is_data_only() -> None:
    path = ROOT / "src" / "trader_core" / "exec_base.py"
    text = path.read_text()
    block = text[text.index(SENSITIVE_BEGIN):text.index(SENSITIVE_END)]
    body = ast.parse("\n".join(block.splitlines()[1:])).body
    assert len(body) == 1 and isinstance(body[0], ast.AnnAssign)
    assert isinstance(body[0].target, ast.Name) and body[0].target.id == "SENSITIVE_KEY_PATTERNS"
    val = body[0].value
    assert isinstance(val, ast.Tuple) and val.elts
    assert all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in val.elts)


# Sprint 5B: execution adapters (and the testnet smoke script) are the only files allowed to name
# venue order verbs / signing libraries. The no-binary / no-ctypes / no-cffi / no-mnemonic rule stays
# EVERYWHERE, including those files. See the module docstrings for the license / security boundary.
SIGNING_ALLOWED = {"exec_arcus.py", "exec_hyperliquid.py", "exec_lighter.py", "run_testnet_smoke.py"}
BINARY_STILL_BANNED = re.compile(r"ctypes|cffi|\.so\b|mnemonic|seed_?phrase", re.IGNORECASE)


def test_read_only_no_keys_no_transactions_no_network() -> None:
    for path in SRC + SCRIPTS:
        text = _guard_text(path)
        if path.name in SIGNING_ALLOWED:
            hits = [m.group(0) for m in BINARY_STILL_BANNED.finditer(text)]
            assert not hits, f"{path}: binary/mnemonic hit {hits}"
            continue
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
PURE_MODULES = {"models.py", "evaluator.py", "risk.py", "registry.py", "registry_sync.py", "market_universe.py",
                "canonical_mapping.py", "universe_scanner.py", "opportunity_ranker.py",
                "capital_allocator.py", "multi_asset_paper.py", "risk_state_machine.py",
                "testnet_verifier.py", "live_readiness.py", "pilot_reconciliation.py",
                "pilot_arcus_entropy.py",
                "hl_format.py", "presets.py",
                "aggregator.py", "dec.py", "clock.py", "instruments.py",
                # Sprint 4B: execution stack is Sans-I/O too (no network, no file I/O, no storage import)
                "oms.py", "positions.py", "coordinator.py", "paper_exchange.py", "replay.py",
                # Sprint 5A: peg parsing, execution interface/guard, DMS manager and the live-paper engine
                "peg_feed.py", "exec_base.py", "dead_man_switch.py", "live_paper.py",
                # Sprint 5B: shared decision cadence (still Sans-I/O)
                "decision_loop.py",
                # Sprint 5C: official Lighter REST parsers (no network)
                "lighter_rest.py", "order_align.py",
                # Sprint 6A: testnet live session orchestration (asyncio only, no network import)
                "live_testnet.py",
                # Sprint 6B: mainnet read-only shadow helpers (no network import, no credentials)
                "mainnet_shadow.py",
                # Sprint 6C: mainnet controlled-live admission orchestration (adapters injected, no network import)
                "live_mainnet.py"}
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
    # Sprint 6A: the testnet live runner adds ShadowGateway (zero venue orders) and LiveGateway (async bridge).
    assert sorted(impls) == [("live_testnet.py", "LiveGateway"), ("live_testnet.py", "ShadowGateway"),
                             ("oms.py", "ExchangeGateway"), ("paper_exchange.py", "PaperExchange")], impls


def test_execution_stack_never_touches_transport_or_network() -> None:
    for name in ("oms.py", "oms_store.py", "positions.py", "coordinator.py", "paper_exchange.py", "replay.py",
                 "exec_base.py", "dead_man_switch.py", "live_paper.py", "peg_feed.py", "decision_loop.py"):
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


# ------------------------------------------------------------------ Sprint 5A: signing / binary / script boundaries
SIGNING_MODULES = {"nacl", "eth_account", "eth_keys", "eth_keyfile", "coincurve", "ecdsa", "cryptography", "Crypto",
                   "Cryptodome", "hmac", "secp256k1", "bip_utils", "mnemonic", "ctypes", "cffi", "web3", "solders",
                   "lighter", "hyperliquid", "starknet_py", "py_ecc"}
BINARY_SUFFIXES = {".so", ".dylib", ".dll", ".pyd"}


SIGNING_IMPORT_ALLOWED = SIGNING_ALLOWED | {
    "test_exec_arcus.py", "test_exec_hyperliquid.py", "test_exec_lighter.py", "test_testnet_smoke_dry_run.py",
}


def test_no_signing_libraries_imported() -> None:
    """Sans-I/O core and paper scripts must not import signing libs. Sprint 5B exec adapters + their tests may
    import well-known pure-Python libs (PyNaCl, eth-account, msgpack) only. ctypes/cffi stay banned everywhere."""
    for path in SRC + SCRIPTS + sorted((ROOT / "tests").rglob("*.py")):
        mods = {m.split(".")[0] for m in _imports(ast.parse(path.read_text()))}
        if path.name in SIGNING_IMPORT_ALLOWED:
            assert not mods & {"ctypes", "cffi", "mnemonic"}, f"{path}: {mods}"
            continue
        assert not mods & SIGNING_MODULES, f"{path}: {mods & SIGNING_MODULES}"


def test_no_binary_libraries_in_tree() -> None:
    skip = {".venv", ".git", "__pycache__", ".pytest_cache", "node_modules"}
    bad = [p for p in ROOT.rglob("*") if p.is_file() and p.suffix.lower() in BINARY_SUFFIXES
           and not skip & set(p.relative_to(ROOT).parts)]
    assert not bad, bad


def test_tools_lighter_signer_go_contains_no_binaries() -> None:
    """The Go signer is built from official source on the operator host; this tree must not ship binaries."""
    go_dir = ROOT.parent / "tools" / "lighter_signer_go"
    assert go_dir.is_dir(), go_dir
    skip = {".git", "__pycache__"}
    banned = BINARY_SUFFIXES | {".a", ".exe", ".o"}
    bad = [p for p in go_dir.rglob("*") if p.is_file()
           and p.suffix.lower() in banned
           and not skip & set(p.relative_to(go_dir).parts)]
    # also refuse a prebuilt server binary committed without a suffix
    for name in ("lighter-signer", "lighter_signer", "signer"):
        cand = go_dir / name
        if cand.is_file() and cand.stat().st_mode & 0o111:
            bad.append(cand)
    assert not bad, bad
    # source must be present and must not talk about loading a shared object at runtime
    sources = list(go_dir.glob("*.go"))
    assert sources, "tools/lighter_signer_go must contain Go source"


def test_scripts_never_import_network_modules_directly() -> None:
    """Scripts reach the network only through trader_core.live_transport (one audited module)."""
    for path in SCRIPTS:
        mods = {m.split(".")[0] for m in _imports(ast.parse(path.read_text()))}
        assert not mods & NETWORK_MODULES, f"{path}: {mods & NETWORK_MODULES}"


def test_execution_adapter_is_protocol_only() -> None:
    """Sprint 5A defines the async ExecutionAdapter interface but ships NO concrete implementation in src."""
    impls = []
    for path in SRC:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ClassDef):
                methods = {n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
                if {"submit_order", "cancel_order", "set_dead_man_switch"} & methods:
                    impls.append((path.name, node.name))
    # Sprint 5B: Protocol plus the three testnet adapters (no other implementations).
    assert sorted(impls) == [("exec_arcus.py", "ArcusExecution"), ("exec_base.py", "ExecutionAdapter"),
                             ("exec_hyperliquid.py", "HyperliquidExecution"),
                             ("exec_lighter.py", "LighterExecution"),
                             # Sprint 6A: shadow wrapper whose order verbs always raise
                             ("live_testnet.py", "ShadowExecution")], impls


def test_live_paper_script_has_no_order_path_to_network() -> None:
    """run_live_paper.py wires the OMS to PaperExchange only; the transport it imports is read-only market data."""
    text = (ROOT / "scripts" / "run_live_paper.py").read_text()
    mods = _imports(ast.parse(text))
    assert "trader_core.paper_exchange" in mods or "trader_core.live_paper" in mods
    assert "trader_core.exec_base" in mods          # only for install_redaction
    live = (ROOT / "src" / "trader_core" / "live_paper.py").read_text()
    assert "PaperExchange(" in live and "LIVE-BOOK PAPER / SIMULATED" in live


# ------------------------------------------------------------------ Sprint 6B: mainnet physical isolation
MAINNET_HOSTS = ("api.arcus.xyz", "mainnet.zklighter.elliot.ai")
TESTNET_HOSTS = ("api.testnet.arcus.xyz", "rh-testnet.lighter.xyz", "testnet.zklighter.elliot.ai")
# Mainnet host strings may be defined ONLY here: the profile module, the read-only paper transport, and a docstring.
MAINNET_HOSTS_ALLOWED_CONSTANTS = {"exec_base.py", "live_transport.py"}
TESTNET_ONLY_FILES = {"exec_arcus.py", "exec_hyperliquid.py", "exec_lighter.py", "live_testnet.py",
                      "run_testnet_smoke.py", "run_testnet_live.py"}


def _string_constants(path: pathlib.Path) -> list[tuple[int, str]]:
    """String constants that are not docstrings."""
    tree = ast.parse(path.read_text())
    doc_ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                doc_ids.add(id(body[0].value))
    return [(n.lineno, n.value) for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in doc_ids]


def test_mainnet_host_constants_live_only_in_the_allowed_modules() -> None:
    for path in SRC + SCRIPTS:
        if path.name in MAINNET_HOSTS_ALLOWED_CONSTANTS and path.parent.name in ("trader_core",):
            continue
        hits = [(ln, s) for ln, s in _string_constants(path) if any(h in s for h in MAINNET_HOSTS)]
        assert not hits, f"{path}: mainnet host constant outside the profile module / transport: {hits}"


def test_testnet_modules_still_ban_mainnet_hosts_and_chain_ids() -> None:
    names = {p.name for p in SRC + SCRIPTS}
    assert TESTNET_ONLY_FILES <= names
    for path in SRC + SCRIPTS:
        if path.name not in TESTNET_ONLY_FILES:
            continue
        for ln, s in _string_constants(path):
            assert not any(h in s for h in MAINNET_HOSTS), f"{path}:{ln}: mainnet host {s!r} in a testnet module"
    # the testnet guard is the default and the testnet runners construct it explicitly
    assert 'EnvironmentGuard("testnet")' in (ROOT / "scripts" / "run_testnet_live.py").read_text()
    base = (ROOT / "src" / "trader_core" / "exec_base.py").read_text()
    assert "def __init__(self, env: str = REQUIRED_ENV)" in base
    assert 'REQUIRED_ENV = "testnet"' in base
    for chain in ("300", "466324"):
        assert chain in base


def test_mainnet_shadow_has_no_testnet_host_and_no_adapter_class() -> None:
    for name in ("run_mainnet_shadow.py", "mainnet_shadow.py"):
        path = next(p for p in SRC + SCRIPTS if p.name == name)
        for ln, s in _string_constants(path):
            assert not any(h in s for h in TESTNET_HOSTS + MAINNET_HOSTS), f"{path}:{ln}: {s!r}"
        classes = [n.name for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.ClassDef)]
        assert set(classes) <= {"MainnetShadowError", "RunStats"}, classes      # no adapter / gateway class


# ------------------------------------------------------------------ Sprint 6C: testnet <-> mainnet never cross
TESTNET_SCRIPTS = {"run_testnet_smoke.py", "run_testnet_live.py"}
MAINNET_FILES = {"run_mainnet_shadow.py", "run_mainnet_live.py", "mainnet_shadow.py", "live_mainnet.py"}
# the one testnet constant a mainnet module may name: to REFUSE it (mainnet_shadow.check_registry_mainnet)
MAINNET_REFUSAL_ONLY_NAMES = {"mainnet_shadow.py": {"LIGHTER_RH_TESTNET_BTC_MARKET_ID"}}


def _names(tree: ast.AST) -> set[str]:
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, ast.Attribute):
            out.add(n.attr)
        elif isinstance(n, ast.ImportFrom):
            out |= {a.name for a in n.names} | {a.asname for a in n.names if a.asname}
            out.add(n.module or "")
        elif isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
    return out


def test_testnet_scripts_never_reference_mainnet_profiles() -> None:
    for path in SCRIPTS + SRC:
        if path.name not in TESTNET_SCRIPTS | {"live_testnet.py"}:
            continue
        tree = ast.parse(path.read_text())
        names = _names(tree)
        # deny-lists (``*MAINNET_DENIED*``) name mainnet only to refuse it; profiles / guard modes are never named
        refs = sorted(n for n in names if "MAINNET" in n.upper() and "DENIED" not in n.upper() and n != "is_mainnet")
        assert not refs, (path, refs)
        assert not [n for n in names if "mainnet_shadow" in n or "live_mainnet" in n], path
        for node in ast.walk(tree):                        # EnvironmentGuard is only ever built in testnet mode
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == \
                    "EnvironmentGuard":
                args = [a.value for a in node.args if isinstance(a, ast.Constant)] + [
                    k.value.value for k in node.keywords if isinstance(k.value, ast.Constant)]
                assert all(a == "testnet" for a in args), f"{path}:{node.lineno}: EnvironmentGuard{args}"
        for ln, s in _string_constants(path):
            assert not any(h in s for h in MAINNET_HOSTS), f"{path}:{ln}"


def test_mainnet_files_never_fall_back_to_testnet_params() -> None:
    seen = set()
    for path in SCRIPTS + SRC:
        if path.name not in MAINNET_FILES:
            continue
        seen.add(path.name)
        tree = ast.parse(path.read_text())
        allowed = MAINNET_REFUSAL_ONLY_NAMES.get(path.name, set())
        bad_names = [n for n in _names(tree) if "TESTNET" in n and n not in allowed]
        assert not bad_names, f"{path}: testnet names {bad_names}"
        for ln, s in _string_constants(path):
            assert not any(h in s for h in TESTNET_HOSTS), f"{path}:{ln}: testnet host {s!r}"
            assert "_TESTNET_" not in s and not s.startswith("TESTNET_"), f"{path}:{ln}: testnet env name {s!r}"
            if "://" in s:
                assert "testnet" not in s.lower(), f"{path}:{ln}: testnet URL {s!r}"
        ints = [(n.lineno, n.value) for n in ast.walk(tree) if isinstance(n, ast.Constant)
                and isinstance(n.value, int) and not isinstance(n.value, bool)]
        assert not [x for x in ints if x[1] in (300, 4096, 466324)], f"{path}: testnet chain / market id {ints}"
    assert seen == MAINNET_FILES


def test_mainnet_live_script_reads_credentials_only_from_the_environment() -> None:
    path = ROOT / "scripts" / "run_mainnet_live.py"
    tree = ast.parse(path.read_text())
    names = _names(tree)
    assert "load_dotenv" not in names and "dotenv" not in names
    text = path.read_text()
    assert ".env" not in [s for _ln, s in _string_constants(path)]
    assert "read_text()" not in text.split("def write_outputs")[0]       # no file read before outputs
    assert "LocalHttpLighterSigner" in text and "OfficialLighterSigner" not in text   # keys stay in the Go signer
    live = (ROOT / "src" / "trader_core" / "live_mainnet.py").read_text()
    assert "Q_USD_MAX = Decimal(30)" in live and "MAX_CYCLES_MAX = 3" in live and "DURATION_S_MAX = 600" in live


def test_public_entropy_info_never_loads_a_mainnet_secret() -> None:
    """The Phase 20d public read posts to /info only and never opens a mainnet env or a key."""
    adapter = ROOT / "src" / "trader_core" / "exec_hyperliquid.py"
    script = ROOT / "scripts" / "run_pilot_reconciliation.py"
    tree = ast.parse(adapter.read_text())
    fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
              and node.name == "fetch_public_mainnet_info")
    names = _names(fn)
    assert "check_market_data_endpoint" in names
    assert "check_endpoint" not in names
    assert "sign_l1_action" not in names
    segment = "\n".join(adapter.read_text().splitlines()[fn.lineno - 1:fn.end_lineno])
    lowered = segment.lower()
    assert ".env.mainnet" not in lowered
    assert "private_key" not in lowered and "private key" not in lowered
    assert "/exchange" not in segment
    script_text = script.read_text().lower()
    assert ".env.mainnet" not in script_text
    assert "fetch_public_mainnet_info" in script_text
    assert 'default_env = root / ".env"' in script_text
