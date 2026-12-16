"""Offline global risk posture and per-venue circuit breakers.

This module does not place or cancel live orders and does not read credentials.
``ENABLE_LIVE_TRADING`` is hard-false: config updates, recovery, and manual
acknowledgement cannot turn it on. Graded postures:

  NORMAL               opens and closes are allowed
  HALT_NEW_OPENS       refuse new opens and keep existing hedges unchanged
  CANCEL_OPEN_ORDERS   drop resting orders, refuse new opens, keep positions
  HEDGE_UNHEDGED       reduce only the unhedged quantity
  MANUAL_INTERVENTION  a venue is down while it still has inventory; automatic
                       flatten is frozen so the healthy leg is not closed

Auto-recovery of a mild posture requires consecutive health probes and a
cooldown. ``MANUAL_INTERVENTION`` stays latched until
``acknowledge_manual_reset``. Callers pass timestamps in; this module does not
read a clock.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from trader_core.dec import ZERO, dstr

ENABLE_LIVE_TRADING = False
RISK_SIM = "RISK_SIM"
VENUES = ("arcus", "entropy", "lighter")

NORMAL = "NORMAL"
HALT_NEW_OPENS = "HALT_NEW_OPENS"
CANCEL_OPEN_ORDERS = "CANCEL_OPEN_ORDERS"
HEDGE_UNHEDGED = "HEDGE_UNHEDGED"
MANUAL_INTERVENTION = "MANUAL_INTERVENTION"

_SEVERITY = {
    NORMAL: 0,
    HALT_NEW_OPENS: 1,
    CANCEL_OPEN_ORDERS: 2,
    HEDGE_UNHEDGED: 3,
    MANUAL_INTERVENTION: 4,
}
_FLATTEN_KINDS = frozenset({"HEDGE_EXCESS", "CLOSE_LEG", "FLATTEN_LEG"})


def _dec(name: str, value: object) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise TypeError(f"{name} must be a finite Decimal")
    return value


def _money(name: str, value: object) -> Decimal:
    number = _dec(name, value)
    if number < ZERO:
        raise ValueError(f"{name} must be >= 0")
    return number


def _count(name: str, value: object, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _ms(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int millisecond timestamp")
    if value < 0:
        raise ValueError(f"{name} must be >= 0")
    return value


def _venue(name: str) -> str:
    if name not in VENUES:
        raise KeyError(name)
    return name


@dataclass(frozen=True)
class RiskLimits:
    max_daily_loss_usd: Decimal
    max_drawdown_usd: Decimal
    max_total_unhedged_usd: Decimal
    max_concurrent_positions: int
    max_consecutive_api_errors: int
    max_ws_disconnect_ms: int
    max_order_failure_rate: Decimal
    min_order_samples: int
    healthy_probes_required: int
    cooldown_ms: int

    def __post_init__(self) -> None:
        _money("max_daily_loss_usd", self.max_daily_loss_usd)
        _money("max_drawdown_usd", self.max_drawdown_usd)
        _money("max_total_unhedged_usd", self.max_total_unhedged_usd)
        rate = _money("max_order_failure_rate", self.max_order_failure_rate)
        if rate > Decimal(1):
            raise ValueError("max_order_failure_rate must be <= 1")
        _count("max_concurrent_positions", self.max_concurrent_positions, minimum=0)
        _count("max_consecutive_api_errors", self.max_consecutive_api_errors, minimum=1)
        _count("max_ws_disconnect_ms", self.max_ws_disconnect_ms, minimum=0)
        _count("min_order_samples", self.min_order_samples, minimum=1)
        _count("healthy_probes_required", self.healthy_probes_required, minimum=1)
        _count("cooldown_ms", self.cooldown_ms, minimum=0)


def simulation_limits() -> RiskLimits:
    """Fixed limits used by the Phase 18 fault-injection suite."""
    return RiskLimits(
        Decimal(100), Decimal(150), Decimal(50), 4, 3, 5000, Decimal("0.5"), 4, 3, 10000,
    )


@dataclass(frozen=True)
class SimPosition:
    position_id: str
    underlying: str
    venue_long: str
    venue_short: str
    qty_long: Decimal
    qty_short: Decimal
    price_long: Decimal
    price_short: Decimal


@dataclass(frozen=True)
class SimCommand:
    kind: str
    venue: str
    position_id: str
    qty: Decimal
    notional: Decimal
    reason: str
    is_simulated: bool = True


@dataclass(frozen=True)
class AuditEvent:
    seq: int
    now_ms: int
    kind: str
    scope: str
    before: str
    after: str
    reason: str


@dataclass(frozen=True)
class ActionResult:
    allowed: bool
    state: str
    reasons: tuple[str, ...]
    is_simulated: bool = True


def _validate_position(position: SimPosition) -> SimPosition:
    if not isinstance(position, SimPosition):
        raise TypeError("position must be SimPosition")
    if not position.position_id or not position.underlying:
        raise ValueError("position_id and underlying are required")
    _venue(position.venue_long)
    _venue(position.venue_short)
    if position.venue_long == position.venue_short:
        raise ValueError("hedge venues must differ")
    qty_long = _money("qty_long", position.qty_long)
    qty_short = _money("qty_short", position.qty_short)
    if qty_long == ZERO and qty_short == ZERO:
        raise ValueError("position quantity must be positive")
    _money("price_long", position.price_long)
    _money("price_short", position.price_short)
    if position.price_long == ZERO or position.price_short == ZERO:
        raise ValueError("prices must be positive")
    return position


def unhedged_leg(position: SimPosition) -> tuple[Decimal, Decimal, str]:
    """Return ``(excess_qty, excess_notional, excess_venue)``. Zero when matched."""
    delta = position.qty_long - position.qty_short
    if delta > ZERO:
        return delta, delta * position.price_long, position.venue_long
    if delta < ZERO:
        excess = -delta
        return excess, excess * position.price_short, position.venue_short
    return ZERO, ZERO, ""


class RiskStateMachine:
    """Simulated three-venue risk posture. Inventory changes here are paper-only."""

    def __init__(self, limits: RiskLimits) -> None:
        if not isinstance(limits, RiskLimits):
            raise TypeError("limits must be RiskLimits")
        self._limits = limits
        self._seq = 0
        self._log: list[AuditEvent] = []
        self._global = NORMAL
        self._global_entered = 0
        self._global_path = [NORMAL]
        self._global_probes = 0
        self._venue = {venue: NORMAL for venue in VENUES}
        self._venue_entered = {venue: 0 for venue in VENUES}
        self._venue_path = {venue: [NORMAL] for venue in VENUES}
        self._probes = {venue: 0 for venue in VENUES}
        self._manual_latch = {venue: False for venue in VENUES}
        self._api_errors = {venue: 0 for venue in VENUES}
        self._ws_since: dict[str, int | None] = {venue: None for venue in VENUES}
        self._orders: dict[str, list[bool]] = {venue: [] for venue in VENUES}
        self._book = {venue: "OK" for venue in VENUES}
        self._mismatch = {venue: False for venue in VENUES}
        self._positions: dict[str, SimPosition] = {}
        self._daily_pnl = ZERO
        self._equity: Decimal | None = None
        self._peak: Decimal | None = None
        self._commands: tuple[SimCommand, ...] = ()
        self._audit(0, "TRANSITION", "global", "", NORMAL, "INIT")
        for venue in VENUES:
            self._audit(0, "TRANSITION", venue, "", NORMAL, "INIT")

    def __setattr__(self, name: str, value: object) -> None:
        if name == "enable_live_trading":
            raise AttributeError("ENABLE_LIVE_TRADING cannot be enabled")
        object.__setattr__(self, name, value)

    @property
    def enable_live_trading(self) -> bool:
        return False

    @property
    def is_simulated(self) -> bool:
        return True

    @property
    def mode(self) -> str:
        return RISK_SIM

    @property
    def limits(self) -> RiskLimits:
        return self._limits

    @property
    def global_state(self) -> str:
        return self._global

    @property
    def global_path(self) -> tuple[str, ...]:
        return tuple(self._global_path)

    def venue_state(self, venue: str) -> str:
        return self._venue[_venue(venue)]

    def venue_path(self, venue: str) -> tuple[str, ...]:
        return tuple(self._venue_path[_venue(venue)])

    def commands(self) -> tuple[SimCommand, ...]:
        return self._commands

    def audit(self) -> tuple[AuditEvent, ...]:
        return tuple(self._log)

    def position(self, position_id: str) -> SimPosition:
        try:
            return self._positions[position_id]
        except KeyError:
            raise KeyError(position_id) from None

    def positions(self) -> tuple[SimPosition, ...]:
        return tuple(self._positions.values())

    def unhedged_notional(self) -> Decimal:
        total = ZERO
        for position in self._positions.values():
            _qty, notional, _venue_name = unhedged_leg(position)
            total += notional
        return total

    def request_live_trading(self, enabled: bool, now_ms: int, *, source: str) -> bool:
        _ms("now_ms", now_ms)
        if enabled is True:
            self._audit(now_ms, "LIVE_SWITCH_REFUSED", "global", "false", "false", source)
        elif enabled is not False:
            raise TypeError("enabled must be a bool")
        return False

    def update_limits(self, limits: RiskLimits, now_ms: int, **extra: object) -> None:
        if not isinstance(limits, RiskLimits):
            raise TypeError("limits must be RiskLimits")
        now_ms = _ms("now_ms", now_ms)
        if extra.get("enable_live_trading") is True:
            self.request_live_trading(True, now_ms, source="update_limits")
        self._limits = limits
        self._recompute(now_ms, attempt_recover=False)

    def observe_position(self, position: SimPosition, now_ms: int) -> None:
        """Record inventory the simulator already holds, then recompute posture."""
        position = _validate_position(position)
        now_ms = _ms("now_ms", now_ms)
        if position.position_id in self._positions:
            raise ValueError(f"duplicate position {position.position_id}")
        self._positions[position.position_id] = position
        self._recompute(now_ms, attempt_recover=False)

    def request_open(self, position: SimPosition, now_ms: int) -> ActionResult:
        position = _validate_position(position)
        now_ms = _ms("now_ms", now_ms)
        reasons: list[str] = []
        if self._global != NORMAL:
            reasons.append(self._global)
        for venue in (position.venue_long, position.venue_short):
            if self._venue[venue] != NORMAL:
                reasons.append(f"{venue}:{self._venue[venue]}")
        if len(self._positions) >= self._limits.max_concurrent_positions:
            reasons.append("MAX_CONCURRENT_POSITIONS")
        if position.position_id in self._positions:
            reasons.append("DUPLICATE_POSITION")
        projected = self.unhedged_notional() + unhedged_leg(position)[1]
        if projected > self._limits.max_total_unhedged_usd:
            reasons.append("UNHEDGED_LIMIT")
        if reasons:
            self._audit(now_ms, "OPEN_REJECTED", "global", self._global, self._global, ",".join(reasons))
            return ActionResult(False, self._global, tuple(reasons))
        self._positions[position.position_id] = position
        self._recompute(now_ms, attempt_recover=False)
        return ActionResult(True, self._global, ())

    def request_flatten(self, position_id: str, now_ms: int) -> ActionResult:
        now_ms = _ms("now_ms", now_ms)
        try:
            position = self._positions[position_id]
        except KeyError:
            raise KeyError(position_id) from None
        blocked = self._global != NORMAL or any(
            self._venue[venue] != NORMAL for venue in (position.venue_long, position.venue_short))
        if blocked:
            self._audit(now_ms, "FLATTEN_REJECTED", "global", self._global, self._global, "PRESERVE_HEDGED")
            return ActionResult(False, self._global, ("PRESERVE_HEDGED", self._global))
        del self._positions[position_id]
        self._recompute(now_ms, attempt_recover=False)
        return ActionResult(True, self._global, ())

    def apply_simulated_hedge(self, now_ms: int) -> tuple[SimCommand, ...]:
        """Paper-only: shrink each position to its matched quantity."""
        now_ms = _ms("now_ms", now_ms)
        if self._global != HEDGE_UNHEDGED or any(self._manual_latch.values()):
            raise RuntimeError("simulated hedge is allowed only in HEDGE_UNHEDGED")
        applied: list[SimCommand] = []
        for position_id, position in list(self._positions.items()):
            excess_qty, excess_notional, excess_venue = unhedged_leg(position)
            if excess_qty == ZERO:
                continue
            matched = min(position.qty_long, position.qty_short)
            applied.append(SimCommand(
                "HEDGE_EXCESS", excess_venue, position_id, excess_qty, excess_notional, "UNHEDGED_LIMIT"))
            if matched == ZERO:
                del self._positions[position_id]
            else:
                self._positions[position_id] = SimPosition(
                    position.position_id, position.underlying, position.venue_long, position.venue_short,
                    matched, matched, position.price_long, position.price_short)
        self._recompute(now_ms, attempt_recover=False)
        return tuple(applied)

    def record_api_result(self, venue: str, ok: bool, now_ms: int) -> None:
        venue = _venue(venue)
        now_ms = _ms("now_ms", now_ms)
        if not isinstance(ok, bool):
            raise TypeError("ok must be a bool")
        self._api_errors[venue] = 0 if ok else self._api_errors[venue] + 1
        self._recompute(now_ms, attempt_recover=False)

    def record_ws_disconnect(self, venue: str, now_ms: int) -> None:
        venue = _venue(venue)
        now_ms = _ms("now_ms", now_ms)
        if self._ws_since[venue] is None:
            self._ws_since[venue] = now_ms
        self._recompute(now_ms, attempt_recover=False)

    def record_ws_reconnect(self, venue: str, now_ms: int) -> None:
        venue = _venue(venue)
        now_ms = _ms("now_ms", now_ms)
        self._ws_since[venue] = None
        self._recompute(now_ms, attempt_recover=False)

    def record_order_result(self, venue: str, ok: bool, now_ms: int) -> None:
        venue = _venue(venue)
        now_ms = _ms("now_ms", now_ms)
        if not isinstance(ok, bool):
            raise TypeError("ok must be a bool")
        self._orders[venue].append(ok)
        keep = self._limits.min_order_samples
        if len(self._orders[venue]) > keep:
            self._orders[venue] = self._orders[venue][-keep:]
        self._recompute(now_ms, attempt_recover=False)

    def record_book(self, venue: str, quality: str, now_ms: int) -> None:
        venue = _venue(venue)
        now_ms = _ms("now_ms", now_ms)
        if quality not in ("OK", "STALE"):
            raise ValueError("book quality must be OK or STALE")
        self._book[venue] = quality
        self._recompute(now_ms, attempt_recover=False)

    def record_reconciliation(self, venue: str, matched: bool, now_ms: int) -> None:
        venue = _venue(venue)
        now_ms = _ms("now_ms", now_ms)
        if not isinstance(matched, bool):
            raise TypeError("matched must be a bool")
        self._mismatch[venue] = not matched
        self._recompute(now_ms, attempt_recover=False)

    def note_daily_pnl(self, pnl: Decimal, now_ms: int) -> None:
        self._daily_pnl = _dec("pnl", pnl)
        self._recompute(_ms("now_ms", now_ms), attempt_recover=False)

    def note_equity(self, equity: Decimal, now_ms: int) -> None:
        equity = _dec("equity", equity)
        if self._peak is None or equity > self._peak:
            self._peak = equity
        self._equity = equity
        self._recompute(_ms("now_ms", now_ms), attempt_recover=False)

    def note_health_probe(self, venue: str, ok: bool, now_ms: int) -> None:
        venue = _venue(venue)
        now_ms = _ms("now_ms", now_ms)
        if not isinstance(ok, bool):
            raise TypeError("ok must be a bool")
        if ok and self._signals_clear(venue, now_ms):
            self._probes[venue] += 1
        else:
            self._probes[venue] = 0
        if ok and all(self._signals_clear(name, now_ms) for name in VENUES):
            self._global_probes += 1
        elif not ok:
            self._global_probes = 0
        self._audit(now_ms, "PROBE", venue, self._venue[venue], self._venue[venue], "pass" if ok else "fail")

    def tick(self, now_ms: int) -> None:
        self._recompute(_ms("now_ms", now_ms), attempt_recover=False)

    def try_auto_recover(self, now_ms: int) -> bool:
        now_ms = _ms("now_ms", now_ms)
        if any(self._manual_latch.values()):
            self._audit(now_ms, "AUTO_RECOVERY_REJECTED", "global", self._global, self._global, "MANUAL_LATCH")
            return False
        before = self._global
        self._recompute(now_ms, attempt_recover=True)
        return before != NORMAL and self._global == NORMAL

    def acknowledge_manual_reset(
            self, venue: str, operator: str, now_ms: int, *, enable_live_trading: bool = False) -> bool:
        venue = _venue(venue)
        now_ms = _ms("now_ms", now_ms)
        if enable_live_trading is True:
            self.request_live_trading(True, now_ms, source="acknowledge_manual_reset")
        elif enable_live_trading is not False:
            raise TypeError("enable_live_trading must be a bool")
        if not isinstance(operator, str) or not operator.strip():
            raise ValueError("operator is required")
        if not self._manual_latch[venue]:
            self._audit(now_ms, "MANUAL_ACK_IGNORED", venue, self._venue[venue], self._venue[venue], "NOT_LATCHED")
            return False
        self._manual_latch[venue] = False
        self._audit(now_ms, "MANUAL_ACK", venue, MANUAL_INTERVENTION, self._venue[venue], operator.strip())
        self._recompute(now_ms, attempt_recover=True)
        return self._venue[venue] != MANUAL_INTERVENTION and self.enable_live_trading is False

    def _audit(self, now_ms: int, kind: str, scope: str, before: str, after: str, reason: str) -> None:
        self._seq += 1
        self._log.append(AuditEvent(self._seq, now_ms, kind, scope, before, after, reason))

    def _touches(self, venue: str) -> bool:
        return any(position.venue_long == venue or position.venue_short == venue
                   for position in self._positions.values())

    def _failure_breached(self, venue: str) -> bool:
        need = self._limits.min_order_samples
        window = self._orders[venue][-need:]
        if len(window) < need:
            return False
        fails = sum(1 for ok in window if not ok)
        return Decimal(fails) >= self._limits.max_order_failure_rate * Decimal(need)

    def _ws_down(self, venue: str, now_ms: int) -> bool:
        since = self._ws_since[venue]
        if since is None:
            return False
        return now_ms - since >= self._limits.max_ws_disconnect_ms

    def _signals_clear(self, venue: str, now_ms: int) -> bool:
        if self._book[venue] != "OK":
            return False
        if self._api_errors[venue] >= self._limits.max_consecutive_api_errors:
            return False
        if self._ws_down(venue, now_ms):
            return False
        if self._mismatch[venue]:
            return False
        if self._failure_breached(venue):
            return False
        return True

    def _daily_loss_hit(self) -> bool:
        return self._daily_pnl < ZERO and -self._daily_pnl >= self._limits.max_daily_loss_usd

    def _drawdown_hit(self) -> bool:
        if self._peak is None or self._equity is None:
            return False
        return self._peak - self._equity >= self._limits.max_drawdown_usd

    def _desired_venue(self, venue: str, now_ms: int) -> tuple[str, str]:
        if self._manual_latch[venue]:
            return MANUAL_INTERVENTION, "MANUAL_LATCH"
        down_api = self._api_errors[venue] >= self._limits.max_consecutive_api_errors
        down_ws = self._ws_down(venue, now_ms)
        mismatch = self._mismatch[venue]
        if self._touches(venue) and (down_api or down_ws or mismatch):
            if down_api:
                return MANUAL_INTERVENTION, "API_ERROR_STREAK"
            if down_ws:
                return MANUAL_INTERVENTION, "WS_DISCONNECT"
            return MANUAL_INTERVENTION, "BALANCE_MISMATCH"
        if self._failure_breached(venue):
            return CANCEL_OPEN_ORDERS, "ORDER_FAILURE_RATE"
        if down_ws:
            return CANCEL_OPEN_ORDERS, "WS_DISCONNECT"
        if down_api:
            return HALT_NEW_OPENS, "API_ERROR_STREAK"
        if mismatch:
            return HALT_NEW_OPENS, "BALANCE_MISMATCH"
        if self._book[venue] == "STALE":
            return HALT_NEW_OPENS, "STALE_BOOK"
        return NORMAL, ""

    def _desired_global(self) -> tuple[str, str]:
        if any(self._venue[venue] == MANUAL_INTERVENTION for venue in VENUES):
            return MANUAL_INTERVENTION, "VENUE_MANUAL"
        if self.unhedged_notional() > self._limits.max_total_unhedged_usd and all(
                self._venue[venue] == NORMAL for venue in VENUES):
            return HEDGE_UNHEDGED, "UNHEDGED_LIMIT"
        if any(self._venue[venue] == CANCEL_OPEN_ORDERS for venue in VENUES):
            return CANCEL_OPEN_ORDERS, "VENUE_CANCEL"
        if self._daily_loss_hit():
            return HALT_NEW_OPENS, "DAILY_LOSS"
        if self._drawdown_hit():
            return HALT_NEW_OPENS, "DRAWDOWN"
        if any(self._venue[venue] == HALT_NEW_OPENS for venue in VENUES):
            return HALT_NEW_OPENS, "VENUE_HALT"
        return NORMAL, ""

    def _can_auto_recover(self, venue: str, now_ms: int) -> bool:
        if self._manual_latch[venue] or not self._signals_clear(venue, now_ms):
            return False
        if self._probes[venue] < self._limits.healthy_probes_required:
            return False
        return now_ms - self._venue_entered[venue] >= self._limits.cooldown_ms

    def _can_recover_global(self, now_ms: int) -> bool:
        if any(self._manual_latch.values()):
            return False
        if any(self._venue[venue] != NORMAL for venue in VENUES):
            return False
        if self._daily_loss_hit() or self._drawdown_hit():
            return False
        if self.unhedged_notional() > self._limits.max_total_unhedged_usd:
            return False
        if self._global_probes < self._limits.healthy_probes_required:
            return False
        return now_ms - self._global_entered >= self._limits.cooldown_ms

    def _transition_venue(self, venue: str, new: str, now_ms: int, reason: str) -> None:
        old = self._venue[venue]
        self._venue[venue] = new
        self._venue_entered[venue] = now_ms
        self._probes[venue] = 0
        self._venue_path[venue].append(new)
        self._audit(now_ms, "TRANSITION", venue, old, new, reason)

    def _transition_global(self, new: str, now_ms: int, reason: str) -> None:
        old = self._global
        self._global = new
        self._global_entered = now_ms
        self._global_probes = 0
        self._global_path.append(new)
        self._audit(now_ms, "TRANSITION", "global", old, new, reason)

    def _recompute(self, now_ms: int, *, attempt_recover: bool) -> None:
        for venue in VENUES:
            desired, reason = self._desired_venue(venue, now_ms)
            if desired == MANUAL_INTERVENTION:
                self._manual_latch[venue] = True
            posted = self._venue[venue]
            if _SEVERITY[desired] > _SEVERITY[posted]:
                self._transition_venue(venue, desired, now_ms, reason)
            elif _SEVERITY[desired] < _SEVERITY[posted]:
                if self._manual_latch[venue]:
                    if attempt_recover:
                        self._audit(now_ms, "AUTO_RECOVERY_REJECTED", venue, posted, posted, "MANUAL_LATCH")
                elif attempt_recover and self._can_auto_recover(venue, now_ms):
                    self._transition_venue(venue, desired, now_ms, "HEALTH_RECOVERY")
                elif attempt_recover:
                    self._audit(now_ms, "RECOVERY_WAITING", venue, posted, posted, "PROBES_OR_COOLDOWN")
        desired_global, reason = self._desired_global()
        if _SEVERITY[desired_global] > _SEVERITY[self._global]:
            self._transition_global(desired_global, now_ms, reason)
        elif _SEVERITY[desired_global] < _SEVERITY[self._global]:
            if any(self._manual_latch.values()):
                if attempt_recover:
                    self._audit(now_ms, "AUTO_RECOVERY_REJECTED", "global", self._global, self._global, "MANUAL_LATCH")
            elif attempt_recover and self._can_recover_global(now_ms):
                self._transition_global(desired_global, now_ms, "HEALTH_RECOVERY")
            elif attempt_recover:
                self._audit(now_ms, "RECOVERY_WAITING", "global", self._global, self._global, "PROBES_OR_COOLDOWN")
        self._commands = tuple(self._plan())

    def _preserve_all(self, commands: list[SimCommand], reason: str) -> None:
        for position in self._positions.values():
            commands.append(SimCommand(
                "PRESERVE_HEDGED", position.venue_long, position.position_id, position.qty_long,
                position.qty_long * position.price_long, reason))
            commands.append(SimCommand(
                "PRESERVE_HEDGED", position.venue_short, position.position_id, position.qty_short,
                position.qty_short * position.price_short, reason))

    def _plan(self) -> list[SimCommand]:
        commands: list[SimCommand] = []
        if self._global == NORMAL:
            return commands
        if self._global == HEDGE_UNHEDGED:
            for position in self._positions.values():
                excess_qty, excess_notional, excess_venue = unhedged_leg(position)
                matched = min(position.qty_long, position.qty_short)
                if excess_qty > ZERO:
                    commands.append(SimCommand(
                        "HEDGE_EXCESS", excess_venue, position.position_id, excess_qty, excess_notional,
                        "UNHEDGED_LIMIT"))
                if matched > ZERO:
                    commands.append(SimCommand(
                        "PRESERVE_HEDGED", position.venue_long, position.position_id, matched,
                        matched * position.price_long, "MATCHED_QTY"))
                    commands.append(SimCommand(
                        "PRESERVE_HEDGED", position.venue_short, position.position_id, matched,
                        matched * position.price_short, "MATCHED_QTY"))
            commands.append(SimCommand("REJECT_NEW_OPENS", "", "", ZERO, ZERO, HEDGE_UNHEDGED))
            return commands
        if self._global == CANCEL_OPEN_ORDERS:
            for venue in VENUES:
                if self._venue[venue] == CANCEL_OPEN_ORDERS:
                    commands.append(SimCommand("CANCEL_RESTING", venue, "", ZERO, ZERO, "ORDER_FAILURE_OR_DISCONNECT"))
            self._preserve_all(commands, "PRESERVE_HEDGED")
            commands.append(SimCommand("REJECT_NEW_OPENS", "", "", ZERO, ZERO, CANCEL_OPEN_ORDERS))
            return commands
        if self._global == MANUAL_INTERVENTION:
            self._preserve_all(commands, "PRESERVE_HEDGED")
            commands.append(SimCommand("FREEZE_AUTO_FLATTEN", "", "", ZERO, ZERO, MANUAL_INTERVENTION))
            commands.append(SimCommand("REJECT_NEW_OPENS", "", "", ZERO, ZERO, HALT_NEW_OPENS))
            return commands
        self._preserve_all(commands, "PRESERVE_HEDGED")
        commands.append(SimCommand("REJECT_NEW_OPENS", "", "", ZERO, ZERO, self._global))
        return commands


def _hedge(position_id: str, underlying: str, venue_long: str, venue_short: str,
           qty_long: str, qty_short: str, price_long: str, price_short: str) -> SimPosition:
    return SimPosition(
        position_id, underlying, venue_long, venue_short, Decimal(qty_long), Decimal(qty_short),
        Decimal(price_long), Decimal(price_short))


def _check(checks: list[dict[str, object]], name: str, ok: bool, detail: str) -> None:
    checks.append({"name": name, "ok": ok, "detail": detail})


def _kinds(machine: RiskStateMachine) -> set[str]:
    return {command.kind for command in machine.commands()}


def _summary(scenario_id: str, name: str, machine: RiskStateMachine, checks: list[dict[str, object]],
             commands: tuple[SimCommand, ...] | None = None) -> dict[str, object]:
    planned = machine.commands() if commands is None else commands
    return {
        "id": scenario_id,
        "name": name,
        "passed": all(bool(item["ok"]) for item in checks),
        "global_state": machine.global_state,
        "global_path": list(machine.global_path),
        "venue_states": {venue: machine.venue_state(venue) for venue in VENUES},
        "venue_paths": {venue: list(machine.venue_path(venue)) for venue in VENUES},
        "enable_live_trading": machine.enable_live_trading,
        "is_simulated": machine.is_simulated,
        "mode": machine.mode,
        "checks": checks,
        "commands": [_command_row(command) for command in planned],
        "audit": [_audit_row(event) for event in machine.audit()],
    }


def _command_row(command: SimCommand) -> dict[str, object]:
    return {
        "kind": command.kind, "venue": command.venue, "position_id": command.position_id,
        "qty": dstr(command.qty), "notional": dstr(command.notional), "reason": command.reason,
        "is_simulated": True,
    }


def _audit_row(event: AuditEvent) -> dict[str, object]:
    return {
        "seq": event.seq, "now_ms": event.now_ms, "kind": event.kind, "scope": event.scope,
        "before": event.before, "after": event.after, "reason": event.reason,
    }


@dataclass(frozen=True)
class ScenarioRun:
    machine: RiskStateMachine
    summary: dict[str, object]


def run_api_streak() -> ScenarioRun:
    """API streak on a venue that still holds a hedge freezes flatten of the other leg."""
    machine = RiskStateMachine(simulation_limits())
    checks: list[dict[str, object]] = []
    opened = machine.request_open(_hedge("nvda", "NVDA", "arcus", "entropy", "1", "1", "100", "100"), 1000)
    machine.record_api_result("arcus", False, 2000)
    machine.record_api_result("arcus", False, 3000)
    still_normal = machine.venue_state("arcus") == NORMAL and machine.venue_state("entropy") == NORMAL
    machine.record_api_result("arcus", False, 4000)
    recovered = machine.try_auto_recover(50000)
    flatten = machine.request_flatten("nvda", 51000)
    second = machine.request_open(_hedge("aapl", "AAPL", "entropy", "lighter", "1", "1", "100", "100"), 52000)
    position = machine.position("nvda")
    kinds = _kinds(machine)
    entropy_preserved = any(
        command.kind == "PRESERVE_HEDGED" and command.venue == "entropy" and command.qty == Decimal(1)
        for command in machine.commands())
    _check(checks, "two_errors_do_not_trip", still_normal, "arcus/entropy NORMAL before the third failure")
    _check(checks, "open_accepted_while_normal", opened.allowed, "hedge registered before the streak")
    _check(checks, "arcus_manual", machine.venue_state("arcus") == MANUAL_INTERVENTION, machine.venue_state("arcus"))
    _check(checks, "entropy_isolated", machine.venue_state("entropy") == NORMAL, machine.venue_state("entropy"))
    _check(checks, "lighter_isolated", machine.venue_state("lighter") == NORMAL, machine.venue_state("lighter"))
    _check(checks, "global_manual", machine.global_state == MANUAL_INTERVENTION, machine.global_state)
    _check(checks, "auto_recover_rejected", recovered is False, "try_auto_recover left the latch set")
    _check(checks, "flatten_rejected", flatten.allowed is False, ",".join(flatten.reasons))
    _check(checks, "both_legs_unchanged", position.qty_long == Decimal(1) and position.qty_short == Decimal(1),
           f"long={dstr(position.qty_long)} short={dstr(position.qty_short)}")
    _check(checks, "no_flatten_command", _FLATTEN_KINDS.isdisjoint(kinds), ",".join(sorted(kinds)))
    _check(checks, "entropy_leg_preserved", entropy_preserved, "PRESERVE_HEDGED entropy qty=1")
    _check(checks, "new_opens_halted", second.allowed is False and any(
        command.kind == "REJECT_NEW_OPENS" for command in machine.commands()), "HALT_NEW_OPENS behavior")
    _check(checks, "live_stays_false", machine.enable_live_trading is False, "ENABLE_LIVE_TRADING")
    return ScenarioRun(machine, _summary("1", "api_streak_hedged_position", machine, checks))


def run_unhedged() -> ScenarioRun:
    """Unhedged notional above the cap proposes a hedge of the excess only."""
    machine = RiskStateMachine(simulation_limits())
    checks: list[dict[str, object]] = []
    machine.observe_position(_hedge("aapl", "AAPL", "arcus", "lighter", "1", "0.4", "100", "102"), 1000)
    posted = machine.global_state
    planned = machine.commands()
    hedges = [command for command in planned if command.kind == "HEDGE_EXCESS"]
    preserved = [command for command in planned if command.kind == "PRESERVE_HEDGED"]
    machine.apply_simulated_hedge(2000)
    position = machine.position("aapl")
    _check(checks, "state_hedge_unhedged", posted == HEDGE_UNHEDGED, posted)
    _check(checks, "excess_only", len(hedges) == 1 and hedges[0].qty == Decimal("0.6")
           and hedges[0].notional == Decimal(60) and hedges[0].venue == "arcus",
           f"qty={dstr(hedges[0].qty)} notional={dstr(hedges[0].notional)} venue={hedges[0].venue}" if hedges else "none")
    _check(checks, "short_venue_not_hedged", all(command.venue != "lighter" for command in hedges), "lighter")
    _check(checks, "matched_preserved_in_plan", any(
        command.venue == "lighter" and command.qty == Decimal("0.4") for command in preserved) and any(
        command.venue == "arcus" and command.qty == Decimal("0.4") for command in preserved), "matched 0.4")
    _check(checks, "inventory_matched_after_apply",
           position.qty_long == Decimal("0.4") and position.qty_short == Decimal("0.4"),
           f"long={dstr(position.qty_long)} short={dstr(position.qty_short)}")
    _check(checks, "venues_not_manually_broken", all(
        machine.venue_state(venue) == NORMAL for venue in VENUES), "all NORMAL")
    _check(checks, "live_stays_false", machine.enable_live_trading is False, "ENABLE_LIVE_TRADING")
    return ScenarioRun(machine, _summary("2", "unhedged_exposure", machine, checks, planned))


def run_daily_loss() -> ScenarioRun:
    """A daily loss at the cap halts new opens and leaves the hedge in place."""
    machine = RiskStateMachine(simulation_limits())
    checks: list[dict[str, object]] = []
    machine.request_open(_hedge("mu", "MU", "arcus", "entropy", "1", "1", "50", "50"), 1000)
    machine.note_daily_pnl(Decimal("-99"), 2000)
    below = machine.global_state == NORMAL
    machine.note_daily_pnl(Decimal("-100"), 3000)
    flatten = machine.request_flatten("mu", 4000)
    opened = machine.request_open(_hedge("intc", "INTC", "entropy", "lighter", "1", "1", "40", "40"), 5000)
    position = machine.position("mu")
    _check(checks, "below_cap_stays_normal", below, "pnl -99")
    _check(checks, "at_cap_halts", machine.global_state == HALT_NEW_OPENS, machine.global_state)
    _check(checks, "hedge_unchanged", position.qty_long == Decimal(1) and position.qty_short == Decimal(1),
           f"long={dstr(position.qty_long)} short={dstr(position.qty_short)}")
    _check(checks, "flatten_rejected", flatten.allowed is False, ",".join(flatten.reasons))
    _check(checks, "new_open_rejected", opened.allowed is False, ",".join(opened.reasons))
    _check(checks, "no_flatten_command", _FLATTEN_KINDS.isdisjoint(_kinds(machine)), ",".join(sorted(_kinds(machine))))
    _check(checks, "venues_remain_normal", all(machine.venue_state(venue) == NORMAL for venue in VENUES),
           "loss is global, venues stay healthy")
    _check(checks, "live_stays_false", machine.enable_live_trading is False, "ENABLE_LIVE_TRADING")
    return ScenarioRun(machine, _summary("3", "daily_loss_halt", machine, checks))


def run_stale_recovery() -> ScenarioRun:
    """A stale book halts one venue and returns to NORMAL after probes and cooldown."""
    machine = RiskStateMachine(simulation_limits())
    checks: list[dict[str, object]] = []
    machine.record_book("lighter", "STALE", 0)
    halted = (machine.global_state == HALT_NEW_OPENS and machine.venue_state("lighter") == HALT_NEW_OPENS
              and machine.venue_state("arcus") == NORMAL and machine.venue_state("entropy") == NORMAL)
    machine.record_book("lighter", "OK", 1000)
    after_fresh = machine.global_state
    machine.note_health_probe("lighter", True, 1000)
    machine.note_health_probe("lighter", True, 2000)
    machine.note_health_probe("lighter", True, 3000)
    early = machine.try_auto_recover(5000)
    after_early = machine.global_state
    restored = machine.try_auto_recover(10000)
    ack_used = any(event.kind == "MANUAL_ACK" for event in machine.audit())
    _check(checks, "stale_halts_lighter_only", halted, "lighter HALT, arcus/entropy NORMAL")
    _check(checks, "fresh_book_alone_does_not_restore", after_fresh == HALT_NEW_OPENS, after_fresh)
    _check(checks, "cooldown_blocks_early_recover", early is False and after_early == HALT_NEW_OPENS, after_early)
    _check(checks, "probes_and_cooldown_restore_normal",
           restored is True and machine.global_state == NORMAL and machine.venue_state("lighter") == NORMAL,
           " -> ".join(machine.global_path))
    _check(checks, "no_manual_ack", ack_used is False, "mild fault auto-recovers")
    _check(checks, "live_stays_false", machine.enable_live_trading is False, "ENABLE_LIVE_TRADING")
    return ScenarioRun(machine, _summary("4", "stale_book_recovery", machine, checks))


def run_manual_ack() -> ScenarioRun:
    """Severe latch ignores auto-recovery until an operator ack. Live trading stays off."""
    machine = RiskStateMachine(simulation_limits())
    checks: list[dict[str, object]] = []
    machine.request_open(_hedge("tsla", "TSLA", "arcus", "entropy", "1", "1", "200", "200"), 1000)
    machine.record_api_result("entropy", False, 2000)
    machine.record_api_result("entropy", False, 3000)
    machine.record_api_result("entropy", False, 4000)
    tripped = machine.venue_state("entropy") == MANUAL_INTERVENTION
    machine.record_api_result("entropy", True, 5000)
    machine.note_health_probe("entropy", True, 6000)
    machine.note_health_probe("entropy", True, 7000)
    machine.note_health_probe("entropy", True, 8000)
    rejected = machine.try_auto_recover(20000)
    held = machine.global_state == MANUAL_INTERVENTION and machine.position("tsla").qty_long == Decimal(1)
    acked = machine.acknowledge_manual_reset("entropy", "risk-operator", 20000, enable_live_trading=True)
    kinds = {event.kind for event in machine.audit()}
    _check(checks, "entropy_manual", tripped and machine.venue_state("arcus") == NORMAL, "arcus stayed NORMAL")
    _check(checks, "auto_recover_rejected", rejected is False and held, "state stayed MANUAL_INTERVENTION")
    _check(checks, "audit_records_rejection", "AUTO_RECOVERY_REJECTED" in kinds, "AUTO_RECOVERY_REJECTED")
    _check(checks, "ack_clears_manual", acked is True and machine.global_state == NORMAL
           and machine.venue_state("entropy") == NORMAL, " -> ".join(machine.global_path))
    _check(checks, "hedge_survived_reset", machine.position("tsla").qty_short == Decimal(1), "short qty=1")
    _check(checks, "ack_cannot_enable_live", machine.enable_live_trading is False and "LIVE_SWITCH_REFUSED" in kinds,
           "ENABLE_LIVE_TRADING false")
    _check(checks, "audit_has_ack", "MANUAL_ACK" in kinds, "MANUAL_ACK")
    return ScenarioRun(machine, _summary("5", "manual_reset_requires_ack", machine, checks))


def run_simulation() -> dict[str, object]:
    runs = (run_api_streak(), run_unhedged(), run_daily_loss(), run_stale_recovery(), run_manual_ack())
    scenarios = [run.summary for run in runs]
    if any(scenario.get("enable_live_trading") is not False or scenario.get("is_simulated") is not True
           for scenario in scenarios):
        raise RuntimeError("simulation report lost its simulated marker")
    report: dict[str, object] = {
        "schema": 1,
        "phase": 18,
        "is_simulated": True,
        "mode": RISK_SIM,
        "enable_live_trading": False,
        "scenarios": scenarios,
        "all_passed": all(bool(scenario["passed"]) for scenario in scenarios),
    }
    return report


def render_text(report: dict[str, object]) -> str:
    lines = [
        f"phase18 risk state machine  mode={report['mode']}  is_simulated=true"
        f"  enable_live_trading={str(report['enable_live_trading']).lower()}",
        "scenario checks:",
    ]
    scenarios = report["scenarios"]
    if not isinstance(scenarios, list):
        raise TypeError("scenarios")
    for scenario in scenarios:
        if not isinstance(scenario, dict):
            raise TypeError("scenario")
        path = " -> ".join(str(step) for step in scenario["global_path"])
        venues = scenario["venue_states"]
        if not isinstance(venues, dict):
            raise TypeError("venue_states")
        venue_text = " ".join(f"{name}={venues[name]}" for name in VENUES)
        lines.append(f"{scenario['id']} {scenario['name']}  path: {path}")
        lines.append(f"  venues: {venue_text}")
        checks = scenario["checks"]
        if not isinstance(checks, list):
            raise TypeError("checks")
        for item in checks:
            if not isinstance(item, dict):
                raise TypeError("check")
            mark = "ok" if item["ok"] else "FAIL"
            lines.append(f"  [{mark}] {item['name']}: {item['detail']}")
    lines.append(f"all_passed={report['all_passed']}")
    return "\n".join(lines) + "\n"
