"""Sprint 5B: run_testnet_smoke.py --dry-run-sign stays offline; redaction; derived DMS wait."""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from pathlib import Path

import pytest

from trader_core.exec_base import REDACTED, install_redaction

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_testnet_smoke.py"


def _mod():
    spec = importlib.util.spec_from_file_location("run_testnet_smoke", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["run_testnet_smoke"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_dms_wait_is_derived_from_window_not_hard_65s() -> None:
    m = _mod()
    assert m.dms_wait_ms(60_000) == 65_000            # Arcus/HL default window + 5 s
    assert m.dms_wait_ms(360_000) == 365_000          # Lighter default 360 s window + 5 s
    assert m.dms_wait_ms(360_000) != 65_000




def test_redaction_filter_strips_secret_bearing_fields(caplog: pytest.LogCaptureFixture) -> None:
    import logging
    install_redaction()
    log = logging.getLogger("trader_core.exec_test")
    with caplog.at_level(logging.INFO):
        log.info("api_key=%s signature=%s", "deadbeefcafebabe", "aabbcc")
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "deadbeefcafebabe" not in text
    assert REDACTED in text or "***" in text


def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """cwd + wipe venue env so a developer shell / leftover os.environ cannot leak into dry-run."""
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith(("LIGHTER_", "ARCUS_", "HL_")):
            monkeypatch.delenv(k, raising=False)


def test_dry_run_sign_exits_zero_without_env(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_env(monkeypatch, tmp_path)
    m = _mod()
    rc = m.main(["--venues", "arcus,lighter", "--symbol", "BTC", "--q-usd", "20", "--dry-run-sign",
                 "--test-dms-kill", "--config", str(ROOT / "config" / "instruments.json")])
    assert rc == 0
    out = capsys.readouterr().out
    assert "dry_run=True" in out and "ok" in out
    assert "market_id=4096" in out  # RH testnet BTC, not hardcoded mainnet 1
    assert "365" in out or "wait_ms=365000" in out
    assert "NOT a hard 65 s" in out or "not a hard" in out.lower() or "NOT a hard-coded 65" in out or "NOT a hard 65" in out
    assert "Arcus testnet fixture BBO mid=" in out
    assert "far=" in out and "57359.575" not in out  # must be tick-aligned, not the raw 0.95 * mid


def test_dry_run_sign_does_not_load_dotenv_even_if_illegal_index_file_exists(
        tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: a .env with LIGHTER_TESTNET_API_KEY_INDEX=0 must not break --dry-run-sign."""
    _isolate_env(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text(
        "LIGHTER_TESTNET_API_KEY_INDEX=0\nLIGHTER_TESTNET_DMS_KEY_INDEX=1\n",
        encoding="utf-8",
    )
    # Also drop a decoy at a fake ROOT. The real ROOT/.env must not be loaded either:
    # we wrap load_dotenv so a regression that calls it would inject the illegal index.
    m = _mod()
    loads: list[str] = []

    def _boom_load(path):  # type: ignore[no-untyped-def]
        loads.append(str(path))
        os.environ["LIGHTER_TESTNET_API_KEY_INDEX"] = "0"
        os.environ["LIGHTER_TESTNET_DMS_KEY_INDEX"] = "1"

    monkeypatch.setattr(m, "load_dotenv", _boom_load)
    # Point m.ROOT at tmp so if the script still did load_dotenv(ROOT / ".env") it would hit our decoy too.
    # Keep fixture/config paths working by not replacing ROOT; the wrapper above is the assertion.
    rc = m.main(["--venues", "arcus,lighter", "--symbol", "BTC", "--q-usd", "20", "--dry-run-sign",
                 "--config", str(ROOT / "config" / "instruments.json")])
    assert rc == 0
    assert loads == [], f"dry-run must not load any .env, got {loads}"
    assert "LIGHTER_TESTNET_API_KEY_INDEX" not in os.environ
    assert "ok" in capsys.readouterr().out


def test_phase2_place_floors_buy_to_tick_for_mid_60378_5(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from decimal import Decimal
    from trader_core.models import Side, VenueId

    class _Fake:
        async def submit_order(self, order):
            self.order = order
        async def cancel_order(self, order):
            pass

    _isolate_env(monkeypatch, tmp_path)
    m = _mod()
    fake = _Fake()
    mid = Decimal("60378.5")
    notes = asyncio.run(m.phase2_place(
        {VenueId.LIGHTER: fake}, "BTC", {VenueId.LIGHTER: "BTC"},
        Decimal("20"), {VenueId.LIGHTER: mid},
        {VenueId.LIGHTER: {"tick": Decimal("0.1"), "lot": Decimal("0.0001"),
                           "min_base": Decimal("0"), "min_quote": Decimal("0")}},
        1, dry=True,
    ))
    assert fake.order.request.price == Decimal("57359.5")
    assert fake.order.request.side is Side.BUY
    assert "far=57359.5" in "\n".join(notes)



def test_dry_run_sign_covers_hyperliquid(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_env(monkeypatch, tmp_path)
    m = _mod()
    rc = m.main(["--venues", "arcus,lighter,hyperliquid", "--symbol", "BTC", "--q-usd", "20",
                 "--dry-run-sign", "--config", str(ROOT / "config" / "instruments.json")])
    assert rc == 0
    out = capsys.readouterr().out
    assert "ok" in out
    assert "hyperliquid:" in out and "far=" in out


def test_dms_kill_open_then_canceled_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from decimal import Decimal
    from trader_core.clock import FakeClock
    from trader_core.exec_base import DeadManAck
    from trader_core.models import VenueId
    from trader_core.oms import OrderStatus, QueryResult, VenueOrderState
    from conftest import T0

    _isolate_env(monkeypatch, tmp_path)
    m = _mod()
    clock = FakeClock(T0)
    D = Decimal

    class Fake:
        def __init__(self, venue: VenueId, window: int, *, auto_cancel: bool = True) -> None:
            self.venue = venue
            self.window = window
            self.auto_cancel = auto_cancel
            self.orders: dict = {}
            self.canceled: list[str] = []
            self.armed: int | None = None
            self.disarmed = False

        async def submit_order(self, order):
            vs = VenueOrderState(order.client_order_id, OrderStatus.ACKED, D(0), (), None, "open")
            self.orders[order.client_order_id] = vs

        async def query_order(self, cid: str):
            vs = self.orders.get(cid)
            if (vs is not None and self.auto_cancel and self.armed is not None
                    and clock.now_ms() >= self.armed and vs.status is OrderStatus.ACKED):
                vs = VenueOrderState(cid, OrderStatus.CANCELED, D(0), (), None, "canceled")
                self.orders[cid] = vs
            return QueryResult(found=vs)

        async def set_dead_man_switch(self, deadline_ms):
            if deadline_ms is None:
                self.disarmed = True
                self.armed = None
            else:
                self.armed = deadline_ms
                self.disarmed = False
            return DeadManAck(self.venue, deadline_ms, clock.now_ms())

        async def cancel_order(self, order):
            self.canceled.append(order.client_order_id)

        async def query_positions(self):
            return ()

        async def query_balances(self):
            return ()

    async def advance(ms: int) -> None:
        clock.advance(ms)

    arcus = Fake(VenueId.ARCUS, 60_000)
    lighter = Fake(VenueId.LIGHTER, 360_000)
    specs = {VenueId.ARCUS: {"tick": D("0.1"), "lot": D("0.0001"), "min_base": D(0), "min_quote": D(0)},
             VenueId.LIGHTER: {"tick": D("0.1"), "lot": D("0.0001"), "min_base": D(0), "min_quote": D(0)}}
    notes = asyncio.run(m.run_dms_kill(
        {VenueId.ARCUS: arcus, VenueId.LIGHTER: lighter}, "BTC",
        {VenueId.ARCUS: "BTC-USD", VenueId.LIGHTER: "BTC"},
        D("20"), {VenueId.ARCUS: D("60000"), VenueId.LIGHTER: D("60000")},
        specs, {VenueId.ARCUS: 60_000, VenueId.LIGHTER: 360_000}, clock,
        dry=False, sleep_ms=advance,
    ))
    text = "\n".join(notes)
    assert "CANCELED" in text and "filled_qty=0" in text
    assert arcus.disarmed and lighter.disarmed
    assert arcus.canceled == [] and lighter.canceled == []
    assert clock.now_ms() == T0 + 365_000


def test_dms_kill_still_open_fails_and_fallback_cancels(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from decimal import Decimal
    from trader_core.clock import FakeClock
    from trader_core.exec_base import DeadManAck
    from trader_core.models import VenueId
    from trader_core.oms import OrderStatus, QueryResult, VenueOrderState
    from conftest import T0

    _isolate_env(monkeypatch, tmp_path)
    m = _mod()
    clock = FakeClock(T0)
    D = Decimal

    class Fake:
        def __init__(self) -> None:
            self.venue = VenueId.ARCUS
            self.orders: dict = {}
            self.canceled: list[str] = []
            self.disarmed = False
            self.armed = None

        async def submit_order(self, order):
            self.orders[order.client_order_id] = VenueOrderState(
                order.client_order_id, OrderStatus.ACKED, D(0), (), None, "open")

        async def query_order(self, cid: str):
            return QueryResult(found=self.orders.get(cid))

        async def set_dead_man_switch(self, deadline_ms):
            if deadline_ms is None:
                self.disarmed = True
                self.armed = None
            else:
                self.armed = deadline_ms
            return DeadManAck(self.venue, deadline_ms, clock.now_ms())

        async def cancel_order(self, order):
            self.canceled.append(order.client_order_id)

        async def query_positions(self):
            return ()

        async def query_balances(self):
            return ()

    async def advance(ms: int) -> None:
        clock.advance(ms)

    fake = Fake()
    specs = {VenueId.ARCUS: {"tick": D("0.1"), "lot": D("0.0001"), "min_base": D(0), "min_quote": D(0)}}
    with pytest.raises(m.SmokeCheckError, match="CANCELED"):
        asyncio.run(m.run_dms_kill(
            {VenueId.ARCUS: fake}, "BTC", {VenueId.ARCUS: "BTC-USD"},
            D("20"), {VenueId.ARCUS: D("60000")}, specs, {VenueId.ARCUS: 60_000}, clock,
            dry=False, sleep_ms=advance,
        ))
    assert fake.canceled and fake.disarmed


def test_phase3_fill_then_flat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from decimal import Decimal
    from trader_core.clock import FakeClock
    from trader_core.exec_base import VenueBalance, VenuePosition
    from trader_core.models import Side, VenueId
    from trader_core.oms import OrderStatus, QueryResult, VenueOrderState
    from conftest import T0

    _isolate_env(monkeypatch, tmp_path)
    m = _mod()
    clock = FakeClock(T0)
    D = Decimal

    class Fake:
        def __init__(self, venue: VenueId, native: str) -> None:
            self.venue, self.native = venue, native
            self.orders: dict = {}
            self.pos = D(0)
            self.flatten = 0

        async def submit_order(self, order):
            if order.request.reduce_only:
                self.pos = D(0)
            else:
                self.pos = order.request.qty if order.request.side is Side.BUY else -order.request.qty
            vs = VenueOrderState(order.client_order_id, OrderStatus.FILLED, order.request.qty, (), None, "filled")
            self.orders[order.client_order_id] = vs

        async def query_order(self, cid: str):
            return QueryResult(found=self.orders.get(cid))

        async def query_positions(self):
            return (VenuePosition(self.venue, self.native, self.pos, D("60000") if self.pos else None),)

        async def query_balances(self):
            return (VenueBalance(self.venue, "USDC", D("500"), D("500")),)

        async def query_account_trades(self, **kw):
            return {"code": 200, "trades": []}

    fakes = {VenueId.ARCUS: Fake(VenueId.ARCUS, "BTC-USD"),
             VenueId.LIGHTER: Fake(VenueId.LIGHTER, "BTC")}
    specs = {v: {"tick": D("0.1"), "lot": D("0.0001"), "min_base": D(0), "min_quote": D(0)} for v in fakes}
    mids = {v: D("60000") for v in fakes}
    natives = {VenueId.ARCUS: "BTC-USD", VenueId.LIGHTER: "BTC"}
    notes = asyncio.run(m.run_phase3_roundtrip(
        fakes, "BTC", natives, D("20"), mids, specs, {}, clock, dry=False,
    ))
    text = "\n".join(notes)
    assert "both venues flat" in text
    assert fakes[VenueId.ARCUS].pos == 0 and fakes[VenueId.LIGHTER].pos == 0


def test_phase3_leftover_position_fails_and_flattens(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from decimal import Decimal
    from trader_core.clock import FakeClock
    from trader_core.exec_base import VenueBalance, VenuePosition
    from trader_core.models import VenueId
    from trader_core.oms import OrderStatus, QueryResult, VenueOrderState
    from conftest import T0

    _isolate_env(monkeypatch, tmp_path)
    m = _mod()
    clock = FakeClock(T0)
    D = Decimal

    class Fake:
        def __init__(self) -> None:
            self.venue = VenueId.ARCUS
            self.native = "BTC-USD"
            self.orders: dict = {}
            self.pos = D(0)
            self.flatten_cids: list[str] = []

        async def submit_order(self, order):
            if "flatten" in order.request.intent_id:
                self.flatten_cids.append(order.client_order_id)
                self.pos = D(0)
            elif order.request.reduce_only:
                self.pos = D("0.0001")  # leftover
            else:
                self.pos = order.request.qty
            vs = VenueOrderState(order.client_order_id, OrderStatus.FILLED, order.request.qty, (), None, "filled")
            self.orders[order.client_order_id] = vs

        async def query_order(self, cid: str):
            return QueryResult(found=self.orders.get(cid))

        async def query_positions(self):
            return (VenuePosition(self.venue, self.native, self.pos, D("60000") if self.pos else None),)

        async def query_balances(self):
            return (VenueBalance(self.venue, "USDG", D("500"), D("500")),)

    fake = Fake()
    specs = {VenueId.ARCUS: {"tick": D("0.1"), "lot": D("0.0001"), "min_base": D(0), "min_quote": D(0)}}
    with pytest.raises(m.SmokeCheckError, match="is not 0"):
        asyncio.run(m.run_phase3_roundtrip(
            {VenueId.ARCUS: fake}, "BTC", {VenueId.ARCUS: "BTC-USD"},
            D("20"), {VenueId.ARCUS: D("60000")}, specs, {}, clock, dry=False,
        ))
    assert fake.flatten_cids, "safety flatten must be attempted"
