"""Sprint 6B: LighterExecution under EnvironmentGuard("mainnet") — dual-key isolation + signer /health checks.

Offline only: a stub signer; no network, no real key material.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from conftest import T0, make_registry
from trader_core.clock import FakeClock
from trader_core.exec_base import LIGHTER_MAINNET, LIGHTER_RH_TESTNET, EnvironmentGuard, EnvironmentViolation
from trader_core.exec_lighter import (MAINNET_CHAIN_ID, LighterExecution, RecordingSigner,
                                      check_mainnet_signer_health)

GOOD = {"ok": True, "chainId": 304, "singleKeyMode": False, "tradeKeyIndex": 4, "dmsKeyIndex": 5, "env": "mainnet"}


class HealthSigner(RecordingSigner):
    def __init__(self, health: dict[str, Any]) -> None:
        super().__init__()
        self._h = health
        self.health_calls = 0

    def health(self) -> dict[str, Any]:
        self.health_calls += 1
        return dict(self._h)


def _main(signer: Any = None, api: int = 4, dms: int = 5, **kw: Any) -> LighterExecution:
    return LighterExecution(EnvironmentGuard("mainnet"), FakeClock(T0), make_registry(),
                            signer=signer or HealthSigner(GOOD), account_index=1, api_key_index=api,
                            dms_key_index=dms, dry_run=True, **kw)


def test_mainnet_defaults_bind_the_mainnet_profile_and_chain_304() -> None:
    ad = _main()
    assert ad.environment == "mainnet" and ad.chain_id == MAINNET_CHAIN_ID == 304
    assert ad.profile is LIGHTER_MAINNET and ad.rest_url == "https://mainnet.zklighter.elliot.ai"


def test_mainnet_refuses_single_key_mode() -> None:
    with pytest.raises(EnvironmentViolation, match="single-key"):
        _main(api=4, dms=4)


def test_mainnet_refuses_testnet_profile_and_chain_300_and_466324() -> None:
    with pytest.raises(EnvironmentViolation):
        _main(profile=LIGHTER_RH_TESTNET)
    for chain in (300, 466324):
        with pytest.raises(EnvironmentViolation):
            _main(chain_id=chain)


def test_testnet_guard_refuses_the_mainnet_profile_and_keeps_single_key() -> None:
    with pytest.raises(EnvironmentViolation):
        LighterExecution(EnvironmentGuard(), FakeClock(T0), make_registry(), signer=RecordingSigner(),
                         account_index=1, api_key_index=4, dms_key_index=5, profile=LIGHTER_MAINNET)
    ad = LighterExecution(EnvironmentGuard(), FakeClock(T0), make_registry(), signer=RecordingSigner(),
                          account_index=1, api_key_index=4, dms_key_index=4, dry_run=True)
    assert ad.environment == "testnet" and ad.single_key_mode and ad.verify_signer_health() == {}


@pytest.mark.parametrize("patch", [
    {"chainId": 300}, {"chainId": 466324}, {"chainId": "304"}, {"singleKeyMode": True}, {"singleKeyMode": None},
    {"env": "testnet"}, {"env": None}, {"dmsKeyIndex": 4}, {"tradeKeyIndex": 6},
])
def test_bad_health_bodies_are_refused(patch) -> None:
    with pytest.raises(EnvironmentViolation):
        check_mainnet_signer_health({**GOOD, **patch}, trade_key_index=4, dms_key_index=5)


def test_good_health_passes_and_is_required_before_any_mainnet_verb() -> None:
    check_mainnet_signer_health(GOOD, trade_key_index=4, dms_key_index=5)
    bad = HealthSigner({**GOOD, "singleKeyMode": True})
    ad = _main(signer=bad)
    with pytest.raises(EnvironmentViolation):
        asyncio.run(ad.set_dead_man_switch(T0 + 600_000))
    assert bad.calls == []                                   # nothing was signed
    good = HealthSigner(GOOD)
    ad2 = _main(signer=good)
    assert ad2.verify_signer_health()["env"] == "mainnet" and good.health_calls == 1


def test_mainnet_signer_without_health_is_refused() -> None:
    ad = _main(signer=RecordingSigner())
    with pytest.raises(EnvironmentViolation, match="/health"):
        ad.verify_signer_health()
