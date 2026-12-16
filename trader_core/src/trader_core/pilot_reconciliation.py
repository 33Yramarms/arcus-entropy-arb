"""Read-only pilot exposure and daily-loss snapshot.

The functions here only parse bodies the caller already fetched. They do not
open sockets, read credentials, or change ``ENABLE_LIVE_TRADING``. A missing
field stays ``UNVERIFIED``. It is never replaced with zero.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping

from trader_core.clock import utc_iso
from trader_core.dec import D, ZERO, dstr

ENABLE_LIVE_TRADING = False
MODE = "READ_ONLY_RECONCILIATION"
NORMAL = "NORMAL"
DEGRADED = "DEGRADED"
VERIFIED = "VERIFIED"
UNVERIFIED = "UNVERIFIED"
BREACH = "BREACH"

# A snapshot older than this is not a live posture and its figures are not applied.
RECONCILIATION_MAX_AGE_MS = 15 * 60 * 1000
MAX_TOTAL_PILOT_EXPOSURE_USD = Decimal(100)
MAX_DAILY_LOSS_USD = Decimal(20)
FILL_PAGE_LIMIT = 1000
DAY_MS = 86_400_000
SKEW_MS = 60_000
MICROS_MIN = 100_000_000_000_000
VENUES = ("arcus", "entropy")
INFO_SOURCE_TESTNET = "testnet"
INFO_SOURCE_MAINNET_PUBLIC = "mainnet_public_readonly"
_INFO_SOURCES = frozenset({INFO_SOURCE_TESTNET, INFO_SOURCE_MAINNET_PUBLIC})


def _dec(value: object) -> Decimal | None:
    try:
        return D(value)
    except (TypeError, ValueError):
        return None


def _epoch_ms(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isdigit():
        return int(value)
    if isinstance(value, Decimal) and value.is_finite() and value >= 0 and value == value.to_integral_value():
        return int(value)
    return None


def _loss(pnl: Decimal) -> Decimal:
    """Non-negative loss from a verified signed pnl. A profit is a verified zero loss."""
    if pnl < ZERO:
        return -pnl
    return ZERO


def _blank(reason: str, probes: Mapping[str, str]) -> dict[str, Any]:
    return {
        "venue_health": DEGRADED,
        "exposure_usd": None,
        "daily_loss_usd": None,
        "exposure_status": UNVERIFIED,
        "daily_loss_status": UNVERIFIED,
        "reason": reason,
        "probes": dict(probes),
    }


def _ready(exposure: Decimal, loss: Decimal, probes: Mapping[str, str], method: str) -> dict[str, Any]:
    return {
        "venue_health": NORMAL,
        "exposure_usd": dstr(exposure),
        "daily_loss_usd": dstr(loss),
        "exposure_status": VERIFIED,
        "daily_loss_status": VERIFIED,
        "reason": None,
        "method": method,
        "probes": dict(probes),
    }


def parse_arcus_venue(positions: object, fills: object, *, now_ms: int,
                      markets_ok: bool, error: str | None = None) -> dict[str, Any]:
    """Arcus exposure from ``positionValueNotional`` and today's ``closedPnl`` plus open ``unrealizedPnl``.

    ``closedPnl`` is the exchange's realized figure and already includes the fill fee.
    An empty position map with a matching ``total`` is a verified zero, not a default.
    """
    probes = {
        "markets": NORMAL if markets_ok else DEGRADED,
        "positions": DEGRADED if error else NORMAL,
        "fills": DEGRADED if error else NORMAL,
    }
    if error:
        return _blank(error, probes)
    if not markets_ok:
        return _blank("markets_probe_failed", probes)
    if not isinstance(now_ms, int) or isinstance(now_ms, bool) or now_ms < 0:
        return _blank("clock", probes)
    if not isinstance(positions, Mapping) or not isinstance(positions.get("positions"), Mapping):
        probes["positions"] = DEGRADED
        return _blank("positions_shape", probes)
    rows = positions["positions"]
    total = positions.get("total")
    if isinstance(total, bool) or (total is not None and not isinstance(total, int)):
        probes["positions"] = DEGRADED
        return _blank("positions_total", probes)
    if isinstance(total, int) and total != len(rows):
        probes["positions"] = DEGRADED
        return _blank("positions_total", probes)
    exposure = ZERO
    unrealized = ZERO
    for row in rows.values():
        if not isinstance(row, Mapping):
            probes["positions"] = DEGRADED
            return _blank("position_row", probes)
        notional = _dec(row.get("positionValueNotional"))
        pnl = _dec(row.get("unrealizedPnl"))
        if notional is None or pnl is None:
            probes["positions"] = DEGRADED
            return _blank("position_field_missing", probes)
        exposure += abs(notional)
        unrealized += pnl
    if not isinstance(fills, Mapping) or not isinstance(fills.get("fills"), list):
        probes["fills"] = DEGRADED
        return _blank("fills_shape", probes)
    fill_rows = fills["fills"]
    fill_total = fills.get("total")
    if isinstance(fill_total, bool) or (fill_total is not None and not isinstance(fill_total, int)):
        probes["fills"] = DEGRADED
        return _blank("fills_total", probes)
    if isinstance(fill_total, int) and fill_total != len(fill_rows):
        probes["fills"] = DEGRADED
        return _blank("fills_total", probes)
    if len(fill_rows) >= FILL_PAGE_LIMIT:
        probes["fills"] = DEGRADED
        return _blank("fills_page_truncated", probes)
    day_start = (now_ms // DAY_MS) * DAY_MS
    realized = ZERO
    for row in fill_rows:
        if not isinstance(row, Mapping):
            probes["fills"] = DEGRADED
            return _blank("fill_row", probes)
        created = _epoch_ms(row.get("createdAt"))
        closed = _dec(row.get("closedPnl"))
        if created is None or created < MICROS_MIN or closed is None:
            probes["fills"] = DEGRADED
            return _blank("fill_field_missing", probes)
        created_ms = created // 1000
        if created_ms > now_ms + SKEW_MS:
            probes["fills"] = DEGRADED
            return _blank("fill_clock", probes)
        if created_ms >= day_start:
            realized += closed
    return _ready(exposure, _loss(realized + unrealized), probes, "fills_closed_pnl_plus_unrealized")


def _clearinghouse_exposure(body: object) -> Decimal | None:
    """Absolute notional from ``marginSummary.totalNtlPos``, checked against each open ``positionValue``."""
    if not isinstance(body, Mapping):
        return None
    summary = body.get("marginSummary")
    positions = body.get("assetPositions")
    if not isinstance(summary, Mapping) or not isinstance(positions, list):
        return None
    total = _dec(summary.get("totalNtlPos"))
    if total is None or total < ZERO:
        return None
    summed = ZERO
    for wrapper in positions:
        if not isinstance(wrapper, Mapping):
            return None
        position = wrapper.get("position")
        if not isinstance(position, Mapping):
            return None
        size = _dec(position.get("szi"))
        if size is None:
            return None
        if size == ZERO:
            continue
        value = _dec(position.get("positionValue"))
        if value is None:
            return None
        summed += abs(value)
    if summed != total:
        return None
    return total


def _perp_day_loss(portfolio: object, now_ms: int) -> Decimal | None:
    if not isinstance(portfolio, list):
        return None
    history = None
    for row in portfolio:
        if isinstance(row, list) and len(row) == 2 and row[0] == "perpDay" and isinstance(row[1], Mapping):
            history = row[1].get("pnlHistory")
            break
    if not isinstance(history, list) or not history:
        return None
    last = history[-1]
    if not isinstance(last, list) or len(last) != 2:
        return None
    stamp = _epoch_ms(last[0])
    pnl = _dec(last[1])
    if stamp is None or pnl is None:
        return None
    day_start = (now_ms // DAY_MS) * DAY_MS
    if stamp < day_start or stamp > now_ms + SKEW_MS:
        return None
    return _loss(pnl)


def parse_entropy_venue(core: object, hip3: object, portfolio: object, *, now_ms: int,
                        mids_ok: bool, core_error: str | None = None,
                        hip3_error: str | None = None, portfolio_error: str | None = None,
                        info_source: str = INFO_SOURCE_TESTNET) -> dict[str, Any]:
    """Entropy exposure and ``perpDay`` loss.

    The testnet source is the core book plus the HIP-3 ``io`` book. The public mainnet
    source is the ``io`` book alone; a missing core read is not filled with zero.
    A failed read leaves the venue unverified.
    """
    source = info_source if info_source in _INFO_SOURCES else ""
    public_io = source == INFO_SOURCE_MAINNET_PUBLIC
    probes = {
        "all_mids": NORMAL if mids_ok else DEGRADED,
        "hip3_io": DEGRADED if hip3_error else NORMAL,
        "portfolio": DEGRADED if portfolio_error else NORMAL,
    }
    if not public_io:
        probes["clearinghouse"] = DEGRADED if core_error else NORMAL

    def _finish(row: dict[str, Any]) -> dict[str, Any]:
        row["info_source"] = source or UNVERIFIED
        return row

    if not source:
        return _finish(_blank("info_source", probes))
    if hip3_error:
        return _finish(_blank("hip3_io_unavailable", probes))
    if portfolio_error:
        return _finish(_blank(portfolio_error, probes))
    if not public_io and core_error:
        return _finish(_blank(core_error, probes))
    if not mids_ok:
        return _finish(_blank("all_mids_probe_failed", probes))
    if not isinstance(now_ms, int) or isinstance(now_ms, bool) or now_ms < 0:
        return _finish(_blank("clock", probes))
    hip3_exposure = _clearinghouse_exposure(hip3)
    loss = _perp_day_loss(portfolio, now_ms)
    if hip3_exposure is None:
        probes["hip3_io"] = DEGRADED
        return _finish(_blank("hip3_field_missing", probes))
    if loss is None:
        probes["portfolio"] = DEGRADED
        return _finish(_blank("perp_day_pnl_missing", probes))
    if public_io:
        return _finish(_ready(hip3_exposure, loss, probes, "hip3_io_total_ntl_plus_perp_day"))
    core_exposure = _clearinghouse_exposure(core)
    if core_exposure is None:
        probes["clearinghouse"] = DEGRADED
        return _finish(_blank("clearinghouse_field_missing", probes))
    return _finish(_ready(core_exposure + hip3_exposure, loss, probes, "clearinghouse_total_ntl_plus_perp_day"))


def build_snapshot(arcus: Mapping[str, Any], entropy: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    """Combine the two venues. One unverified venue makes the book unverified."""
    if ENABLE_LIVE_TRADING is not False:
        raise RuntimeError("ENABLE_LIVE_TRADING must stay false")
    venues = {"arcus": dict(arcus), "entropy": dict(entropy)}
    source = entropy.get("info_source")
    known_source = source in _INFO_SOURCES
    ready = known_source and all(
        row.get("venue_health") == NORMAL
        and row.get("exposure_status") == VERIFIED
        and row.get("daily_loss_status") == VERIFIED
        for row in venues.values()
    )
    exposure: Decimal | None = None
    loss: Decimal | None = None
    if ready:
        exposure = D(arcus.get("exposure_usd")) + D(entropy.get("exposure_usd"))
        loss = D(arcus.get("daily_loss_usd")) + D(entropy.get("daily_loss_usd"))
        posture = NORMAL if exposure <= MAX_TOTAL_PILOT_EXPOSURE_USD and loss <= MAX_DAILY_LOSS_USD else BREACH
        exposure_status = VERIFIED
        loss_status = VERIFIED
    else:
        posture = UNVERIFIED
        exposure_status = UNVERIFIED
        loss_status = UNVERIFIED
    return {
        "schema": 1,
        "phase": 20,
        "mode": MODE,
        "is_simulated": False,
        "enable_live_trading": False,
        "orders_sent": False,
        "mainnet": False,
        "read_only": True,
        "entropy_info_source": source if known_source else UNVERIFIED,
        "collected_at_ms": now_ms,
        "collected_at": utc_iso(now_ms),
        "max_age_ms": RECONCILIATION_MAX_AGE_MS,
        "venues": venues,
        "current_pilot_exposure_usd": dstr(exposure),
        "current_daily_loss_usd": dstr(loss),
        "exposure_status": exposure_status,
        "daily_loss_status": loss_status,
        "risk_posture": posture,
    }


def inspect_reconciliation(doc: object, *, now_ms: int | None,
                           venues: tuple[str, ...]) -> dict[str, Any]:
    """Decide whether a snapshot may clear the live-posture blocker and supply Gate 5 figures."""
    view: dict[str, Any] = {
        "fresh": False,
        "clears_posture": False,
        "apply_figures": False,
        "stale": False,
        "unverified": False,
        "exposure": None,
        "loss": None,
        "risk_posture": None,
        "reason": "",
    }
    if not isinstance(doc, Mapping):
        view["unverified"] = True
        view["reason"] = "not_an_object"
        return view
    view["risk_posture"] = doc.get("risk_posture")
    if (doc.get("mode") != MODE or doc.get("is_simulated") is not False
            or doc.get("enable_live_trading") is not False or doc.get("orders_sent") is True
            or doc.get("mainnet") is True):
        view["unverified"] = True
        view["reason"] = "not_a_live_reconciliation"
        return view
    collected = doc.get("collected_at_ms")
    if (not isinstance(collected, int) or isinstance(collected, bool) or now_ms is None
            or not isinstance(now_ms, int) or isinstance(now_ms, bool)):
        view["unverified"] = True
        view["reason"] = "timestamp"
        return view
    age = now_ms - collected
    if age < 0 or age > RECONCILIATION_MAX_AGE_MS:
        view["stale"] = True
        view["reason"] = "stale"
        return view
    view["fresh"] = True
    rows = doc.get("venues")
    if not isinstance(rows, Mapping):
        view["unverified"] = True
        view["reason"] = "venues"
        return view
    health_ok = True
    for venue in venues:
        row = rows.get(venue)
        if not isinstance(row, Mapping) or row.get("venue_health") != NORMAL:
            health_ok = False
    if not health_ok:
        view["unverified"] = True
        view["reason"] = "venue_health"
        return view
    view["clears_posture"] = True
    if doc.get("exposure_status") != VERIFIED or doc.get("daily_loss_status") != VERIFIED:
        view["unverified"] = True
        view["reason"] = "figures"
        return view
    if doc.get("risk_posture") not in (NORMAL, BREACH):
        view["unverified"] = True
        view["reason"] = "risk_posture"
        return view
    exposure = _dec(doc.get("current_pilot_exposure_usd"))
    loss = _dec(doc.get("current_daily_loss_usd"))
    if exposure is None or loss is None or exposure < ZERO or loss < ZERO:
        view["unverified"] = True
        view["clears_posture"] = False
        view["reason"] = "figures"
        return view
    view["apply_figures"] = True
    view["exposure"] = exposure
    view["loss"] = loss
    return view


def render_text(snapshot: Mapping[str, Any]) -> str:
    """Operator summary. Amounts that were not verified print as unverified, never as zero."""
    exposure = snapshot.get("current_pilot_exposure_usd")
    loss = snapshot.get("current_daily_loss_usd")
    lines = [
        "phase20 reconciliation  mode={mode}  is_simulated={sim}  orders_sent=false  mainnet=false"
        "  enable_live_trading=false".format(
            mode=snapshot.get("mode"), sim=str(snapshot.get("is_simulated")).lower()),
        "collected_at={stamp}  risk_posture={posture}  entropy_info_source={source}".format(
            stamp=snapshot.get("collected_at"), posture=snapshot.get("risk_posture"),
            source=snapshot.get("entropy_info_source") or "(unverified)"),
        "exposure={exposure}  status={status}  daily_loss={loss}  status={loss_status}".format(
            exposure=exposure if exposure not in (None, "") else "(unverified)",
            status=snapshot.get("exposure_status"),
            loss=loss if loss not in (None, "") else "(unverified)",
            loss_status=snapshot.get("daily_loss_status")),
    ]
    venues = snapshot.get("venues") if isinstance(snapshot.get("venues"), Mapping) else {}
    for name in VENUES:
        row = venues.get(name) if isinstance(venues, Mapping) else None
        if not isinstance(row, Mapping):
            lines.append(f"{name}: health=(missing)")
            continue
        row_exposure = row.get("exposure_usd")
        row_loss = row.get("daily_loss_usd")
        lines.append(
            "{name}: health={health}  exposure={exposure}  daily_loss={loss}  reason={reason}".format(
                name=name, health=row.get("venue_health"),
                exposure=row_exposure if row_exposure not in (None, "") else "(unverified)",
                loss=row_loss if row_loss not in (None, "") else "(unverified)",
                reason=row.get("reason") or "-"))
    return "\n".join(lines) + "\n"
