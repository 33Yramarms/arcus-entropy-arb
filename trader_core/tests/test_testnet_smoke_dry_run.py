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
