"""Offline small-capital live admission gate.

The gate only reads snapshots the caller already loaded. It does not place orders,
read credentials, or change ``ENABLE_LIVE_TRADING``. That switch stays hard-false
in this process. A snapshot that records the switch as false is a blocker
(``LIVE_TRADING_DISABLED``). A full pass is ``GO`` only when every gate is clear.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping

from trader_core.dec import D, dstr
from trader_core.pilot_reconciliation import inspect_reconciliation

ENABLE_LIVE_TRADING = False
GO = "GO"
NO_GO = "NO_GO"

GATE_CONTRACT = "gate1_contract"
GATE_COST = "gate2_cost"
GATE_RISK = "gate3_risk"
GATE_TESTNET = "gate4_testnet"
GATE_PILOT = "gate5_pilot"

MAX_NOTIONAL_PER_TRADE_USD = Decimal(50)
MAX_TOTAL_PILOT_EXPOSURE_USD = Decimal(100)
MAX_DAILY_LOSS_USD = Decimal(20)
ALLOWED_UNDERLYINGS = frozenset({
    "AAPL", "AMD", "AMZN", "GOOGL", "INTC", "META", "MSFT", "MU", "NVDA", "QQQ", "SPY", "TSLA", "BTC",
})
PAIR_VENUES = {
    "arcus_lighter": ("arcus", "lighter"),
    "arcus_entropy": ("arcus", "entropy"),
    "entropy_lighter": ("entropy", "lighter"),
}
_GATES = (
    (GATE_CONTRACT, "contract eligibility"),
    (GATE_COST, "cost and book quality"),
    (GATE_RISK, "risk posture and live switch"),
    (GATE_TESTNET, "testnet lifecycle"),
    (GATE_PILOT, "pilot caps"),
)
_HARD_CAPS = (
    ("max_notional_per_trade_usd", MAX_NOTIONAL_PER_TRADE_USD),
    ("max_total_pilot_exposure_usd", MAX_TOTAL_PILOT_EXPOSURE_USD),
    ("max_daily_loss_usd", MAX_DAILY_LOSS_USD),
)


def _block(gate: str, code: str, detail: str) -> dict[str, str]:
    return {"gate": gate, "code": code, "detail": detail}


def _money(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        number = D(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return number


def _rows(doc: Mapping[str, Any] | None, key: str) -> list[Mapping[str, Any]] | None:
    if doc is None:
        return None
    raw = doc.get(key)
    if not isinstance(raw, list):
        return []
    return [row for row in raw if isinstance(row, Mapping)]


def select_target(phase15: Mapping[str, Any] | None, phase13: Mapping[str, Any] | None) -> tuple[str, str] | None:
    """Prefer the ranker's first candidate, then the first canonical hedge pair."""
    if isinstance(phase15, Mapping):
        for key in ("top_candidates", "opportunities"):
            rows = _rows(phase15, key)
            for row in rows or []:
                pair, underlying = row.get("pair"), row.get("underlying")
                if isinstance(pair, str) and pair in PAIR_VENUES and isinstance(underlying, str) and underlying:
                    return pair, underlying
    if isinstance(phase13, Mapping):
        groups = phase13.get("hedge_pairs")
        if isinstance(groups, Mapping):
            for pair in PAIR_VENUES:
                group = groups.get(pair)
                if not isinstance(group, Mapping):
                    continue
                for row in _rows(group, "pairs") or []:
                    underlying = row.get("underlying")
                    if isinstance(underlying, str) and underlying:
                        return pair, underlying
    return None


def _listings(phase13: Mapping[str, Any], pair: str, underlying: str) -> list[Mapping[str, Any]]:
    groups = phase13.get("hedge_pairs")
    if not isinstance(groups, Mapping):
        return []
    group = groups.get(pair)
    if not isinstance(group, Mapping):
        return []
    return [row for row in (_rows(group, "pairs") or []) if row.get("underlying") == underlying]


def _opportunities(phase15: Mapping[str, Any], pair: str, underlying: str) -> list[Mapping[str, Any]]:
    return [row for row in (_rows(phase15, "opportunities") or [])
            if row.get("pair") == pair and row.get("underlying") == underlying]


