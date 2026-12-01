"""Sprint 5B: run_testnet_smoke.py --dry-run-sign stays offline; redaction; derived DMS wait."""
from __future__ import annotations

import importlib.util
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


def test_dry_run_sign_exits_zero_without_env(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    m = _mod()
    rc = m.main(["--venues", "arcus,lighter", "--symbol", "BTC", "--q-usd", "20", "--dry-run-sign",
                 "--test-dms-kill", "--config", str(ROOT / "config" / "instruments.json")])
    assert rc == 0
    out = capsys.readouterr().out
    assert "dry_run=True" in out and "ok" in out
    assert "market_id=4096" in out  # RH testnet BTC, not hardcoded mainnet 1
    assert "365" in out or "wait_ms=365000" in out
    assert "NOT a hard 65 s" in out or "not a hard" in out.lower() or "NOT a hard-coded 65" in out or "NOT a hard 65" in out


def test_redaction_filter_strips_secret_bearing_fields(caplog: pytest.LogCaptureFixture) -> None:
    import logging
    install_redaction()
    log = logging.getLogger("trader_core.exec_test")
    with caplog.at_level(logging.INFO):
        log.info("api_key=%s signature=%s", "deadbeefcafebabe", "aabbcc")
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "deadbeefcafebabe" not in text
    assert REDACTED in text or "***" in text
