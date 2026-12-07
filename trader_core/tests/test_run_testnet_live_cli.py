"""Sprint 6A: run_testnet_live.py CLI refusals (offline: every refusal happens before any socket / credential)."""
from __future__ import annotations

import importlib.util
import pathlib

import pytest

from trader_core.exec_base import EnvironmentGuard, EnvironmentViolation
from trader_core.live_testnet import LiveConfigError
from trader_core.models import VenueId

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _script():
    spec = importlib.util.spec_from_file_location("run_testnet_live", ROOT / "scripts" / "run_testnet_live.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def cli(monkeypatch):
    mod = _script()

    def no_network(*_a, **_k):
        raise AssertionError("refused configs must not reach the network")
    monkeypatch.setattr(mod, "build_registry", no_network)
    monkeypatch.setattr(mod, "build_execution", no_network)
    return mod


@pytest.mark.parametrize("argv", [
    ["--live"],                                            # live without the explicit flag
    ["--q-usd", "50.01"],                                  # above the hard cap
    ["--q-usd", "0"],
    ["--slippage-bps", "501"],
    ["--max-cycles", "0"],
    ["--duration-s", "0"],
    ["--symbol", "ETH"],
])
def test_refused_configs_exit_1_before_network(cli, argv, capsys) -> None:
    assert cli.main(argv) == 1
    assert "refused" in capsys.readouterr().err


def test_defaults_are_shadow_with_documented_caps(cli) -> None:
    mode, lim = cli.validate(cli.parse_args([]))
    assert mode == "shadow" and lim.q_usd == 20 and lim.max_cycles == 2
    assert lim.duration_ms == 300_000 and lim.slippage_bps == 50
    mode, lim = cli.validate(cli.parse_args(["--live", "--i-understand-testnet-live", "--q-usd", "50"]))
    assert mode == "live" and lim.q_usd == 50


def test_ws_urls_are_testnet_and_lighter_readonly(cli) -> None:
    urls = cli.testnet_urls(EnvironmentGuard("testnet"))
    assert urls[VenueId.LIGHTER] == "wss://api.rh-testnet.lighter.xyz/stream?readonly=true"
    assert "testnet" in urls[VenueId.ARCUS]


def test_mainnet_ws_or_chain_304_is_refused(cli, monkeypatch) -> None:
    monkeypatch.setattr(cli, "LIGHTER_TESTNET_WS", "wss://mainnet.zklighter.elliot.ai/stream?readonly=true")
    with pytest.raises(EnvironmentViolation):
        cli.testnet_urls(EnvironmentGuard("testnet"))
    monkeypatch.setattr(cli, "LIGHTER_TESTNET_WS", "wss://api.rh-testnet.lighter.xyz/stream?readonly=true")
    monkeypatch.setattr(cli, "TESTNET_CHAIN_ID", 304)
    with pytest.raises(EnvironmentViolation):
        cli.testnet_urls(EnvironmentGuard("testnet"))
    monkeypatch.setattr(cli, "ARCUS_WS", "wss://api.arcus.xyz/v1/ws")
    monkeypatch.setattr(cli, "TESTNET_CHAIN_ID", 300)
    with pytest.raises(EnvironmentViolation):
        cli.testnet_urls(EnvironmentGuard("testnet"))


def test_live_config_error_is_a_value_error() -> None:
    assert issubclass(LiveConfigError, ValueError)