def _fee_known(leg: object) -> bool:
    if not isinstance(leg, Mapping):
        return False
    return leg.get("maker_bps") not in (None, "") and leg.get("taker_bps") not in (None, "")


def _gate_contract(phase13: Mapping[str, Any] | None, pair: str, underlying: str) -> tuple[list[str], list[dict[str, str]]]:
    if phase13 is None:
        return [], [_block(GATE_CONTRACT, "SNAPSHOT_MISSING", "phase13")]
    if pair not in PAIR_VENUES:
        return [], [_block(GATE_CONTRACT, "PAIR_NOT_FOUND", pair or "(empty)")]
    listings = _listings(phase13, pair, underlying)
    if not listings:
        return [], [_block(GATE_CONTRACT, "PAIR_NOT_FOUND", f"{pair} {underlying}")]
    passed: list[str] = []
    blockers: list[dict[str, str]] = []
    for row in listings:
        status = str(row.get("eligibility") or "")
        if status == "ELIGIBLE":
            passed.append(f"ELIGIBLE {pair} {underlying}")
            continue
        if status == "WATCH_ONLY":
            blockers.append(_block(GATE_CONTRACT, "WATCH_ONLY", f"{pair} {underlying} is WATCH_ONLY"))
        elif status == "INCOMPATIBLE":
            blockers.append(_block(GATE_CONTRACT, "INCOMPATIBLE", f"{pair} {underlying} is INCOMPATIBLE"))
        else:
            blockers.append(_block(GATE_CONTRACT, "PAIR_NOT_ELIGIBLE", f"{pair} {underlying} is {status or 'missing'}"))
    return passed, blockers


def _gate_cost(phase15: Mapping[str, Any] | None, pair: str, underlying: str) -> tuple[list[str], list[dict[str, str]]]:
    if phase15 is None:
        return [], [_block(GATE_COST, "SNAPSHOT_MISSING", "phase15")]
    rows = _opportunities(phase15, pair, underlying)
    if not rows:
        return [], [_block(GATE_COST, "NO_ACTIONABLE", f"{pair} {underlying} has no opportunity row")]
    passed: list[str] = []
    blockers: list[dict[str, str]] = []
    fees_ok = True
    mismatch = False
    actionable = 0
    for row in rows:
        reasons = row.get("reject_reasons") or []
        if not isinstance(reasons, list):
            reasons = []
        fees = row.get("fees") if isinstance(row.get("fees"), Mapping) else {}
        if "FEE_UNKNOWN" in reasons or not _fee_known(fees.get("long")) or not _fee_known(fees.get("short")):
            fees_ok = False
        if "SUSPECTED_ASSET_MISMATCH" in reasons:
            mismatch = True
        if row.get("status") == "ACTIONABLE":
            actionable += 1
    if fees_ok:
        passed.append(f"fees verified {pair} {underlying}")
    else:
        blockers.append(_block(GATE_COST, "FEE_UNKNOWN", f"{pair} {underlying}"))
    if mismatch:
        blockers.append(_block(GATE_COST, "SUSPECTED_ASSET_MISMATCH", f"{pair} {underlying}"))
    else:
        passed.append(f"no suspected mismatch {pair} {underlying}")
    if actionable:
        passed.append(f"ACTIONABLE {pair} {underlying} count={actionable}")
    else:
        blockers.append(_block(GATE_COST, "NO_ACTIONABLE", f"{pair} {underlying}"))
    return passed, blockers


