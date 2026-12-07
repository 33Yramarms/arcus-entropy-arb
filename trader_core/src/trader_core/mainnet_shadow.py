"""Sprint 6B: MAINNET read-only shadow session, Sans-I/O helpers (no network imports, no credentials).

``scripts/run_mainnet_shadow.py`` owns sockets, the SystemClock and the files. This module holds everything that can
be tested offline:

* ``mainnet_guard()`` is ``EnvironmentGuard("mainnet")`` (testnet hosts, RH mainnet, chain 300 / 466324 refused);
* public spec URLs (Arcus mainnet ``/v1/markets``, Lighter mainnet ``/api/v1/orderBookDetails``) and public WS URLs
  are built from the ``ARCUS_MAINNET`` / ``LIGHTER_MAINNET`` deployment profiles and each one goes through
  ``check_market_data_endpoint``;
* the registry is overlaid from the live bodies, and the Lighter / Arcus market ids must equal the ids in those bodies
  (never a hard-coded id; the RH testnet id 4096 is refused outright);
* the session is ``TestnetLiveSession(mode="shadow")`` with NO execution adapter, NO dead man's switch and the
  ``ShadowGateway`` (zero venue orders by construction); the RiskEngine includes the 6B cross-venue mid divergence
  breaker (``CROSS_VENUE_MID_DIVERGENCE``).
"""
from __future__ import annotations

import copy
from decimal import Decimal
from typing import Any, Mapping, Sequence

from .clock import Clock
from .dec import dstr
from .decision_loop import DecisionLoopConfig
from .evaluator import EvaluatorConfig, evaluate_all
from .exec_base import ARCUS_MAINNET, LIGHTER_MAINNET, EnvironmentGuard, EnvironmentViolation
from .aggregator import MultiVenueAggregator
from .live_testnet import LIGHTER_RH_TESTNET_BTC_MARKET_ID, SessionLimits, ShadowGateway, TestnetLiveSession
from .models import PAIR_ARCUS_LIGHTER, ExecutionMode, VenueId
from .presets import MAINNET_FEE_SOURCE, mainnet_evaluator
from .oms import OmsStore
from .registry import InstrumentRegistry
from .registry_sync import parse_arcus_specs, parse_lighter_specs
from .risk import RiskEngine, RiskLimits

A, L = VenueId.ARCUS, VenueId.LIGHTER
TWO = Decimal(2)
BPS = Decimal(10_000)
MAINNET_ENV = "mainnet"
ARCUS_NATIVE = {"BTC": "BTC-USD"}
ARCUS_MARKETS_PATH = "/v1/markets"                     # Arcus public REST (same path as testnet, mainnet host)
LIGHTER_OBD_PATH = "/api/v1/orderBookDetails"          # Lighter public REST (same path as RH testnet, mainnet host)
LIGHTER_READONLY_QUERY = "?readonly=true"              # documented read-only WS stream (used on testnet since 6A)
MAINNET_SHADOW_DISCLAIMER = ("MAINNET READ-ONLY SHADOW. Public unauthenticated market data only; zero credentials "
                             "read, zero execution adapters built, zero venue orders (intended orders are logged).")


MODE_CHOICES = {"dual_taker": (ExecutionMode.DUAL_TAKER,),
                "maker_a_taker_b": (ExecutionMode.MAKER_A_TAKER_B,),
                "all": (ExecutionMode.DUAL_TAKER, ExecutionMode.MAKER_A_TAKER_B)}
MODES_DEFAULT = "maker_a_taker_b"
MAKER_SHADOW_ASSUMPTION = (
    "maker_a_taker_b in SHADOW: the Arcus maker leg is a resting POST_ONLY intent at the Arcus touch (buy at best "
    "bid / sell at best ask). Shadow cannot fill it, so the coordinator times it out and no Lighter hedge is ever "
    "intended. Wear for that mode is THEORETICAL: the evaluator assumes the maker leg fills at its quoted touch "
    "price (no queue position, no adverse selection beyond the 0.5 bps placeholder) and the Lighter hedge is a "
    "taker VWAP through visible depth.")


