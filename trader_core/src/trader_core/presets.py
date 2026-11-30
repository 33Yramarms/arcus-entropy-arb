"""Deployment presets: calibrated default configuration bundles (PURE data, no I/O).

``green-poke-1`` — Tokyo VPS. One-way network latency per venue as measured on that node and reported by the
operator (t31u, 2026-12-01): Arcus 17 ms, Lighter 153 ms, Hyperliquid 420 ms. The Lighter account tier adds its
documented taker speed bump on top (registry ``LIGHTER_TIERS``): Standard 300 ms, Premium 140 ms (Plus 300 ms).
These feed ``EvaluatorConfig.network_latency_ms`` and therefore the evaluator latency penalty:

    latency_penalty = latency_bps_per_ms × Σ over the 4 taker trades (speed bump + network ms)

e.g. Arcus↔Lighter Standard = 0.01 × (2×17 + 2×(300+153)) = 9.40 bps, Premium = 0.01 × (2×17 + 2×(140+153))
= 6.20 bps; HL↔Lighter Standard 17.46 / Premium 14.26 bps; Arcus↔HL 8.74 bps.
``latency_bps_per_ms`` (0.01), slippage (0.5 bps / trade) and the risk limits are still PLACEHOLDERS until RTH
adverse-selection data exists [待标定]. The preset's risk limits are fail-closed on stablecoin peg data.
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
    ev = EvaluatorConfig(network_latency_ms=GREEN_POKE_1_NETWORK_MS)
    risk = RiskLimits(max_stablecoin_depeg_bps=Decimal(30), max_peg_age_ms=300_000, require_peg_data=True)
    runtime = MappingProxyType({v: VenueRuntimeConfig() for v in VenueId})
    return DeploymentPreset(name=f"green-poke-1/{lighter_tier}", node="green-poke-1 (Tokyo)", lighter_tier=lighter_tier,
                            evaluator=ev, risk=risk, venue_runtime=runtime,
                            source="operator-reported green-poke-1 latency (t31u, 2026-12-01): "
                                   "Arcus 17 ms / Lighter 153 ms / Hyperliquid 420 ms")


PRESETS: Mapping[str, Callable[[str], DeploymentPreset]] = MappingProxyType({"green-poke-1": green_poke_1})

__all__ = ["GREEN_POKE_1_NETWORK_MS", "PRESETS", "DeploymentPreset", "green_poke_1"]