def _gate_risk(phase18: Mapping[str, Any] | None, venues: tuple[str, ...],
               view: Mapping[str, Any] | None = None) -> tuple[list[str], list[dict[str, str]]]:
    if phase18 is None:
        blockers = [_block(GATE_RISK, "SNAPSHOT_MISSING", "phase18")]
        if view is not None and view.get("stale") is True:
            blockers.append(_block(GATE_RISK, "RECONCILIATION_STALE", str(view.get("reason") or "stale")))
        return [], blockers
    passed: list[str] = []
    blockers: list[dict[str, str]] = []
    switch = phase18.get("enable_live_trading")
    if switch is False:
        blockers.append(_block(GATE_RISK, "LIVE_TRADING_DISABLED", "ENABLE_LIVE_TRADING is false"))
    elif switch is not True:
        blockers.append(_block(GATE_RISK, "LIVE_TRADING_UNVERIFIED", "ENABLE_LIVE_TRADING is not an explicit bool"))
    else:
        passed.append("ENABLE_LIVE_TRADING observed true in the snapshot")
    if view is not None and view.get("stale") is True:
        blockers.append(_block(GATE_RISK, "RECONCILIATION_STALE", str(view.get("reason") or "stale")))
    if view is not None and view.get("clears_posture") is True:
        passed.append("read-only reconciliation venues NORMAL")
    elif phase18.get("is_simulated") is True or phase18.get("mode") == "RISK_SIM":
        blockers.append(_block(GATE_RISK, "RISK_POSTURE_NOT_LIVE", "phase 18 snapshot is a fault-injection sim"))
    else:
        states = phase18.get("venue_states")
        global_state = phase18.get("global_state")
        if global_state != "NORMAL":
            blockers.append(_block(GATE_RISK, "RISK_NOT_NORMAL", f"global={global_state}"))
        else:
            passed.append("global NORMAL")
        if not isinstance(states, Mapping):
            blockers.append(_block(GATE_RISK, "RISK_NOT_NORMAL", "venue_states missing"))
        else:
            for venue in venues:
                state = states.get(venue)
                if state == "NORMAL":
                    passed.append(f"{venue} NORMAL")
                else:
                    blockers.append(_block(GATE_RISK, "RISK_NOT_NORMAL", f"{venue}={state}"))
    if view is not None and view.get("unverified") is True and view.get("clears_posture") is not True:
        blockers.append(_block(GATE_RISK, "RECONCILIATION_UNVERIFIED", str(view.get("reason") or "unverified")))
    return passed, blockers


def _gate_testnet(phase19: Mapping[str, Any] | None, venues: tuple[str, ...]) -> tuple[list[str], list[dict[str, str]]]:
    if phase19 is None:
        return [], [_block(GATE_TESTNET, "SNAPSHOT_MISSING", "phase19")]
    passed: list[str] = []
    blockers: list[dict[str, str]] = []
    if phase19.get("mainnet") is False:
        passed.append("mainnet=false")
    else:
        blockers.append(_block(GATE_TESTNET, "MAINNET_NOT_FALSE", f"mainnet={phase19.get('mainnet')!r}"))
    found: dict[str, str] = {}
    for row in _rows(phase19, "venues") or []:
        venue = row.get("venue")
        if isinstance(venue, str):
            found[venue] = str(row.get("status") or "")
    for venue in venues:
        status = found.get(venue)
        if status == "PASSED":
            passed.append(f"{venue} PASSED")
        elif status is None:
            blockers.append(_block(GATE_TESTNET, "TESTNET_NOT_PASSED", f"{venue} missing"))
        else:
            blockers.append(_block(GATE_TESTNET, "TESTNET_NOT_PASSED", f"{venue}={status}"))
    return passed, blockers


