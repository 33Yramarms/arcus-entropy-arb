"""Dead man's switch heartbeat manager (Sprint 5A) — venue-side "cancel all my orders at time T" kept armed.

Contract (docs excerpts in ``docs_snapshot/dead_mans_switch_20261201.md``): every venue offers a switch that cancels
every open order once an ABSOLUTE deadline passes without a refresh — Arcus per-subaccount schedule-cancel-all
(epoch µs, lead 5 s .. 5 min, 10 auto-fires per UTC day), Hyperliquid schedule-cancel action (time >= now + 5 s,
10 triggers per day), Lighter scheduled cancel-all transaction (TxTypeL2CancelAllOrders, exact parameters
TODO: VERIFY_FROM_DOCS). The manager talks to venues ONLY through
:meth:`trader_core.exec_base.ExecutionAdapter.set_dead_man_switch` (absolute deadline in Unix ms; unit conversion is the
adapter's job). It contains no network code and no key material.

Behaviour (injectable :class:`~trader_core.clock.Clock`, integer ms):
* every ``refresh_ms`` (default 20 s; Lighter must use a longer cadence — scheduled cancel-all lead is 5 min .. 15 days)
  each ACTIVE venue is re-armed with ``deadline = now + window_ms`` (default 60 s for Arcus/HL; Lighter default
  helper :func:`lighter_dms_config` uses 360 s / 120 s refresh);
  a refresh always sends a NEW, strictly later deadline (Arcus: reusing a past deadline does not extend the arm);
* a failed renewal (any exception from the adapter, incl. :class:`~trader_core.exec_base.ExecutionError`) is retried
  after ``retry_ms`` (default 5 s); after ``max_failures`` (default 2) CONSECUTIVE failures on a venue the manager calls
  :meth:`RiskEngine.block_venue_opens` — NEW opens touching that venue are refused (``VENUE_OPENS_BLOCKED``), while
  :meth:`RiskEngine.evaluate_risk_reducing` hedge / repair / flatten / close orders stay allowed — and records an
  ALERT event. With 20 s refresh and 2 failures the block lands well before the 60 s venue-side deadline expires
  (worst case ≈ 20 s + 5 s after the last good arm), i.e. before the exchange could silently cancel resting orders.
* the first successful renewal afterwards unblocks the venue and records a RECOVERED event;
* :meth:`disarm_all` (clean shutdown) sends ``None``; if the process dies instead, the last deadline simply expires and
  the venue cancels everything (tested with a mock venue in tests/test_dead_man_switch.py).

Lighter key slots: Lighter API keys can carry a MARKET WHITELIST; a whitelisted key may only act in its markets
(error 71003 "api key with a market whitelist can only trade in its markets"). An account-wide cancel-all from such a
key is therefore expected to be refused, so the Lighter switch MUST use its own dedicated key slot
(``dms_key_slot``) that is never the order key slot (``order_key_slot``). :class:`DmsVenueConfig` refuses a missing or
reused slot at construction. Official api-keys.md (Sprint 5B): a market-whitelisted key cannot set or abort a dead man's switch
(error 71003); a separate non-whitelisted key IS required.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Mapping

from trader_core.clock import Clock
from trader_core.exec_base import ExecutionAdapter
from trader_core.models import VenueId
from trader_core.risk import RiskEngine

DMS_REFRESH_MS = 20_000
DMS_WINDOW_MS = 60_000
DMS_RETRY_MS = 5_000
DMS_MAX_FAILURES = 2
# documented lead-time bounds of the venue switch (ms); None = no documented maximum
VENUE_LEAD_BOUNDS_MS: Mapping[VenueId, tuple[int, int | None]] = {
    VenueId.ARCUS: (5_000, 300_000),          # "Minimum lead is 5 seconds; maximum lead is 5 minutes"
    VenueId.HYPERLIQUID: (5_000, None),       # "at least 5 seconds after the current time"
    # Official lighter-go constants.go (in sync with the sequencer): 5 minutes .. 15 days.
    # Gitbook prose does not document the names Min/MaxOrderCancelAllPeriod — see
    # docs_snapshot/sprint5b_protocol_todos_20261202.md.
    VenueId.LIGHTER: (300_000, 1_296_000_000),
}


class DmsConfigError(ValueError):
    pass


@dataclass(frozen=True)
class DmsVenueConfig:
    venue: VenueId
    refresh_ms: int = DMS_REFRESH_MS
    window_ms: int = DMS_WINDOW_MS
    retry_ms: int = DMS_RETRY_MS
    dms_key_slot: int | None = None           # Lighter: dedicated API key index for the switch (REQUIRED)
    order_key_slot: int | None = None         # Lighter: API key index used for orders (may be market-whitelisted)

    def __post_init__(self) -> None:
        for name in ("refresh_ms", "window_ms", "retry_ms"):
            v = getattr(self, name)
            if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
                raise DmsConfigError(f"{name} must be a positive int (ms)")
        if self.refresh_ms >= self.window_ms or self.retry_ms > self.refresh_ms:
            raise DmsConfigError("need retry_ms <= refresh_ms < window_ms (renew well before the venue deadline)")
        if self.refresh_ms * DMS_MAX_FAILURES >= self.window_ms:
            raise DmsConfigError(f"{DMS_MAX_FAILURES} missed refreshes must still land before the window expires")
        lo, hi = VENUE_LEAD_BOUNDS_MS[self.venue]
        if self.window_ms < lo or (hi is not None and self.window_ms > hi):
            raise DmsConfigError(f"{self.venue.value} switch window {self.window_ms} ms outside [{lo}, {hi}] ms")
        if self.venue is VenueId.LIGHTER:
            if self.dms_key_slot is None:
                raise DmsConfigError("Lighter needs a dedicated dms_key_slot (a market-whitelisted order key cannot "
                                     "cancel account-wide: error 71003)")
            if self.dms_key_slot == self.order_key_slot:
                raise DmsConfigError("Lighter dms_key_slot must differ from order_key_slot (error 71003)")
        for slot in (self.dms_key_slot, self.order_key_slot):
            if slot is not None and (not isinstance(slot, int) or isinstance(slot, bool) or slot < 0):
                raise DmsConfigError("key slots are non-negative ints")



def lighter_dms_config(*, dms_key_slot: int, order_key_slot: int,
                       window_ms: int = 360_000, refresh_ms: int = 120_000,
                       retry_ms: int = 30_000) -> DmsVenueConfig:
    """Lighter-legal dead man's switch timing (window >= 5 min). ``dms_key_slot`` must be a
    non-whitelisted key, distinct from ``order_key_slot`` (official 71003 rule)."""
    return DmsVenueConfig(VenueId.LIGHTER, refresh_ms=refresh_ms, window_ms=window_ms, retry_ms=retry_ms,
                          dms_key_slot=dms_key_slot, order_key_slot=order_key_slot)


class DmsEventKind(StrEnum):
    ARMED = "ARMED"
    RENEWED = "RENEWED"
    RENEW_FAILED = "RENEW_FAILED"
    ALERT_OPENS_BLOCKED = "ALERT_OPENS_BLOCKED"
    RECOVERED = "RECOVERED"
    DISARMED = "DISARMED"
    DISARM_FAILED = "DISARM_FAILED"


@dataclass(frozen=True)
class DmsEvent:
    ts_ms: int
    venue: VenueId
    kind: DmsEventKind
    detail: str = ""
    level: str = "INFO"


@dataclass
class _VenueDms:
    cfg: DmsVenueConfig
    next_due_ms: int = 0
    deadline_ms: int | None = None            # last deadline the venue ACCEPTED
    consecutive_failures: int = 0
    renewals: int = 0
    failures: int = 0
    blocked: bool = False


@dataclass
class DeadManSwitchManager:
    clock: Clock
    adapters: Mapping[VenueId, ExecutionAdapter]
    risk: RiskEngine
    configs: Mapping[VenueId, DmsVenueConfig]
    max_failures: int = DMS_MAX_FAILURES
    events: list[DmsEvent] = field(default_factory=list)

    def __post_init__(self) -> None:
        missing = set(self.adapters) - set(self.configs)
        if missing:
            raise DmsConfigError(f"no dead man's switch config for {sorted(v.value for v in missing)}")
        for v, c in self.configs.items():
            if c.venue is not v:
                raise DmsConfigError(f"config for {v.value} names {c.venue.value}")
        self._st = {v: _VenueDms(self.configs[v]) for v in self.adapters}

    # ------------------------------------------------------------------ introspection
    def state(self, venue: VenueId) -> _VenueDms:
        return self._st[venue]

    def deadline(self, venue: VenueId) -> int | None:
        return self._st[venue].deadline_ms

    def _event(self, venue: VenueId, kind: DmsEventKind, detail: str = "", level: str = "INFO") -> None:
        self.events.append(DmsEvent(self.clock.now_ms(), venue, kind, detail, level))

    def next_due_ms(self) -> int | None:
        return min((s.next_due_ms for s in self._st.values()), default=None)

    # ------------------------------------------------------------------ heartbeat
    async def renew(self, venue: VenueId) -> bool:
        st = self._st[venue]
        now = self.clock.now_ms()
        deadline = now + st.cfg.window_ms
        if st.deadline_ms is not None and deadline <= st.deadline_ms:
            deadline = st.deadline_ms + 1                    # always strictly later than the last accepted arm
        try:
            ack = await self.adapters[venue].set_dead_man_switch(deadline)
        except Exception as exc:                             # noqa: BLE001 — every failure counts, never propagates
            st.failures += 1
            st.consecutive_failures += 1
            st.next_due_ms = now + st.cfg.retry_ms
            self._event(venue, DmsEventKind.RENEW_FAILED,
                        f"{st.consecutive_failures} in a row: {type(exc).__name__}: {exc}"[:300], "WARNING")
            if st.consecutive_failures >= self.max_failures and not st.blocked:
                st.blocked = True
                why = (f"dead man's switch renewal failed {st.consecutive_failures}x "
                       f"(last accepted deadline {st.deadline_ms})")
                self.risk.block_venue_opens(venue, why)
                self._event(venue, DmsEventKind.ALERT_OPENS_BLOCKED, why, "ALERT")
            return False
        first = st.deadline_ms is None
        st.deadline_ms = ack.deadline_ms if ack.deadline_ms is not None else deadline
        st.renewals += 1
        st.consecutive_failures = 0
        st.next_due_ms = now + st.cfg.refresh_ms
        self._event(venue, DmsEventKind.ARMED if first else DmsEventKind.RENEWED, f"deadline {st.deadline_ms}")
        if st.blocked:
            st.blocked = False
            self.risk.unblock_venue_opens(venue)
            self._event(venue, DmsEventKind.RECOVERED, f"renewed, opens unblocked (deadline {st.deadline_ms})")
        return True

    async def tick(self) -> list[DmsEvent]:
        """Renew every venue that is due at ``clock.now_ms()``; returns the events produced by this tick."""
        n = len(self.events)
        now = self.clock.now_ms()
        for v, st in self._st.items():
            if now >= st.next_due_ms:
                await self.renew(v)
        return self.events[n:]

    async def disarm_all(self) -> None:
        """Clean shutdown: remove every venue-side switch (a crash instead lets the deadline expire)."""
        for v in self._st:
            try:
                await self.adapters[v].set_dead_man_switch(None)
            except Exception as exc:                         # noqa: BLE001
                self._event(v, DmsEventKind.DISARM_FAILED, f"{type(exc).__name__}: {exc}"[:300], "WARNING")
                continue
            self._st[v].deadline_ms = None
            self._event(v, DmsEventKind.DISARMED)


__all__ = ["DMS_MAX_FAILURES", "DMS_REFRESH_MS", "DMS_RETRY_MS", "DMS_WINDOW_MS", "VENUE_LEAD_BOUNDS_MS",
           "DeadManSwitchManager", "DmsConfigError", "DmsEvent", "DmsEventKind", "DmsVenueConfig", "lighter_dms_config"]
