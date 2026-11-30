"""Default research universe: canonical symbol -> native names per venue. NO contract numbers live here; tick /
lot / min notional / market ids come from live REST (``registry_sync.build_config``) and are stored in
``trader_core/config/instruments.json`` (regenerate with ``scripts/sync_registry.py --write``), which is then checked
against live REST at every start (``registry_sync.compare`` + ``ensure_consistent``)."""
from __future__ import annotations

from trader_core.models import AssetClass, VenueId
from trader_core.registry_sync import UniverseEntry

A, H, L = VenueId.ARCUS, VenueId.HYPERLIQUID, VenueId.LIGHTER


def _crypto(sym: str) -> UniverseEntry:
    return UniverseEntry(sym, AssetClass.CRYPTO, ((A, f"{sym}-USD"), (H, sym), (L, sym)))


def _equity(sym: str) -> UniverseEntry:
    return UniverseEntry(sym, AssetClass.US_EQUITY_ETF, ((A, f"{sym}-USD"), (H, f"io:{sym}"), (L, sym)))


DEFAULT_UNIVERSE: tuple[UniverseEntry, ...] = (
    _crypto("BTC"), _crypto("ETH"), _crypto("SOL"),
    _equity("NVDA"), _equity("SNDK"), _equity("DRAM"), _equity("MU"), _equity("NBIS"), _equity("CRCL"),
    _equity("INTC"),
)

__all__ = ["DEFAULT_UNIVERSE"]