def parse_modes(value: str) -> tuple[ExecutionMode, ...]:
    """``--modes``: dual_taker | maker_a_taker_b | all (default maker_a_taker_b)."""
    key = str(value).strip().lower()
    if key not in MODE_CHOICES:
        raise ValueError(f"--modes must be one of {sorted(MODE_CHOICES)}, got {value!r}")
    return MODE_CHOICES[key]


class MainnetShadowError(EnvironmentViolation):
    """A mainnet shadow invariant failed (refuse to run / refuse to report)."""


def mainnet_guard() -> EnvironmentGuard:
    return EnvironmentGuard(MAINNET_ENV)


def require_mainnet_guard(guard: EnvironmentGuard) -> EnvironmentGuard:
    if getattr(guard, "env", None) != MAINNET_ENV:
        raise MainnetShadowError("the mainnet shadow runner needs EnvironmentGuard('mainnet')")
    return guard


def spec_urls(guard: EnvironmentGuard) -> dict[VenueId, str]:
    require_mainnet_guard(guard)
    urls = {A: ARCUS_MAINNET.rest_url.rstrip("/") + ARCUS_MARKETS_PATH,
            L: LIGHTER_MAINNET.rest_url.rstrip("/") + LIGHTER_OBD_PATH}
    return _checked(guard, urls)


def _checked(guard: EnvironmentGuard, urls: Mapping[VenueId, str]) -> dict[VenueId, str]:
    """Validate every URL through the guard, then keep the ORIGINAL url (the guard returns only the host)."""
    for v, u in urls.items():
        guard.check_market_data_endpoint(u, v)
    return dict(urls)


def ws_urls(guard: EnvironmentGuard) -> dict[VenueId, str]:
    require_mainnet_guard(guard)
    urls = {A: ARCUS_MAINNET.ws_url, L: LIGHTER_MAINNET.ws_url + LIGHTER_READONLY_QUERY}
    out = _checked(guard, urls)
    if LIGHTER_MAINNET.chain_id is not None:
        guard.check_chain_id(L, LIGHTER_MAINNET.chain_id)
    return out


def _set_listing(lst: dict[str, Any], live: Any) -> None:
    lst["market_id"] = live.market_id
    lst["tick_size"] = format(live.tick_size, "f")
    lst["lot_size"] = format(live.lot_size, "f")
    if live.min_notional is not None:
        lst["min_notional"] = format(live.min_notional, "f")


def overlay_specs(doc: Mapping[str, Any], arcus_markets_body: Mapping[str, Any],
                  lighter_obd_body: Mapping[str, Any], symbols: Sequence[str]) -> dict[str, Any]:
    """Replace Arcus / Lighter market_id, tick, lot and min_notional from the mainnet public bodies."""
    out = copy.deepcopy(dict(doc))
    a_specs, l_specs = parse_arcus_specs(arcus_markets_body), parse_lighter_specs(lighter_obd_body)
    want = {s.upper() for s in symbols}
    for inst in out["instruments"]:
        sym = str(inst["canonical_symbol"]).upper()
        if sym not in want:
            continue
        for lst in inst["listings"]:
            if lst.get("venue") == "lighter":
                live = l_specs.get(sym)
                if live is None:
                    raise MainnetShadowError(f"{sym} is not in the Lighter mainnet orderBookDetails body")
                _set_listing(lst, live)
            elif lst.get("venue") == "arcus":
                native = str(lst.get("native_symbol") or sym).upper()
                live = a_specs.get(native) or a_specs.get(f"{native}-USD") or a_specs.get(sym)
                if live is None:
                    raise MainnetShadowError(f"{native} is not in the Arcus mainnet /v1/markets body")
                _set_listing(lst, live)
    return out