def _gate_pilot(pair: str, underlying: str, notional: object, exposure: object, daily_loss: object,
                cap_overrides: Mapping[str, Any] | None) -> tuple[list[str], list[dict[str, str]]]:
    passed: list[str] = []
    blockers: list[dict[str, str]] = []
    if cap_overrides:
        for name, cap in _HARD_CAPS:
            if name not in cap_overrides:
                continue
            requested = _money(cap_overrides.get(name))
            if requested is None or requested > cap:
                blockers.append(_block(
                    GATE_PILOT, "PILOT_LIMIT_OVERRIDE",
                    f"{name} cannot be raised above {dstr(cap)}"))
        extra = cap_overrides.get("allowed_underlyings")
        if isinstance(extra, (list, tuple, set, frozenset)):
            added = sorted({str(item) for item in extra} - ALLOWED_UNDERLYINGS)
            if added:
                blockers.append(_block(GATE_PILOT, "PILOT_LIMIT_OVERRIDE", "whitelist cannot add " + ",".join(added)))
    trade = _money(notional)
    if trade is None or trade <= 0:
        blockers.append(_block(GATE_PILOT, "PILOT_NOTIONAL_UNVERIFIED", f"{pair} {underlying}"))
    elif trade > MAX_NOTIONAL_PER_TRADE_USD:
        blockers.append(_block(GATE_PILOT, "PILOT_NOTIONAL_EXCEEDED", f"{dstr(trade)} > 50"))
    else:
        passed.append(f"notional {dstr(trade)} <= 50")
    book = _money(exposure)
    if book is None:
        blockers.append(_block(GATE_PILOT, "PILOT_EXPOSURE_UNVERIFIED", f"{pair} {underlying}"))
    elif book > MAX_TOTAL_PILOT_EXPOSURE_USD:
        blockers.append(_block(GATE_PILOT, "PILOT_EXPOSURE_EXCEEDED", f"{dstr(book)} > 100"))
    else:
        passed.append(f"exposure {dstr(book)} <= 100")
    loss = _money(daily_loss)
    if loss is None:
        blockers.append(_block(GATE_PILOT, "PILOT_DAILY_LOSS_UNVERIFIED", f"{pair} {underlying}"))
    elif loss > MAX_DAILY_LOSS_USD:
        blockers.append(_block(GATE_PILOT, "PILOT_DAILY_LOSS_EXCEEDED", f"{dstr(loss)} > 20"))
    else:
        passed.append(f"daily loss {dstr(loss)} <= 20")
    if underlying in ALLOWED_UNDERLYINGS:
        passed.append(f"underlying {underlying} allowed")
    else:
        blockers.append(_block(GATE_PILOT, "UNDERLYING_NOT_ALLOWED", underlying or "(empty)"))
    return passed, blockers


def evaluate(
        phase13: Mapping[str, Any] | None,
        phase15: Mapping[str, Any] | None,
        phase18: Mapping[str, Any] | None,
        phase19: Mapping[str, Any] | None,
        *,
        pair: str,
        underlying: str,
        notional_usd: object = None,
        total_exposure_usd: object = None,
        daily_loss_usd: object = None,
        cap_overrides: Mapping[str, Any] | None = None,
        reconciliation: Mapping[str, Any] | None = None,
        now_ms: int | None = None,
) -> dict[str, Any]:
    """Return a GO / NO_GO record. Missing snapshots are blockers, never an implicit pass.

    ``cap_overrides`` cannot loosen the built-in pilot caps. A larger requested cap is
    ``PILOT_LIMIT_OVERRIDE`` and the built-in ceiling is still what the proposal is judged against.
    This function does not assign ``ENABLE_LIVE_TRADING``.

    When ``reconciliation`` is present, its figures replace the exposure and daily-loss arguments.
    A stale, simulated, or incomplete snapshot does not supply a number, so Gate 5 stays unverified.
    """
    if ENABLE_LIVE_TRADING is not False:
        raise RuntimeError("ENABLE_LIVE_TRADING must stay false")
    venues = PAIR_VENUES.get(pair, ())
    view = None
    if reconciliation is not None:
        view = inspect_reconciliation(reconciliation, now_ms=now_ms, venues=venues)
        if view["apply_figures"]:
            total_exposure_usd = view["exposure"]
            daily_loss_usd = view["loss"]
        else:
            total_exposure_usd = None
            daily_loss_usd = None
    contract_ok, contract_bad = _gate_contract(phase13, pair, underlying)
    cost_ok, cost_bad = _gate_cost(phase15, pair, underlying)
    risk_ok, risk_bad = _gate_risk(phase18, venues, view)
    testnet_ok, testnet_bad = _gate_testnet(phase19, venues)
    if notional_usd is None and isinstance(phase15, Mapping):
        notional_usd = phase15.get("notional_usd")
    pilot_ok, pilot_bad = _gate_pilot(
        pair, underlying, notional_usd, total_exposure_usd, daily_loss_usd, cap_overrides)
    sections = {
        GATE_CONTRACT: (contract_ok, contract_bad),
        GATE_COST: (cost_ok, cost_bad),
        GATE_RISK: (risk_ok, risk_bad),
        GATE_TESTNET: (testnet_ok, testnet_bad),
        GATE_PILOT: (pilot_ok, pilot_bad),
    }
    gates = []
    blockers: list[dict[str, str]] = []
    for gate_id, title in _GATES:
        passed, failed = sections[gate_id]
        blockers.extend(failed)
        gates.append({
            "id": gate_id,
            "title": title,
            "status": "PASS" if not failed else "FAIL",
            "passed": passed,
            "blockers": failed,
        })
    decision = GO if not blockers else NO_GO
    observed = None if not isinstance(phase18, Mapping) else phase18.get("enable_live_trading")
    return {
        "schema": 1,
        "phase": 20,
        "read_only": True,
        "orders_sent": False,
        "mainnet": False,
        "live_switch_locked": True,
        "enable_live_trading": False,
        "observed_enable_live_trading": observed if isinstance(observed, bool) else None,
        "decision": decision,
        "target": {
            "pair": pair,
            "venues": list(venues),
            "underlying": underlying,
            "notional_usd": dstr(_money(notional_usd)) if _money(notional_usd) is not None else None,
            "total_exposure_usd": dstr(_money(total_exposure_usd)) if _money(total_exposure_usd) is not None else None,
            "daily_loss_usd": dstr(_money(daily_loss_usd)) if _money(daily_loss_usd) is not None else None,
        },
        "pilot_caps": {
            "max_notional_per_trade_usd": dstr(MAX_NOTIONAL_PER_TRADE_USD),
            "max_total_pilot_exposure_usd": dstr(MAX_TOTAL_PILOT_EXPOSURE_USD),
            "max_daily_loss_usd": dstr(MAX_DAILY_LOSS_USD),
            "allowed_underlyings": sorted(ALLOWED_UNDERLYINGS),
        },
        "gates": gates,
        "blockers": blockers,
        "reconciliation": {
            "present": reconciliation is not None,
            "applied": bool(view and view.get("apply_figures")),
            "fresh": bool(view and view.get("fresh")),
            "risk_posture": None if view is None else view.get("risk_posture"),
            "reason": "" if view is None else str(view.get("reason") or ""),
        },
    }


