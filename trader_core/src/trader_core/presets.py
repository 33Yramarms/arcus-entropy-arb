"""Deployment presets: calibrated default configuration bundles (PURE data, no I/O).

``green-poke-1`` — Tokyo VPS. One-way network latency per venue as measured on that node and reported by the
operator (t31u, 2026-12-01): Arcus 17 ms, Lighter 153 ms, Hyperliquid 420 ms. The Lighter account tier adds its
documented taker speed bump on top (registry ``LIGHTER_TIERS``): Standard 300 ms, Premium 140 ms (Plus 300 ms).
These feed ``EvaluatorConfig.network_latency_ms`` and therefore the evaluator latency penalty:

    latency_penalty = latency_bps_per_ms × Σ over the 4 taker trades (speed bump + network ms)

Sprint 5B calibration (Tokyo green-poke-1, 30 min mid-RTH, user t36u): ``latency_bps_per_ms = 0.0025``
(was the 0.01 placeholder). At 0.01 the latency term inverted Standard maker vs Premium ranking; at 0.005
the model sat on the Arcus-maker / Lighter-maker boundary (2.265 vs 2.25 bps). 0.0025 makes
``modes=all`` prefer **Arcus Maker + Lighter Standard Taker** (MAKER_A_TAKER_B on the Arcus–Lighter pair):
maker-path latency = 0.0025 × 2 × (17 + 300 + 153) = 2.35 bps.

        latency_penalty = latency_bps_per_ms × Σ relevant taker legs (speed bump + network ms)

Slippage (0.5 bps / trade) and maker adverse-selection remain placeholders [待标定]. Risk limits are
fail-closed on peg data; low-wear sessions also get ``max_single_round_trip_wear_bps=15`` and
``max_daily_wear_budget_usd=50``.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Callable, Mapping

from trader_core.aggregator import VenueRuntimeConfig
from trader_core.evaluator import EvaluatorConfig
from trader_core.models import VenueId
from trader_core.registry import LIGHTER_TIERS, InstrumentRegistry, SpecError
from trader_core.risk import RiskLimits

GREEN_POKE_1_NETWORK_MS: Mapping[VenueId, int] = MappingProxyType(
    {VenueId.ARCUS: 17, VenueId.LIGHTER: 153, VenueId.HYPERLIQUID: 420})


@dataclass(frozen=True)
class DeploymentPreset:
    name: str
    node: str
    lighter_tier: str
    evaluator: EvaluatorConfig
    risk: RiskLimits
    venue_runtime: Mapping[VenueId, VenueRuntimeConfig]
    source: str

    def effective_taker_latency_ms(self, venue: VenueId) -> int:
        """One taker trade's exposure time on ``venue``: network + speed bump (Lighter tier)."""
        bump = LIGHTER_TIERS[self.lighter_tier].taker_latency_ms if venue is VenueId.LIGHTER else 0
        return self.evaluator.network_latency_ms.get(venue, 0) + bump

    def apply_tier(self, registry: InstrumentRegistry) -> InstrumentRegistry:
        """Registry copy using this preset's Lighter tier (the live registry is not mutated)."""
        return registry.copy_with_lighter_tier(self.lighter_tier)


def green_poke_1(lighter_tier: str = "standard") -> DeploymentPreset:
    if lighter_tier not in LIGHTER_TIERS:
        raise SpecError(f"unknown Lighter tier {lighter_tier!r}")
    ev = EvaluatorConfig(network_latency_ms=GREEN_POKE_1_NETWORK_MS, latency_bps_per_ms=Decimal("0.0025"))
    risk = RiskLimits(max_stablecoin_depeg_bps=Decimal(30), max_peg_age_ms=300_000, require_peg_data=True)
    runtime = MappingProxyType({v: VenueRuntimeConfig() for v in VenueId})
    return DeploymentPreset(name=f"green-poke-1/{lighter_tier}", node="green-poke-1 (Tokyo)", lighter_tier=lighter_tier,
                            evaluator=ev, risk=risk, venue_runtime=runtime,
                            source="operator-reported green-poke-1 latency (t31u, 2026-12-01): "
                                   "Arcus 17 ms / Lighter 153 ms / Hyperliquid 420 ms")


PRESETS: Mapping[str, Callable[[str], DeploymentPreset]] = MappingProxyType({"green-poke-1": green_poke_1})

__all__ = ["GREEN_POKE_1_NETWORK_MS", "PRESETS", "DeploymentPreset", "green_poke_1"]