def live_market_ids(arcus_markets_body: Mapping[str, Any], lighter_obd_body: Mapping[str, Any],
                    symbol: str) -> dict[VenueId, Any]:
    sym = symbol.upper()
    a = parse_arcus_specs(arcus_markets_body).get(ARCUS_NATIVE.get(sym, f"{sym}-USD"))
    lt = parse_lighter_specs(lighter_obd_body).get(sym)
    if a is None or lt is None:
        raise MainnetShadowError(f"{sym} missing from the mainnet spec bodies (arcus={a is not None}, "
                                 f"lighter={lt is not None})")
    return {A: a.market_id, L: lt.market_id}


def check_registry_mainnet(registry: InstrumentRegistry, symbol: str, expected_ids: Mapping[VenueId, Any]) -> None:
    """The registry must carry exactly the market ids read from the mainnet public bodies this run."""
    sym = symbol.upper()
    for v in (A, L):
        lst = registry.listing(v, sym)
        if lst is None:
            raise MainnetShadowError(f"{v.value} {sym} is not in the registry")
        if lst.market_id != expected_ids[v]:
            raise MainnetShadowError(f"{v.value} {sym} market_id {lst.market_id} != mainnet body id {expected_ids[v]}")
    if sym == "BTC" and registry.listing(L, sym).market_id == LIGHTER_RH_TESTNET_BTC_MARKET_ID:
        raise MainnetShadowError(f"Lighter BTC market_id {LIGHTER_RH_TESTNET_BTC_MARKET_ID} is the RH TESTNET id")


def build_shadow_session(clock: Clock, registry: InstrumentRegistry, agg: MultiVenueAggregator, store: OmsStore, *,
                         guard: EnvironmentGuard, symbol: str = "BTC", limits: SessionLimits | None = None,
                         risk_limits: RiskLimits | None = None, loop_cfg: DecisionLoopConfig | None = None,
                         evaluator: EvaluatorConfig | None = None) -> TestnetLiveSession:
    """Shadow-only session: no adapters, no DMS, ShadowGateway. There is no parameter to pass an adapter."""
    require_mainnet_guard(guard)
    rl = risk_limits or RiskLimits()
    ev = evaluator or mainnet_evaluator(MODE_CHOICES[MODES_DEFAULT])
    s = TestnetLiveSession(clock, registry, agg, store, mode="shadow", symbol=symbol, limits=limits, adapters={},
                           fill_sources={}, dms=None, evaluator=ev, risk_limits=rl, loop_cfg=loop_cfg,
                           risk=RiskEngine(rl, registry))
    if not isinstance(s.gateway, ShadowGateway) or s.adapters or s.dms is not None:
        raise MainnetShadowError("mainnet shadow session must use ShadowGateway with no adapter / DMS")
    s.metrics.source = "mainnet public websockets (shadow)"
    return s


def mid_snapshot(agg: MultiVenueAggregator, symbol: str, limit_bps: Decimal) -> dict[str, Any]:
    mids: dict[str, str | None] = {}
    vals: list[Decimal] = []
    for v in (A, L):
        b = agg.state().book(v, symbol.upper())
        if b is None or b.best_bid is None or b.best_ask is None:
            mids[v.value] = None
            continue
        m = (b.best_bid + b.best_ask) / TWO
        vals.append(m)
        mids[v.value] = dstr(m)
    diff: Decimal | None = None
    if len(vals) == 2 and vals[0] + vals[1] > 0:
        diff = abs(vals[0] - vals[1]) / ((vals[0] + vals[1]) / TWO) * BPS
    return {"mids": mids, "diff_bps": None if diff is None else dstr(diff.quantize(Decimal("0.01"))),
            "limit_bps": dstr(limit_bps), "breaker_would_reject": None if diff is None else diff > limit_bps}


