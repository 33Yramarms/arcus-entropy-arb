"""Sprint 6C: Arcus + Lighter MAINNET controlled small-size live admission. Sans-I/O orchestration (no network
imports, no credential reads; adapters, the signer health call and the clock are injected).

``scripts/run_mainnet_live.py`` owns sockets, environment-only credentials, the SystemClock, the store and the files.

Admission (every step fail-closed; a refusal returns before any order call):

1. flags: ``--live`` AND ``--i-understand-mainnet-live`` (else exit 1, nothing built);
2. caps: ``q_usd`` default 15, hard max 30; ``max_cycles`` default 1, hard max 3; ``duration_s`` default 180, hard max
   600; ``--modes`` default ``maker_a_taker_b``;
3. ``EnvironmentGuard("mainnet")`` only; both adapters must report ``environment == "mainnet"``;
4. pre-flight gate (:func:`preflight`), in order:
   a. Go signer ``/health``: ``ok is True``, ``env == "mainnet"``, ``chainId == 304``, ``singleKeyMode is False``,
      ``tradeKeyIndex != dmsKeyIndex``;
   b. both venues: every position is exactly 0 (an external / manual position refuses the start; we never flatten
      what we did not open);
   c. both venues: available collateral >= 3 x q_usd;
   d. dead man's switch armed on BOTH venues (Arcus 60 s window, Lighter 360 s window); any first-arm failure
      disarms what was armed and refuses.
5. the run reuses the Sprint 6A engine (:class:`~trader_core.live_testnet.TestnetLiveSession` in ``live`` mode): DMS
   keep-alive, fill back-fill (Arcus ``/v1/fills``, Lighter ``/api/v1/trades``), and the shutdown sequence (stop opens ->
   cancel all -> reduce-only IOC flatten + verify zero -> ``disarm_all``). Exit codes 0 ok / 2 flatten failed /
   3 DMS breaker halt.

Modes: ``dual_taker`` = IOC on both legs. ``maker_a_taker_b`` = the coordinator's MAKER_TAKER flow: a POST_ONLY Arcus
primary at the Arcus touch; a Lighter IOC hedge is sent only for CONFIRMED Arcus fills; the unfilled maker remainder
is cancelled at ``maker_timeout_ms``. Closes are reduce-only dual IOC (``close_mode="dual_taker"``).
"""
from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Mapping, Sequence

from .aggregator import MultiVenueAggregator
from .clock import Clock
from .dead_man_switch import DeadManSwitchManager, DmsVenueConfig, lighter_dms_config
from .dec import ZERO, dstr
from .decision_loop import DecisionLoopConfig
from .evaluator import EvaluatorConfig
from .exec_base import EnvironmentGuard, EnvironmentViolation
from .live_testnet import LiveConfigError, LiveGateway, SessionLimits, TestnetLiveSession
from .live_testnet import to_markdown as _testnet_markdown
from .mainnet_shadow import MODE_CHOICES, MODES_DEFAULT, parse_modes
from .models import ExecutionMode, VenueId
from .oms import OmsStore
from .presets import MAINNET_FEE_SOURCE
from .registry import InstrumentRegistry
from .risk import RiskEngine

A, L = VenueId.ARCUS, VenueId.LIGHTER
MAINNET_ENV = "mainnet"
MAINNET_CHAIN_ID = 304
Q_USD_DEFAULT = Decimal(15)
Q_USD_MAX = Decimal(30)
MAX_CYCLES_DEFAULT = 1
MAX_CYCLES_MAX = 3
DURATION_S_DEFAULT = 180
DURATION_S_MAX = 600
MARGIN_MULTIPLE = Decimal(3)
ARCUS_DMS_WINDOW_MS = 60_000
LIGHTER_DMS_WINDOW_MS = 360_000
EXIT_REFUSED = 1
MAINNET_LIVE_DISCLAIMER = ("MAINNET LIVE (controlled admission). Real orders with real funds, capped by q_usd <= 30, "
                           "max_cycles <= 3, duration <= 600 s; pre-flight gate + dead man's switch on both venues.")

__all__ = ["ARCUS_DMS_WINDOW_MS", "DURATION_S_DEFAULT", "DURATION_S_MAX", "EXIT_REFUSED", "LIGHTER_DMS_WINDOW_MS",
           "MAINNET_LIVE_DISCLAIMER", "MARGIN_MULTIPLE", "MAX_CYCLES_DEFAULT", "MAX_CYCLES_MAX", "MODES_DEFAULT",
           "MODE_CHOICES", "MainnetLiveLimits", "PreflightCheck", "PreflightResult", "Q_USD_DEFAULT", "Q_USD_MAX",
           "build_live_session", "check_live_flags", "check_signer_health", "mainnet_dms_configs",
           "mainnet_live_report", "parse_modes", "preflight", "to_markdown"]


