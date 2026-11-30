"""Sprint 3A — Lighter (zkLighter) PUBLIC, READ-ONLY metadata + funding helpers (Decimal only, pure functions + GETs).

No order-entry, transaction, signer or key-handling code exists here: only documented public GET endpoints and the
public, read-only WebSocket. Every field below was read from the official docs AND a live response saved on
2026-12-01 (MYT); snapshots: ``docs_snapshot/lighter/`` and ``reports/raw/lighter_*.json`` (local, .gitignored).

Sources (docs.lighter.xyz, fetched 2026-12-01):
* REST base ``https://mainnet.zklighter.elliot.ai`` (developers/getting-started/environments.md); Robinhood Chain
  mainnet ``https://api.rh.lighter.xyz`` (same OpenAPI ``servers`` list, developers/robinhood-chain/overview.md).
* ``GET /api/v1/orderBookDetails?filter=perp`` (api/orders/orderbookdetails.md) -> ``order_book_details[]`` with
  ``symbol, market_id, market_type, status, maker_fee, taker_fee, min_base_amount, min_quote_amount, size_decimals,
  price_decimals, supported_*_decimals, multiplier, quote_multiplier, default_/min_initial_margin_fraction,
  maintenance_margin_fraction, funding_premium_multiplier, base_interest_rate, funding_clamp_small/big, mark_price,
  index_price, open_interest_usd, market_config{trading_hours, hidden, ...}, is_frozen, market_deployer``.
* ``GET /api/v1/fundings?market_id&resolution=1h&start_timestamp&end_timestamp&count_back`` (api/funding/fundings.md):
  ``fundings[] = {timestamp (Unix SECONDS), value, rate, direction ∈ {long, short}}``; at most 750 rows per call.
* WS ``wss://mainnet.zklighter.elliot.ai/stream`` (api/websocket.md); ``?readonly=true`` for read-only access from
  restricted regions (environments.md "Read-only WebSocket for restricted regions").

Units (each verified, see reports/lighter_field_verification.md):
* margin fractions are integers in 1/10_000: BTC ``min_initial_margin_fraction`` 200 = 2 % IMR = 50x, exactly the
  "Leverage 50x / IMR 2 %" row of trading/contract-specifications.md -> max leverage = 10_000 / min IMF.
* funding ``rate`` (REST) and ``funding_rate`` / ``current_funding_rate`` (WS market_stats) are PERCENT per 1-hour
  payment: ``base_interest_rate`` "0.0100" is the doc's 0.01 % InterestRate, the crypto default payment 0.0012
  (= 0.01 % / 8, 4-dp rounded) and REST ``value`` / index price = rate / 100 (BTC 0.7069 / 58 949 = 1.2e-5).
* REST ``rate`` is UNSIGNED; ``direction`` carries the sign: ``long`` = longs pay (positive rate), ``short`` = shorts
  pay. Verified live: DOT/XLM/ZORA ``direction: short`` rows equal WS ``funding_rate`` "-0.0022"/"-0.0026"/"-0.0181"
  for the same ``funding_timestamp``.
* funding period: 1 hour for every deployed market (trading/contract-specifications.md hint; trading/funding.md
  "Funding payments occur at each hour mark") — same cadence as Arcus and Hyperliquid, so no interval rescaling.
* REST ``rate`` has 4 decimals of a percent: resolution 1e-6 per hour (0.01 bp/h = 0.876 %/yr APR).
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import aiohttp

from phase0_probe.dec import BPS, D, D_opt, loads

LIGHTER_REST = "https://mainnet.zklighter.elliot.ai"
LIGHTER_RH_REST = "https://api.rh.lighter.xyz"
# readonly=true: documented read-only stream; the plain URL answers HTTP 400 code 20558 ("restricted jurisdiction")
# from some regions (observed from a US-East box on 2026-12-01). It never changes the public channel payloads.
LIGHTER_WS = "wss://mainnet.zklighter.elliot.ai/stream?readonly=true"
LIGHTER_RH_WS = "wss://api.rh.lighter.xyz/stream?readonly=true"
LIGHTER_QUOTE = "USDC"          # core-concepts.md: "min_quote_amount (in USDC)"; collateral = USDC (UTA docs)
FUNDINGS_MAX_ROWS = 750         # api/funding/fundings.md
REST_PACING_MS = 1_100          # Standard accounts / anonymous IP: 60 requests per rolling minute (rate-limits.md)
MARGIN_UNIT = Decimal(10_000)
HUNDRED = Decimal(100)
HOUR_S = 3_600

# trading/trading-fees.md + developers/reference/account-types.md (2026-12-01). Fractions of notional.
LIGHTER_FEE_TIERS: dict[str, dict[str, Any]] = {
    "standard": {"maker": Decimal(0), "taker": Decimal(0), "taker_latency_ms": 300, "maker_latency_ms": 0,
                 "cancel_modify_latency_ms": 300, "note": "default account; 1 bp on TWAP/advanced orders and RFQ"},
    "premium": {"maker": Decimal("0.00004"), "taker": Decimal("0.00028"), "taker_latency_ms": 140, "maker_latency_ms": 0,
                "cancel_modify_latency_ms": 0, "note": "0 staked LIT row; cancels + post-only have no extra latency; "
                                                       "staking discounts up to 30 % (0.28/1.96 bps at 500k LIT)"},
    "plus": {"maker": Decimal("0.00005"), "taker": Decimal("0.00005"), "taker_latency_ms": 300, "maker_latency_ms": 0,
             "cancel_modify_latency_ms": 300, "note": "0.5 bp maker/taker, higher rate limits"},
}

# trading/funding.md: FundingPremiumMultiplier is 1 for crypto, 1/2 for RWA, 1/100 for Pre-IPO / Prelaunch. Live
# ``funding_premium_multiplier`` integers are 100 / 50 / 1 (hundredths) -> used as the fallback asset class.
FPM_CLASS = {100: "crypto", 50: "rwa", 1: "preipo_prelaunch"}


@dataclass
class LighterMarket:
    symbol: str
    market_id: int
    status: str
    asset_class: str               # crypto | equity | etf | index | commodity | fx | bond | pre-ipo equity | rwa | ...
    class_source: str              # "docs_rwa_table" | "funding_premium_multiplier"
    maker_fee_raw: str             # API ``maker_fee`` string ("0.0000"); unit not documented -> see note
    taker_fee_raw: str
    min_base_amount: Decimal
    min_quote_amount: Decimal
    size_decimals: int
    price_decimals: int
    amount_step: Decimal
    price_step: Decimal
    multiplier: Decimal            # TODO: VERIFY_FROM_DOCS — schema field without description; 1 for all 246 perps
    quote_multiplier: int | None
    default_imf: Decimal           # fraction (API int / 10_000)
    min_imf: Decimal
    mmf: Decimal
    max_leverage: Decimal          # 1 / min_imf
    default_leverage: Decimal      # 1 / default_imf
    funding_premium_multiplier: int | None
    base_interest_rate_pct_8h: Decimal | None
    mark_price: Decimal | None
    index_price: Decimal | None
    open_interest_usd: Decimal | None
    is_frozen: bool
    hidden: bool
    trading_hours: str
    market_deployer: str


def rwa_types_from_docs(path: Path) -> dict[str, str]:
    """Parse the RWA ``Market Specifications`` HTML table (docs snapshot) -> {SYMBOL: type}. Names such as
    ``"GEV (isolated-only)"`` are reduced to the symbol. Types seen: equity, etf, index, commodity, fx, bond,
    pre-ipo equity. The table reflects mainnet as of 2026-10-22 (page header); newer listings fall back to FPM."""
    if not path.exists():
        return {}
    text = path.read_text()
    out: dict[str, str] = {}
    for row in re.findall(r"<tr>(.*?)</tr>", text, re.S):
        cells = [re.sub(r"<.*?>", "", c).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        if len(cells) >= 2 and cells[0] and cells[1]:
            out[cells[0].split(" ")[0].upper()] = cells[1].lower()
    return out


def parse_lighter(body: dict[str, Any], rwa_types: dict[str, str] | None = None) -> list[LighterMarket]:
    rwa_types = rwa_types or {}
    out: list[LighterMarket] = []
    for m in body.get("order_book_details") or []:
        if m.get("market_type") != "perp":
            continue
        sym = str(m["symbol"]).upper()
        fpm = m.get("funding_premium_multiplier")
        fpm = fpm if isinstance(fpm, int) and not isinstance(fpm, bool) else None
        if sym in rwa_types:
            cls, src = rwa_types[sym], "docs_rwa_table"
        else:
            cls, src = FPM_CLASS.get(fpm, "unknown") if fpm is not None else "unknown", "funding_premium_multiplier"
        min_imf = D(int(m["min_initial_margin_fraction"])) / MARGIN_UNIT
        def_imf = D(int(m["default_initial_margin_fraction"])) / MARGIN_UNIT
        cfg = m.get("market_config") or {}
        out.append(LighterMarket(
            symbol=sym, market_id=int(m["market_id"]), status=str(m.get("status", "")), asset_class=cls,
            class_source=src, maker_fee_raw=str(m.get("maker_fee")), taker_fee_raw=str(m.get("taker_fee")),
            min_base_amount=D(str(m["min_base_amount"])), min_quote_amount=D(str(m["min_quote_amount"])),
            size_decimals=int(m["size_decimals"]), price_decimals=int(m["price_decimals"]),
            amount_step=Decimal(1).scaleb(-int(m["size_decimals"])), price_step=Decimal(1).scaleb(-int(m["price_decimals"])),
            multiplier=D(str(m.get("multiplier", "1"))),
            quote_multiplier=m.get("quote_multiplier") if isinstance(m.get("quote_multiplier"), int) else None,
            default_imf=def_imf, min_imf=min_imf, mmf=D(int(m["maintenance_margin_fraction"])) / MARGIN_UNIT,
            max_leverage=(Decimal(1) / min_imf) if min_imf > 0 else Decimal(0),
            default_leverage=(Decimal(1) / def_imf) if def_imf > 0 else Decimal(0),
            funding_premium_multiplier=fpm,
            base_interest_rate_pct_8h=D_opt(None if m.get("base_interest_rate") is None else str(m["base_interest_rate"])),
            mark_price=D_opt(None if m.get("mark_price") is None else str(m["mark_price"])),
            index_price=D_opt(None if m.get("index_price") is None else str(m["index_price"])),
            open_interest_usd=D_opt(None if m.get("open_interest_usd") is None else str(m["open_interest_usd"])),
            is_frozen=bool(m.get("is_frozen")), hidden=bool(cfg.get("hidden")),
            trading_hours=str(cfg.get("trading_hours") or ""), market_deployer=str(m.get("market_deployer", ""))))
    return out


def tradable(m: LighterMarket) -> bool:
    return m.status == "active" and not m.is_frozen and not m.hidden


def funding_row_hourly(row: dict[str, Any]) -> tuple[int, Decimal]:
    """One REST ``fundings`` row -> (payment hour in epoch ms, SIGNED hourly fraction; positive = longs pay).
    ``rate`` is unsigned percent, ``direction`` gives the payer side (verified, module docstring)."""
    ts = int(row["timestamp"])
    ts_ms = ts * 1000 if ts < 10_000_000_000 else ts        # docs: seconds; "also accept" ms on input only
    rate = D(str(row["rate"])) / HUNDRED
    direction = row.get("direction")
    if direction == "short":
        rate = -rate
    elif direction != "long":
        raise ValueError(f"unknown funding direction {direction!r}")
    return ts_ms, rate


def ws_funding_pct_to_hourly(value: Any) -> Decimal | None:
    """WS ``market_stats.funding_rate`` / ``current_funding_rate``: signed percent per hour -> fraction."""
    v = D_opt(None if value is None else str(value))
    return None if v is None else v / HUNDRED


def bps_diff(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    """(a − b) / b in bps."""
    if a is None or b is None or b == 0:
        return None
    return (a - b) / b * BPS


async def get_json(session: aiohttp.ClientSession, url: str, params: dict[str, str] | None = None) -> Any:
    async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=30)) as r:
        body = await r.read()
        if r.status != 200:
            raise aiohttp.ClientResponseError(r.request_info, r.history, status=r.status,
                                              message=body[:300].decode("utf-8", "replace"))
        return loads(body)


async def order_book_details(session: aiohttp.ClientSession, base: str = LIGHTER_REST) -> Any:
    return await get_json(session, f"{base}/api/v1/orderBookDetails", {"filter": "perp"})


async def funding_history(session: aiohttp.ClientSession, market_id: int, start_ms: int, end_ms: int,
                          base: str = LIGHTER_REST) -> tuple[list[tuple[int, Decimal]], list[dict[str, Any]]]:
    """Hourly funding payments in [start_ms, end_ms] (paged forward, ≤ 750 rows per call, 60 req/min pacing).
    Returns (sorted unique (hour_ms, signed hourly fraction), raw rows)."""
    out: dict[int, Decimal] = {}
    raw: list[dict[str, Any]] = []
    t = start_ms
    while t < end_ms:
        body = await get_json(session, f"{base}/api/v1/fundings", {
            "market_id": str(market_id), "resolution": "1h", "start_timestamp": str(t),
            "end_timestamp": str(end_ms), "count_back": "0"})
        rows = body.get("fundings") or []
        raw += rows
        for r in rows:
            ts, rate = funding_row_hourly(r)
            out[ts] = rate
        await asyncio.sleep(REST_PACING_MS / 1000)
        if len(rows) < FUNDINGS_MAX_ROWS:
            break
        last = max(int(r["timestamp"]) for r in rows) * 1000
        if last + 1 <= t:
            break
        t = last + 1
    return sorted(out.items()), raw