class RunStats:
    """Run-long statistics sampled on a cadence: max cross-venue mid diff, and per-mode theoretical round-trip wear of
    the ARCUS<->LIGHTER low-wear candidate (min / max / avg), plus samples where the breaker would reject."""

    def __init__(self, modes: Sequence[ExecutionMode], limit_bps: Decimal, *, sample_ms: int = 1_000,
                 q_usd: Decimal = Decimal(15)) -> None:
        self.modes, self.limit_bps, self.sample_ms, self.q_usd = tuple(modes), limit_bps, sample_ms, q_usd
        self.next_ms: int | None = None
        self.samples = 0
        self.mid_samples = 0
        self.max_mid_diff_bps: Decimal | None = None
        self.breaker_samples = 0
        self.wear: dict[ExecutionMode, list[Decimal]] = {m: [] for m in self.modes}

    def sample(self, session: TestnetLiveSession) -> None:
        now = session.clock.now_ms()
        if self.next_ms is not None and now < self.next_ms:
            return
        self.next_ms = now + self.sample_ms
        self.samples += 1
        snap = mid_snapshot(session.agg, session.symbol, self.limit_bps)
        if snap["diff_bps"] is not None:
            d = Decimal(snap["diff_bps"])
            self.mid_samples += 1
            self.max_mid_diff_bps = d if self.max_mid_diff_bps is None else max(self.max_mid_diff_bps, d)
            if d > self.limit_bps:
                self.breaker_samples += 1
        st = session.agg.state()
        basis = session.loop.basis.snapshot(now)
        base = session.loop.ev_cfg
        for m in self.modes:
            cfg = EvaluatorConfig(**{**base.__dict__, "execution_modes": (m,)})
            res = evaluate_all(st, session.registry, [self.q_usd], basis, cfg)
            ws = [o.round_trip_wear_bps for o in res.low_wear_hedge
                  if o.pair == PAIR_ARCUS_LIGHTER and o.canonical_symbol == session.symbol
                  and o.execution_mode is m and o.round_trip_wear_bps is not None]
            if ws:
                self.wear[m].append(min(ws))

    def to_dict(self) -> dict[str, Any]:
        q = Decimal("0.01")
        per: dict[str, Any] = {}
        for m, xs in self.wear.items():
            per[m.value] = {"samples": len(xs),
                            "min_wear_bps": dstr(min(xs).quantize(q)) if xs else None,
                            "max_wear_bps": dstr(max(xs).quantize(q)) if xs else None,
                            "avg_wear_bps": dstr((sum(xs) / len(xs)).quantize(q)) if xs else None}
        return {"samples": self.samples, "mid_samples": self.mid_samples,
                "max_mid_diff_bps": None if self.max_mid_diff_bps is None else dstr(self.max_mid_diff_bps),
                "breaker_would_reject_samples": self.breaker_samples, "limit_bps": dstr(self.limit_bps),
                "wear_by_mode": per}


def mainnet_report(session: TestnetLiveSession, guard: EnvironmentGuard, *, notes: Sequence[str] = (),
                   extra: Mapping[str, Any] | None = None, cross_mid: Mapping[str, Any] | None = None,
                   stats: RunStats | None = None, modes: Sequence[ExecutionMode] | None = None) -> dict[str, Any]:
    require_mainnet_guard(guard)
    rep = session.report(notes=notes, extra=extra)
    if rep["venue_orders_submitted"] != 0 or session.adapters or not isinstance(session.gateway, ShadowGateway):
        raise MainnetShadowError("mainnet shadow invariant broken: a venue order / adapter exists")
    rep.update({"disclaimer": MAINNET_SHADOW_DISCLAIMER, "environment": MAINNET_ENV, "guard_env": guard.env,
                "credentials_read": 0, "execution_adapters": 0,
                "reject_codes": dict(sorted(session.metrics.reject_codes.items())),
                "cross_venue_mid": dict(cross_mid) if cross_mid is not None else mid_snapshot(
                    session.agg, session.symbol, session.risk.limits.max_cross_venue_mid_diff_bps)})
    ms = tuple(modes) if modes is not None else tuple(session.loop.ev_cfg.execution_modes)
    rep["modes"] = [m.value for m in ms]
    rep["fee_source"] = MAINNET_FEE_SOURCE
    rep["cross_venue_mid_divergence_rejects"] = int(session.metrics.reject_codes.get("CROSS_VENUE_MID_DIVERGENCE", 0))
    if ExecutionMode.MAKER_A_TAKER_B in ms:
        rep["maker_shadow_assumption"] = MAKER_SHADOW_ASSUMPTION
    if stats is not None:
        rep["run_stats"] = stats.to_dict()
        rep["max_mid_diff_bps"] = rep["run_stats"]["max_mid_diff_bps"]
        rep["wear_by_mode"] = rep["run_stats"]["wear_by_mode"]
    return rep