# ------------------------------------------------------------------ flags / caps
def check_live_flags(*, live: bool, i_understand: bool) -> None:
    if not (live is True and i_understand is True):
        raise LiveConfigError("mainnet live needs BOTH --live and --i-understand-mainnet-live (no silent default)")


def _dec(name: str, value: Any) -> Decimal:
    if isinstance(value, bool):
        raise LiveConfigError(f"{name} must be a decimal string / int")
    try:
        d = Decimal(str(value))
    except Exception as exc:  # noqa: BLE001
        raise LiveConfigError(f"{name} must be a decimal number") from exc
    if not d.is_finite():
        raise LiveConfigError(f"{name} must be finite")
    return d


def _int(name: str, value: Any, hi: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0 or value > hi:
        raise LiveConfigError(f"{name} must be an int in 1..{hi}, got {value!r}")
    return value


@dataclass(frozen=True)
class MainnetLiveLimits:
    q_usd: Decimal = Q_USD_DEFAULT
    max_cycles: int = MAX_CYCLES_DEFAULT
    duration_s: int = DURATION_S_DEFAULT
    slippage_bps: Decimal = Decimal(50)
    reconcile_ms: int = 3_000
    step_ms: int = 250
    maker_timeout_ms: int = 10_000
    close_mode: str = "dual_taker"
    hedge_slippage_bps: Decimal | None = None
    maker_cancel_drift_bps: Decimal | None = None
    maker_min_keep_net_bps: Decimal | None = None
    max_attempts: int | None = None

    def __post_init__(self) -> None:
        q = _dec("q_usd", self.q_usd)
        if q <= ZERO or q > Q_USD_MAX:
            raise LiveConfigError(f"q_usd must be in (0, {Q_USD_MAX}], got {q}")
        object.__setattr__(self, "q_usd", q)
        if self.maker_min_keep_net_bps is not None:
            k = _dec("maker_min_keep_net_bps", self.maker_min_keep_net_bps)
            if k < Decimal(-50) or k > Decimal(100):
                raise LiveConfigError(f"maker_min_keep_net_bps must be in [-50, 100], got {k}")
            object.__setattr__(self, "maker_min_keep_net_bps", k)
        _int("max_cycles", self.max_cycles, MAX_CYCLES_MAX)
        _int("duration_s", self.duration_s, DURATION_S_MAX)
        _int("maker_timeout_ms", self.maker_timeout_ms, 120_000)
        if self.close_mode not in ("dual_taker", "maker_first"):
            raise LiveConfigError("close_mode must be 'dual_taker' or 'maker_first'")
        s = _dec("slippage_bps", self.slippage_bps)
        if s < ZERO or s > Decimal(500):
            raise LiveConfigError("slippage_bps must be in [0, 500]")
        object.__setattr__(self, "slippage_bps", s)
        if self.hedge_slippage_bps is not None:
            hs = _dec("hedge_slippage_bps", self.hedge_slippage_bps)
            if hs < ZERO or hs > Decimal(500):
                raise LiveConfigError("hedge_slippage_bps must be in [0, 500]")
            object.__setattr__(self, "hedge_slippage_bps", hs)
        if self.maker_cancel_drift_bps is not None:
            md = _dec("maker_cancel_drift_bps", self.maker_cancel_drift_bps)
            if md < ZERO or md > Decimal(500):
                raise LiveConfigError("maker_cancel_drift_bps must be in [0, 500]")
            object.__setattr__(self, "maker_cancel_drift_bps", md)
        if self.max_attempts is not None:
            _int("max_attempts", self.max_attempts, 30)

    def session_limits(self) -> SessionLimits:
        return SessionLimits(q_usd=self.q_usd, max_cycles=self.max_cycles, duration_ms=self.duration_s * 1000,
                             slippage_bps=self.slippage_bps, reconcile_ms=self.reconcile_ms, step_ms=self.step_ms)


# ------------------------------------------------------------------ pre-flight
def check_signer_health(health: Any) -> None:
    """Go signer ``/health`` gate for mainnet (Sprint 6B fields; see tools/lighter_signer_go/README.md)."""
    if not isinstance(health, Mapping):
        raise EnvironmentViolation("signer /health is not a JSON object")
    problems = []
    if health.get("ok") is not True:
        problems.append(f"ok={health.get('ok')!r} (need true)")
    if health.get("env") != MAINNET_ENV:
        problems.append(f"env={health.get('env')!r} (need 'mainnet')")
    cid = health.get("chainId")
    if isinstance(cid, bool) or not isinstance(cid, int) or cid != MAINNET_CHAIN_ID:
        problems.append(f"chainId={cid!r} (need {MAINNET_CHAIN_ID})")
    if health.get("singleKeyMode") is not False:
        problems.append(f"singleKeyMode={health.get('singleKeyMode')!r} (need false)")
    t, d = health.get("tradeKeyIndex"), health.get("dmsKeyIndex")
    if not isinstance(t, int) or not isinstance(d, int) or isinstance(t, bool) or isinstance(d, bool) or t == d:
        problems.append(f"tradeKeyIndex={t!r} dmsKeyIndex={d!r} (need two distinct ints)")
    if problems:
        raise EnvironmentViolation("signer /health refused for mainnet: " + "; ".join(problems))


@dataclass(frozen=True)
class PreflightCheck:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class PreflightResult:
    checks: list[PreflightCheck] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(c.ok for c in self.checks) and {c.name for c in self.checks} >= {
            "environment", "signer_health", "positions_zero", "margin", "dms_armed"}

    def add(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append(PreflightCheck(name, ok, detail))
        return ok

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "checks": [c.__dict__ for c in self.checks]}


HealthFn = Callable[[], Any]


async def _call(fn: HealthFn) -> Any:
    r = fn()
    return await r if inspect.isawaitable(r) else r


def mainnet_dms_configs(*, trade_key_index: int, dms_key_index: int) -> dict[VenueId, DmsVenueConfig]:
    if trade_key_index == dms_key_index:
        raise LiveConfigError("mainnet refuses single-key mode (trade and DMS key indexes must differ)")
    return {A: DmsVenueConfig(A, window_ms=ARCUS_DMS_WINDOW_MS),
            L: lighter_dms_config(dms_key_slot=dms_key_index, order_key_slot=trade_key_index,
                                  window_ms=LIGHTER_DMS_WINDOW_MS)}


async def preflight(*, guard: EnvironmentGuard, adapters: Mapping[VenueId, Any], health: HealthFn,
                    dms: DeadManSwitchManager, q_usd: Decimal) -> PreflightResult:
    """Run the gate in order and stop at the first failure (no order verb is ever called here)."""
    res = PreflightResult()
    env_ok = getattr(guard, "env", None) == MAINNET_ENV and set(adapters) == {A, L} and all(
        getattr(a, "environment", None) == MAINNET_ENV for a in adapters.values()) and set(dms.adapters) == {A, L}
    if not res.add("environment", env_ok, f"guard={getattr(guard, 'env', None)} adapters="
                   f"{ {v.value: getattr(a, 'environment', None) for v, a in adapters.items()} }"):
        return res
    try:
        h = await _call(health)
        check_signer_health(h)
        res.add("signer_health", True, f"env={h.get('env')} chainId={h.get('chainId')} singleKeyMode="
                f"{h.get('singleKeyMode')} tradeKeyIndex={h.get('tradeKeyIndex')} dmsKeyIndex={h.get('dmsKeyIndex')}")
    except Exception as exc:  # noqa: BLE001
        res.add("signer_health", False, f"{type(exc).__name__}: {str(exc)[:200]}")
        return res
    nonzero: list[str] = []
    for v in (A, L):
        try:
            rows = await adapters[v].query_positions()
        except Exception as exc:  # noqa: BLE001
            res.add("positions_zero", False, f"{v.value} query_positions failed: {type(exc).__name__}")
            return res
        nonzero += [f"{v.value}:{p.native_symbol}={dstr(p.qty)}" for p in rows if p.qty != ZERO]
    if not res.add("positions_zero", not nonzero,
                   "all venue positions are 0" if not nonzero else f"external / existing positions: {nonzero}"):
        return res
    need = MARGIN_MULTIPLE * q_usd
    short: list[str] = []
    seen: dict[str, str] = {}
    for v in (A, L):
        try:
            rows = await adapters[v].query_balances()
        except Exception as exc:  # noqa: BLE001
            res.add("margin", False, f"{v.value} query_balances failed: {type(exc).__name__}")
            return res
        avail = sum((b.available for b in rows), ZERO)          # each adapter returns only its collateral rows
        seen[v.value] = dstr(avail) or "0"
        if avail < need:
            short.append(f"{v.value} available {avail} < {need}")
    if not res.add("margin", not short, f"need >= {need} on both; available {seen}" + (f"; {short}" if short else "")):
        return res
    await dms.tick()
    unarmed = [v.value for v in (A, L) if dms.deadline(v) is None]
    if unarmed:
        await dms.disarm_all()
        res.add("dms_armed", False, f"dead man's switch first arm failed on {unarmed} (disarmed the rest)")
        return res
    res.add("dms_armed", True, f"deadlines { {v.value: dms.deadline(v) for v in (A, L)} }")
    return res


# ------------------------------------------------------------------ session / report
def build_live_session(clock: Clock, registry: InstrumentRegistry, agg: MultiVenueAggregator, store: OmsStore, *,
                       guard: EnvironmentGuard, adapters: Mapping[VenueId, Any], dms: DeadManSwitchManager,
                       fill_sources: Mapping[VenueId, Any], limits: MainnetLiveLimits, risk: RiskEngine,
                       evaluator: EvaluatorConfig, loop_cfg: DecisionLoopConfig, preflight_result: PreflightResult,
                       symbol: str = "BTC") -> TestnetLiveSession:
    if getattr(guard, "env", None) != MAINNET_ENV:
        raise EnvironmentViolation("mainnet live needs EnvironmentGuard('mainnet')")
    if not preflight_result.ok:
        raise EnvironmentViolation("pre-flight gate did not pass; refusing to build a live session")
    if dms.risk is not risk:
        dms.risk = risk
    s = TestnetLiveSession(clock, registry, agg, store, mode="live", symbol=symbol, limits=limits.session_limits(),
                           adapters=adapters, fill_sources=fill_sources, dms=dms, evaluator=evaluator,
                           loop_cfg=loop_cfg, risk=risk, maker_timeout_ms=limits.maker_timeout_ms, close_mode=limits.close_mode,
                           hedge_max_slippage_bps=limits.hedge_slippage_bps,
                           maker_cancel_drift_bps=limits.maker_cancel_drift_bps, maker_min_keep_net_bps=limits.maker_min_keep_net_bps,
                           max_attempts=limits.max_attempts)
    if not isinstance(s.gateway, LiveGateway):
        raise EnvironmentViolation("mainnet live session must use the LiveGateway")
    s.metrics.source = "mainnet websockets (live)"
    return s


def mainnet_live_report(session: TestnetLiveSession | None, guard: EnvironmentGuard, *, preflight_result: PreflightResult,
                        modes: Sequence[ExecutionMode], limits: MainnetLiveLimits, notes: Sequence[str] = (),
                        extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    base: dict[str, Any]
    if session is None:                      # refused before a session existed (pre-flight)
        base = {"mode": "live", "stop_reason": "preflight_refused", "exit_code": EXIT_REFUSED, "halted": None,
                "venue_orders_submitted": 0, "intended_orders": [], "groups": [], "dms_events": [], "flatten": None,
                "synthesized_fills": [], "oms_anomalies": [], "kill_switch": None, "cycles": {}, "notes": list(notes),
                "symbol": "BTC", "limits": {}}
        if extra:
            base.update(extra)
    else:
        base = session.report(notes=notes, extra=extra)
    base.update({"disclaimer": MAINNET_LIVE_DISCLAIMER, "environment": MAINNET_ENV,
                 "guard_env": getattr(guard, "env", None), "modes": [m.value for m in modes],
                 "fee_source": MAINNET_FEE_SOURCE, "preflight": preflight_result.to_dict(),
                 "mainnet_limits": {"q_usd": dstr(limits.q_usd), "max_cycles": limits.max_cycles,
                                    "duration_s": limits.duration_s, "maker_timeout_ms": limits.maker_timeout_ms,
                                    "slippage_bps": dstr(limits.slippage_bps)}})
    return base


def to_markdown(r: Mapping[str, Any]) -> str:
    pf = r.get("preflight") or {}
    head = [f"# Mainnet live report ({r.get('symbol')})", "", f"> {r['disclaimer']}", "",
            f"- modes: `{r.get('modes')}`  limits: `{r.get('mainnet_limits')}`",
            f"- pre-flight ok: **{pf.get('ok')}**"] + [
        f"  - {'PASS' if c['ok'] else 'FAIL'} {c['name']}: {c['detail']}" for c in pf.get("checks", [])] + [""]
    if r.get("stop_reason") == "preflight_refused":
        return "\n".join(head + ["Refused before any order call (exit 1). Venue orders submitted: **0**.", ""])
    body = _testnet_markdown(r).replace("# Testnet live runner report", "## Engine report").replace(
        "residual testnet position", "residual MAINNET position")
    return "\n".join(head) + "\n" + body
