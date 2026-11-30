"""Sprint 4A: replay of LIVE captures (2026-12-01 ~03:45 MYT, US box) through the unchanged Sans-I/O adapters.

Verifies against reality what Sprint 3B could only take from the docs:
* HL: l2 for BTC / io:NVDA / io:SNDK + activeAssetCtx multiplexed on ONE socket; routing by coin; compressed ``c``
  diffs (the dominant form) and plain ``u`` diffs; ``activeAssetCtx.ctx.oraclePx`` present as a decimal string.
* Arcus ``oraclePrices``: ``contents = {epoch, prices[]}``, rows ``{marketDisplayName, marketId, price, markPrice}``
  plus ``oracleEpoch`` (µs) / ``markEpochNanos`` on updates; the first ``subscribed`` frame has ``epoch: 0``; rows
  without ``oracleEpoch`` are mark-only updates that repeat the last oracle ``price``. Subscribing without ``id``
  streams every market (one row per frame after a full ``subscribed`` frame).
"""
from __future__ import annotations

import json
import pathlib
from collections import Counter
from decimal import Decimal

from trader_core.adapters import ArcusAdapter, HyperliquidAdapter
from trader_core.dec import loads

FIX = pathlib.Path(__file__).resolve().parent / "fixtures"


def _frames(name: str) -> list[tuple[int, dict]]:
    out = []
    for line in (FIX / name).read_text().splitlines():
        row = json.loads(line)
        out.append((row["recv_ms"], loads(row["raw"])))
    return out


def test_hl_single_socket_multiplex_replay() -> None:
    coins = ["BTC", "io:NVDA", "io:SNDK"]
    hl = HyperliquidAdapter(coins)
    hl.on_connected(0)
    updated: Counter = Counter()
    oracle: Counter = Counter()
    kinds: Counter = Counter()
    for recv, msg in _frames("live_hl_multiplex_trimmed.jsonl"):
        d = msg.get("data")
        kinds[(msg.get("channel"), tuple(sorted(d)) if isinstance(d, dict) else None)] += 1
        res = hl.handle(msg, recv)
        assert not res.error and not res.invalidated and not res.reconnect, res
        if msg.get("channel") == "l2":
            updated.update(res.updated)
        for coin, px, src in res.oracle:
            assert isinstance(px, Decimal) and px > 0 and src == "hl.activeAssetCtx.oraclePx"
            oracle[coin] += 1
    assert kinds[("subscriptionResponse", ("method", "subscription"))] == 6
    assert kinds[("l2", ("c",))] > kinds[("l2", ("u",))] > 0           # compressed diffs dominate live
    assert hl.unrouted == 0 and all(st.resyncs == 0 for st in hl.coins.values())
    assert set(oracle) == set(coins) and min(oracle.values()) >= 5
    for c in coins:
        b = hl.coins[c].book
        assert b.ready and hl.coins[c].diffs > 10 and b.bids and b.asks and max(b.bids) < min(b.asks)


def test_arcus_oracle_prices_live_structure_per_market() -> None:
    ar = ArcusAdapter(["NVDA-USD", "BTC-USD", "SNDK-USD"], with_funding=False)
    ar.on_connected(0)
    got: Counter = Counter()
    row_keys: Counter = Counter()
    first = None
    for recv, msg in _frames("live_arcus_oracle_trimmed.jsonl"):
        if msg.get("channel") == "oraclePrices":
            c = msg["contents"]
            assert set(c) == {"epoch", "prices"}
            if msg["type"] == "subscribed":
                assert c["epoch"] == 0
            for row in c["prices"]:
                row_keys[frozenset(row)] += 1
                assert row["marketDisplayName"] == msg["id"]           # per-id subscription: own market only
        res = ar.handle(msg, recv)
        for name, px, src in res.oracle:
            assert isinstance(px, Decimal) and px > 0 and src == "arcus.oraclePrices.price"
            got[name] += 1
            first = first or (name, px)
    assert set(got) == {"NVDA-USD", "BTC-USD", "SNDK-USD"}
    base = frozenset({"marketDisplayName", "marketId", "price", "markPrice"})
    assert base in row_keys                                            # subscribed rows
    assert base | {"oracleEpoch", "markEpochNanos"} in row_keys        # oracle updates
    assert base | {"markEpochNanos"} in row_keys                       # mark-only updates (price repeated)


def test_arcus_oracle_prices_all_markets_stream_filters_to_subscribed() -> None:
    ar = ArcusAdapter(["NVDA-USD", "SNDK-USD"], with_funding=False)
    frames = _frames("live_arcus_oracle_all_markets_trimmed.jsonl")
    sub = next(m for _r, m in frames if m.get("type") == "subscribed")
    assert sub["id"] == "" and len(sub["contents"]["prices"]) > 20
    names = set()
    for recv, msg in frames:
        names |= {n for n, _p, _s in ar.handle(msg, recv).oracle}
    assert names <= {"NVDA-USD", "SNDK-USD"} and "NVDA-USD" in names