def render_text(report: Mapping[str, Any]) -> str:
    decision = "GO" if report.get("decision") == GO else "NO-GO"
    target = report.get("target") if isinstance(report.get("target"), Mapping) else {}
    recon = report.get("reconciliation") if isinstance(report.get("reconciliation"), Mapping) else {}
    lines = [
        "phase20 live readiness  decision={decision}  orders_sent=false  mainnet=false"
        "  live_switch_locked=true  observed_enable_live_trading={observed}".format(
            decision=decision,
            observed=str(report.get("observed_enable_live_trading")).lower()),
        "target: {pair} {underlying}  notional={notional}  exposure={exposure}  daily_loss={loss}".format(
            pair=target.get("pair"), underlying=target.get("underlying"),
            notional=target.get("notional_usd") or "(unverified)",
            exposure=target.get("total_exposure_usd") or "(unverified)",
            loss=target.get("daily_loss_usd") or "(unverified)"),
        "caps: notional<=50  exposure<=100  daily_loss<=20",
        "reconciliation: present={present}  fresh={fresh}  applied={applied}  posture={posture}".format(
            present=str(recon.get("present")).lower(), fresh=str(recon.get("fresh")).lower(),
            applied=str(recon.get("applied")).lower(), posture=recon.get("risk_posture") or "-"),
        "",
        f"{'gate':<32} {'status':<6} passed / blockers",
    ]
    gates = report.get("gates")
    if not isinstance(gates, list):
        raise TypeError("gates")
    for gate in gates:
        if not isinstance(gate, Mapping):
            raise TypeError("gate")
        blocked = gate.get("blockers") or []
        codes = ",".join(str(item.get("code")) for item in blocked if isinstance(item, Mapping)) or "-"
        passed = gate.get("passed") or []
        passed_text = "; ".join(str(item) for item in passed) if passed else "-"
        lines.append(f"{gate.get('id')} {gate.get('title')}")
        lines.append(f"  {str(gate.get('status')):<6} pass: {passed_text}")
        lines.append(f"         block: {codes}")
    lines.append("")
    lines.append("blockers:")
    blockers = report.get("blockers")
    if not isinstance(blockers, list) or not blockers:
        lines.append("  (none)")
    else:
        for item in blockers:
            if isinstance(item, Mapping):
                lines.append(f"  {item.get('code')}: {item.get('detail')}")
    return "\n".join(lines) + "\n"