def to_markdown(r: Mapping[str, Any]) -> str:
    cm = r.get("cross_venue_mid") or {}
    lines = [f"# Mainnet read-only shadow report ({r['symbol']})", "", f"> {r['disclaimer']}", "",
             f"- environment: **{r['environment']}**  guard: `{r['guard_env']}`  credentials read: "
             f"**{r['credentials_read']}**  execution adapters: **{r['execution_adapters']}**",
             f"- stop_reason: **{r['stop_reason']}**  exit_code: **{r['exit_code']}**  ticks: {r['ticks']}",
             f"- venue orders submitted: **{r['venue_orders_submitted']}**  intended (shadow) orders: "
             f"{len(r['intended_orders'])}",
             f"- cycles: `{r['cycles']}`  decision ticks: {r['decision_ticks']}",
             f"- risk reject codes: `{r['reject_codes']}`",
             f"- final mids: `{cm.get('mids')}`  diff: **{cm.get('diff_bps')} bps** (limit {cm.get('limit_bps')}, "
             f"breaker would reject: {cm.get('breaker_would_reject')})",
             f"- kill switch: {r['kill_switch']}",
             f"- modes: `{r.get('modes')}`  CROSS_VENUE_MID_DIVERGENCE rejects: "
             f"**{r.get('cross_venue_mid_divergence_rejects')}**",
             f"- max_mid_diff_bps (whole run): **{r.get('max_mid_diff_bps')}**",
             f"- fees: {r.get('fee_source')}", ""]
    rs = r.get("run_stats")
    if rs:
        lines += ["## Theoretical round-trip wear by mode (ARCUS<->LIGHTER, sampled)", "",
                  "| mode | samples | min_wear_bps | max_wear_bps | avg_wear_bps |", "|---|---|---|---|---|"]
        for m, w in rs["wear_by_mode"].items():
            lines.append(f"| {m} | {w['samples']} | {w['min_wear_bps']} | {w['max_wear_bps']} | {w['avg_wear_bps']} |")
        lines += ["", f"- breaker-would-reject samples: {rs['breaker_would_reject_samples']} / {rs['mid_samples']} "
                      f"(limit {rs['limit_bps']} bps)", ""]
    if r.get("maker_shadow_assumption"):
        lines += ["## Maker-leg assumption (shadow)", "", f"> {r['maker_shadow_assumption']}", ""]
    for k in ("ws_urls", "spec_urls", "market_ids", "feed_events"):
        if k in r:
            lines.append(f"- {k}: `{r[k]}`")
    lines += ["", "## Notes", ""] + [f"- {n}" for n in r["notes"]] + [""]
    return "\n".join(lines)


__all__ = ["MAKER_SHADOW_ASSUMPTION", "MODES_DEFAULT", "MODE_CHOICES", "RunStats", "parse_modes", "ARCUS_MARKETS_PATH", "ARCUS_NATIVE", "EnvironmentViolation", "LIGHTER_OBD_PATH", "MAINNET_SHADOW_DISCLAIMER",
           "MainnetShadowError", "build_shadow_session", "check_registry_mainnet", "live_market_ids",
           "mainnet_guard", "mainnet_report", "mid_snapshot", "overlay_specs", "require_mainnet_guard", "spec_urls",
           "to_markdown", "ws_urls"]
