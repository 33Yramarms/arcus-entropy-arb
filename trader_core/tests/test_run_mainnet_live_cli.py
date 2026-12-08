"""Sprint 6C: run_mainnet_live.py CLI (offline). Refusals happen before any network / credential / adapter; the
pre-flight refusal path and a 1 s no-signal run use stub executors and a fake transport (no socket)."""
from __future__ import annotations

import importlib.util
import json
import pathlib
from typing import Any

import pytest

from test_live_mainnet import GOOD, MainStub
from test_mainnet_shadow import _fetch
from trader_core.clock import SystemClock
from trader_core.models import VenueId

ROOT = pathlib.Path(__file__).resolve().parents[1]
A, L = VenueId.ARCUS, VenueId.LIGHTER
LIVE = ["--live", "--i-understand-mainnet-live"]


def _script():
    spec = importlib.util.spec_from_file_location("run_mainnet_live", ROOT / "scripts" / "run_mainnet_live.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _boom(*_a: Any, **_k: Any) -> Any:
    raise AssertionError("refused configs must not reach the network / credentials / adapters")


@pytest.mark.parametrize("argv", [
    [],                                                     # no flags at all: never a silent live default
    ["--live"],
    ["--i-understand-mainnet-live"],
    LIVE + ["--q-usd", "30.01"],
    LIVE + ["--q-usd", "0"],
    LIVE + ["--max-cycles", "4"],
    LIVE + ["--max-cycles", "0"],
    LIVE + ["--duration-s", "601"],
    LIVE + ["--modes", "maker"],
    LIVE + ["--symbol", "UNKNOWN"],
    LIVE + ["--slippage-bps", "501"],
    LIVE + ["--max-mid-diff-bps", "0"],
])
def test_refused_configs_exit_1_with_zero_calls(argv: list, capsys: Any) -> None:
    assert _script().main(argv, fetch=_boom, build=_boom) == 1
    assert "refused" in capsys.readouterr().err


def test_defaults_and_hard_caps() -> None:
    cli = _script()
    lim, rl, modes = cli.validate(cli.parse_args(LIVE))
    assert (str(lim.q_usd), lim.max_cycles, lim.duration_s) == ("15", 1, 180)
    assert [m.value for m in modes] == ["MAKER_A_TAKER_B"] and rl.max_cross_venue_mid_diff_bps == 100
    lim, _, modes = cli.validate(cli.parse_args(LIVE + ["--q-usd", "30", "--max-cycles", "3", "--duration-s", "600",
                                                        "--modes", "all"]))
    assert (str(lim.q_usd), lim.max_cycles, lim.duration_s, len(modes)) == ("30", 3, 600, 2)


def _builder(stubs: dict, health: Any = None) -> Any:
    def build(guard: Any, clock: Any, registry: Any) -> Any:
        return stubs, (health or (lambda: dict(GOOD))), 4, 5
    return build


def test_missing_environment_credentials_refuse_with_exit_1(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    cli = _script()
    for k in cli.CRED_VARS:
        monkeypatch.delenv(k, raising=False)
    assert cli.main(LIVE + ["--out-dir", str(tmp_path)], fetch=_fetch) == 1
    rep = json.loads((tmp_path / "mainnet_live_report.json").read_text())
    assert rep["venue_orders_submitted"] == 0 and "missing required environment variable" in " ".join(rep["notes"])


@pytest.mark.parametrize("case", ["testnet_signer", "single_key", "position", "margin", "dms"])
def test_preflight_refusals_exit_1_and_write_a_report(case: str, tmp_path: Any) -> None:
    clock = SystemClock()
    stubs = {A: MainStub(A, clock, "BTC-USD"), L: MainStub(L, clock, "BTC")}
    health = None
    if case == "testnet_signer":
        health = lambda: {**GOOD, "env": "testnet", "chainId": 300}  # noqa: E731
    elif case == "single_key":
        health = lambda: {**GOOD, "singleKeyMode": True, "dmsKeyIndex": 4}  # noqa: E731
    elif case == "position":
        stubs[L].pos = stubs[L].pos + 1
    elif case == "margin":
        stubs[A].available = stubs[A].available * 0
    else:
        stubs[L].dms_fail = True
    code = _script().main(LIVE + ["--out-dir", str(tmp_path)], fetch=_fetch, build=_builder(stubs, health),
                          transport_factory=_boom)
    assert code == 1
    assert all(s.submits == 0 and s.cancels == 0 for s in stubs.values())
    rep = json.loads((tmp_path / "mainnet_live_report.json").read_text())
    assert rep["preflight"]["ok"] is False and rep["stop_reason"] == "preflight_refused"
    assert (tmp_path / "mainnet_live_report.md").exists() and (tmp_path / "orders.jsonl").exists()


class _QuietTransport:
    def __init__(self, *_a: Any) -> None:
        self.ran = False

    async def run(self, stop: Any) -> None:
        self.ran = True
        await stop.wait()


def test_admitted_run_without_books_sends_nothing_and_writes_all_outputs(tmp_path: Any) -> None:
    clock = SystemClock()
    stubs = {A: MainStub(A, clock, "BTC-USD"), L: MainStub(L, clock, "BTC")}
    tr: list = []

    def factory(*a: Any) -> Any:
        tr.append(_QuietTransport(*a))
        return tr[-1]
    code = _script().main(LIVE + ["--duration-s", "1", "--out-dir", str(tmp_path)], fetch=_fetch,
                          build=_builder(stubs), transport_factory=factory)
    assert code == 0 and tr and tr[0].ran
    assert all(s.submits == 0 for s in stubs.values())                         # no books -> no opportunity
    assert all(s.dms_calls and s.dms_calls[-1] is None for s in stubs.values())  # armed, then disarm_all
    for f in ("mainnet_live_report.json", "mainnet_live_report.md", "orders.jsonl", "oms.sqlite"):
        assert (tmp_path / f).exists(), f
    rep = json.loads((tmp_path / "mainnet_live_report.json").read_text())
    assert rep["preflight"]["ok"] is True and rep["environment"] == "mainnet" and rep["exit_code"] == 0
    assert rep["ws_urls"] == {"arcus": "wss://api.arcus.xyz/v1/ws",
                              "lighter": "wss://mainnet.zklighter.elliot.ai/stream?readonly=true"}
