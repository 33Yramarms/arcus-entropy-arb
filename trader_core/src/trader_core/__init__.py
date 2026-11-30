"""trader_core — Sprint 3B multi-venue core (Arcus × Entropy/Hyperliquid × Lighter).

READ-ONLY by construction: no keys, no transaction code, no network I/O in this package (adapters are pure state machines
fed with already-received frames). All money / price / size / fee / slippage values are ``decimal.Decimal``.
"""
__version__ = "0.1.0"
