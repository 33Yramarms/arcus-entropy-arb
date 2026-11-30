"""Stablecoin peg reference feed (Sprint 5A) — PURE: parsing + degraded-state machine, no network, no clock reads.

Source: Kraken PUBLIC REST ``GET https://api.kraken.com/0/public/Ticker?pair=USDCUSD,USDTUSD,USDGUSD`` (read-only,
unauthenticated; docs: docs.kraken.com/api/docs/rest-api/get-ticker-information, snapshot excerpt in
``docs_snapshot/kraken_ticker_20261201.md``). The HTTP GET lives in ``live_transport.PegPoller`` (the only network
module); this module only turns the decoded (Decimal) body into a :class:`~trader_core.risk.StablecoinPegState`.

Verified 2026-12-01 (docs + one live GET from the box):
* response ``{"error": [], "result": {<pair key>: {"a": [ask, whole lot vol, lot vol], "b": [bid, ...],
  "c": [last, lot vol], ...}}}``; prices are decimal STRINGS (parsed to Decimal, never float);
* result keys are Kraken INTERNAL pair names, not always the requested altname: ``USDCUSD`` -> ``USDCUSD``,
  ``USDTUSD`` -> ``USDTZUSD`` (altname USDTUSD, quote ``ZUSD``), ``USDGUSD`` -> ``USDGUSD``. Both spellings are accepted.
* USDG (Arcus collateral, ``registry.VENUE_COLLATERAL``) IS listed on Kraken as ``USDGUSD`` (live 2026-12-01:
  bid 0.9999 / ask 1.0000). If Kraken ever delists it, USDG is simply missing from the snapshot and the RiskEngine's
  ``require_peg_data`` rule fails closed for cross-stablecoin opens (USDG never defaults to 1.0 here).

Price used = mid of best bid ``b[0]`` and best ask ``a[0]`` (not the last trade: a stale print must not mask a depeg).
A row is rejected (coin missing from the snapshot, reported in ``problems``) when bid/ask are missing, non-positive,
crossed, or wider than ``MAX_REF_SPREAD_BPS`` (an illiquid reference cannot certify a peg).

:class:`PegFeed` (30 s cadence, the transport calls :meth:`on_success` / :meth:`on_failure`): a failed or partial
poll marks the feed DEGRADED and emits a WARNING event; the last good snapshot is kept and ages out through
``RiskLimits.max_peg_age_ms`` (fail closed with ``require_peg_data`` — green-poke-1 preset). Recovery emits an INFO
event. Nothing here ever substitutes a hard-coded 1.0.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Mapping

from trader_core.dec import BPS, TWO, ZERO, D
from trader_core.risk import StablecoinPegState

KRAKEN_SOURCE = "kraken.public.Ticker(mid of b[0]/a[0])"
PEG_POLL_MS = 30_000
MAX_REF_SPREAD_BPS = Decimal(20)
# coin -> requested Kraken pair (altname) and the accepted result keys (internal name first)
KRAKEN_PAIRS: Mapping[str, str] = MappingProxyType({"USDC": "USDCUSD", "USDT": "USDTUSD", "USDG": "USDGUSD"})
KRAKEN_RESULT_KEYS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "USDC": ("USDCUSD",), "USDT": ("USDTZUSD", "USDTUSD"), "USDG": ("USDGUSD",)})


class PegParseError(ValueError):
    """The body is not a usable Kraken Ticker answer (error list non-empty / no result)."""


def kraken_ticker_query(coins: tuple[str, ...] = ("USDC", "USDT", "USDG")) -> str:
    """``pair=`` query value for the given coins (comma separated altnames)."""
    return ",".join(KRAKEN_PAIRS[c] for c in coins)


@dataclass(frozen=True)
class PegParse:
    state: StablecoinPegState | None
    problems: tuple[str, ...] = ()


def _mid(row: Any) -> tuple[Decimal | None, str]:
    if not isinstance(row, dict):
        return None, "row is not an object"
    a, b = row.get("a"), row.get("b")
    if not isinstance(a, list) or not isinstance(b, list) or not a or not b:
        return None, "missing a/b arrays"
    try:
        ask, bid = D(a[0]), D(b[0])
    except (TypeError, ValueError, ArithmeticError) as exc:
        return None, f"unparseable bid/ask: {exc}"
    if not ask.is_finite() or not bid.is_finite() or ask <= ZERO or bid <= ZERO:
        return None, f"non-positive bid/ask {bid}/{ask}"
    if bid > ask:
        return None, f"crossed bid {bid} > ask {ask}"
    mid = (bid + ask) / TWO
    spread = (ask - bid) / mid * BPS
    if spread > MAX_REF_SPREAD_BPS:
        return None, f"reference spread {spread:.2f} bps > {MAX_REF_SPREAD_BPS} bps"
    return mid, ""


def parse_kraken_ticker(body: Any, ts_ms: int, coins: tuple[str, ...] = ("USDC", "USDT", "USDG")) -> PegParse:
    """Decoded Kraken Ticker body -> peg snapshot of every coin that parsed (``None`` state if none did)."""
    if not isinstance(body, dict):
        raise PegParseError("Ticker body is not an object")
    errs = body.get("error")
    if errs:
        raise PegParseError(f"Kraken error: {errs}")
    result = body.get("result")
    if not isinstance(result, dict):
        raise PegParseError("Ticker body has no result object")
    prices: dict[str, Decimal] = {}
    problems: list[str] = []
    for coin in coins:
        key = next((k for k in KRAKEN_RESULT_KEYS[coin] if k in result), None)
        if key is None:
            problems.append(f"{coin}: pair {KRAKEN_PAIRS[coin]} absent from result")
            continue
        mid, why = _mid(result[key])
        if mid is None:
            problems.append(f"{coin} ({key}): {why}")
        else:
            prices[coin] = mid
    state = StablecoinPegState(MappingProxyType(prices), ts_ms, KRAKEN_SOURCE) if prices else None
    return PegParse(state, tuple(problems))


@dataclass
class PegFeed:
    """Latest good peg snapshot + DEGRADED flag. Events: (ts_ms, level, kind, detail)."""
    required: tuple[str, ...] = ("USDC", "USDG")          # settlement stablecoins of the venues (VENUE_COLLATERAL)
    poll_ms: int = PEG_POLL_MS
    last: StablecoinPegState | None = None
    degraded: bool = False
    degraded_reason: str = ""
    successes: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    next_poll_ms: int = 0
    events: list[tuple[int, str, str, str]] = field(default_factory=list)

    def due(self, now_ms: int) -> bool:
        return now_ms >= self.next_poll_ms

    def _degrade(self, now_ms: int, why: str) -> None:
        self.degraded, self.degraded_reason = True, why
        self.events.append((now_ms, "WARNING", "peg_degraded", why))

    def on_body(self, body: Any, now_ms: int) -> StablecoinPegState | None:
        """A poll answered: parse it (a parse failure counts as a failed poll)."""
        try:
            parsed = parse_kraken_ticker(body, now_ms, tuple(KRAKEN_PAIRS))
        except PegParseError as exc:
            self.on_failure(str(exc), now_ms)
            return self.last
        return self.on_success(parsed, now_ms)

    def on_success(self, parsed: PegParse, now_ms: int) -> StablecoinPegState | None:
        self.next_poll_ms = now_ms + self.poll_ms
        missing = [c for c in self.required if parsed.state is None or c not in parsed.state.prices_usd]
        if parsed.state is None:
            self.on_failure("; ".join(parsed.problems) or "no coin parsed", now_ms)
            return self.last
        self.last = parsed.state
        self.successes += 1
        if missing or parsed.problems:
            self.consecutive_failures += 1
            self._degrade(now_ms, f"partial peg snapshot (missing {missing}): " + "; ".join(parsed.problems))
            return self.last
        if self.degraded:
            self.events.append((now_ms, "INFO", "peg_recovered", f"after {self.consecutive_failures} bad polls"))
        self.degraded, self.degraded_reason, self.consecutive_failures = False, "", 0
        return self.last

    def on_failure(self, reason: str, now_ms: int) -> None:
        self.next_poll_ms = now_ms + self.poll_ms
        self.failures += 1
        self.consecutive_failures += 1
        self._degrade(now_ms, f"peg poll failed ({self.consecutive_failures} in a row): {reason[:300]}")

    def snapshot(self) -> StablecoinPegState | None:
        """What the RiskEngine gets (``peg_fn``): the last good snapshot; its age is judged by the RiskEngine."""
        return self.last


__all__ = ["KRAKEN_PAIRS", "KRAKEN_RESULT_KEYS", "KRAKEN_SOURCE", "MAX_REF_SPREAD_BPS", "PEG_POLL_MS", "PegFeed",
           "PegParse", "PegParseError", "kraken_ticker_query", "parse_kraken_ticker"]
