"""Arcus x Entropy small-capital pilot policy. No network and no credentials.

Hard caps are constants: one order's notional is at most 50 USD (default 25), one cycle,
and the only symbol is MU. A live order also needs both command flags, the process
environment value ``ENABLE_LIVE_TRADING=true``, and a fresh Phase 20 admission whose only
allowed blocker is the manual switch.
"""
from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any, Mapping

from trader_core.dec import D, ZERO, dstr, floor_to_step
from trader_core.hl_format import HlFormatError, conservative_price_rounding, format_price, format_size, to_wire

Q_USD_DEFAULT = Decimal(25)
Q_USD_MAX = Decimal(50)
MAX_CYCLES_DEFAULT = 1
MAX_CYCLES_MAX = 1
ALLOWED_SYMBOLS = frozenset({"MU"})
PAIR = "arcus_entropy"
RESTING_MS = 600_000
MANUAL_SWITCH = "LIVE_TRADING_DISABLED"
LIVE_ENV_VALUE = "true"
LONG_ARCUS = "long_arcus_short_entropy"
SHORT_ARCUS = "short_arcus_long_entropy"
_DIRECTIONS = frozenset({LONG_ARCUS, SHORT_ARCUS})
_BUILDER_BASE = 100_000
_BUILDER_STRIDE = 10_000
CREDENTIAL_NAMES = (
    "ARCUS_MAINNET_SK",
    "ARCUS_MAINNET_API_KEY",
    "ARCUS_MAINNET_ADDRESS",
    "ARCUS_MAINNET_ACCOUNT_INDEX",
    "HL_MAINNET_AGENT_SK",
    "HL_MAINNET_ACCOUNT_ADDRESS",
)


class PilotRefused(Exception):
    """The pilot must not continue. The message is safe to print."""


def parse_limits(symbol: str, q_usd: object, max_cycles: object) -> tuple[str, Decimal, int]:
    """Refuse a symbol, notional, or cycle count outside the hard caps."""
    if not isinstance(symbol, str):
        raise PilotRefused("symbol is not text")
    sym = symbol.strip().upper()
    if sym not in ALLOWED_SYMBOLS:
        raise PilotRefused(f"symbol {sym or '(empty)'} is outside the pilot whitelist")
    if isinstance(max_cycles, bool) or not isinstance(max_cycles, int) or not 1 <= max_cycles <= MAX_CYCLES_MAX:
        raise PilotRefused(f"max-cycles must be an int from 1 to {MAX_CYCLES_MAX}")
    try:
        notional = D(q_usd)
    except (TypeError, ValueError):
        raise PilotRefused("q-usd is not a decimal") from None
    if notional <= ZERO or notional > Q_USD_MAX:
        raise PilotRefused(f"q-usd must be > 0 and <= {dstr(Q_USD_MAX)}")
    return sym, notional, max_cycles


def pilot_mode(*, live: bool, understand: bool, dry_run: bool, enable_env: object) -> str:
    """``DRY_RUN`` unless every live lock is present. A partial live request is a refusal."""
    if dry_run and (live or understand):
        raise PilotRefused("dry-run cannot be combined with a live flag")
    if dry_run or not (live or understand):
        return "DRY_RUN"
    if live and understand and enable_env == LIVE_ENV_VALUE:
        return "LIVE"
    raise PilotRefused(
        "live order requires --live, --i-understand-mainnet-live, and ENABLE_LIVE_TRADING=true")


def credential_states(environ: Mapping[str, str]) -> list[tuple[str, str]]:
    """``SET`` or ``MISSING`` for each required name. Values are not returned."""
    rows: list[tuple[str, str]] = []
    for name in CREDENTIAL_NAMES:
        value = environ.get(name)
        rows.append((name, "SET" if isinstance(value, str) and bool(value.strip()) else "MISSING"))
    return rows


def missing_credentials(environ: Mapping[str, str]) -> list[str]:
    return [name for name, state in credential_states(environ) if state == "MISSING"]


def actionable_direction(phase15: Mapping[str, Any] | None, underlying: str) -> str | None:
    """The actionable Arcus x Entropy direction for this underlying, if the snapshot has one."""
    if not isinstance(phase15, Mapping):
        return None
    rows = phase15.get("opportunities")
    if not isinstance(rows, list):
        return None
    found: str | None = None
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if row.get("pair") != PAIR or row.get("underlying") != underlying or row.get("status") != "ACTIONABLE":
            continue
        direction = row.get("direction")
        if direction not in _DIRECTIONS:
            continue
        if found is not None and found != direction:
            return None
        found = str(direction)
    return found


def admission_blockers(report: Mapping[str, Any]) -> list[str]:
    """Blockers that still forbid a live order after the manual switch is set aside.

    Gate 1, 2, 4 and 5 must be clear. Gate 3 may contain only ``LIVE_TRADING_DISABLED``.
    A reconciliation that is not fresh still blocks.
    """
    raw = report.get("blockers")
    codes: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, Mapping):
                codes.append("ADMISSION_MALFORMED")
                continue
            code = str(item.get("code") or "")
            if code and code != MANUAL_SWITCH:
                codes.append(code)
    else:
        codes.append("ADMISSION_MALFORMED")
    recon = report.get("reconciliation")
    fresh = isinstance(recon, Mapping) and recon.get("fresh") is True
    if not fresh and "RECONCILIATION_STALE" not in codes and "RECONCILIATION_UNVERIFIED" not in codes:
        codes.append("RECONCILIATION_NOT_FRESH")
    return codes


def _positive(value: object, label: str) -> Decimal:
    try:
        number = D(value)
    except (TypeError, ValueError):
        raise PilotRefused(f"{label} is not a decimal") from None
    if number <= ZERO:
        raise PilotRefused(f"{label} is not positive")
    return number


def _nonneg(value: object, label: str) -> Decimal:
    try:
        number = D(value)
    except (TypeError, ValueError):
        raise PilotRefused(f"{label} is not a decimal") from None
    if number < ZERO:
        raise PilotRefused(f"{label} is negative")
    return number


def parse_arcus_market(body: Any, native: str) -> dict[str, Any]:
    """Tick, lot, and market id for one Arcus market. A missing field is a refusal, not a zero."""
    if isinstance(body, Mapping) and isinstance(body.get("markets"), list):
        rows = body["markets"]
    elif isinstance(body, list):
        rows = body
    elif isinstance(body, Mapping) and body.get("marketDisplayName") == native:
        rows = [body]
    else:
        raise PilotRefused("arcus market list is missing")
    match = next((row for row in rows if isinstance(row, Mapping) and row.get("marketDisplayName") == native), None)
    if not isinstance(match, Mapping):
        raise PilotRefused(f"arcus market {native} was not in the market list")
    status = str(match.get("status") or "")
    if status not in ("ONLINE", "POST_ONLY"):
        raise PilotRefused(f"arcus market status {status or 'missing'}")
    market_id = match.get("marketId")
    if isinstance(market_id, bool) or not isinstance(market_id, int):
        raise PilotRefused("arcus marketId is missing")
    tiers: list[dict[str, Any]] = []
    raw_tiers = match.get("tickTiers")
    if isinstance(raw_tiers, list):
        for tier in raw_tiers:
            if not isinstance(tier, Mapping) or "tick" not in tier:
                raise PilotRefused("arcus tick tier is incomplete")
            up = tier.get("upToPrice")
            tiers.append({
                "tick": _positive(tier.get("tick"), "tick"),
                "up_to": None if up in (None, "") else _positive(up, "upToPrice"),
            })
    return {
        "native": native,
        "status": status,
        "tick": _positive(match.get("tickSize"), "tickSize"),
        "lot": _positive(match.get("stepSize"), "stepSize"),
        "market_id": market_id,
        "min_notional": _nonneg(match.get("minOrderNotional"), "minOrderNotional"),
        "min_size": _nonneg(match.get("minOrderSize"), "minOrderSize"),
        "tiers": tiers,
    }


def _tier_tick(tiers: list[dict[str, Any]], price: Decimal, fallback: Decimal) -> Decimal:
    chosen = fallback
    for tier in tiers:
        chosen = tier["tick"]
        up_to = tier.get("up_to")
        if up_to is None or price < up_to:
            return chosen
    return chosen


def _on_grid(price: Decimal, tick: Decimal, *, buy: bool) -> Decimal:
    rounding = ROUND_DOWN if buy else ROUND_UP
    stepped = price.quantize(tick, rounding=rounding)
    if stepped <= ZERO:
        raise PilotRefused("arcus price rounds to zero")
    return stepped


def entropy_asset_map(dexs: Any, meta_body: Any) -> dict[str, int]:
    """HIP-3 asset ids: ``100000 + dex_index * 10000 + universe index``. Missing io is a refusal."""
    if not isinstance(dexs, list):
        raise PilotRefused("perpDexs body is not a list")
    dex_index = next(
        (index for index, item in enumerate(dexs) if isinstance(item, Mapping) and item.get("name") == "io"),
        None)
    if dex_index is None:
        raise PilotRefused("perpDexs has no io book")
    meta: Any = meta_body
    if isinstance(meta_body, list) and meta_body and isinstance(meta_body[0], Mapping):
        meta = meta_body[0]
    universe = meta.get("universe") if isinstance(meta, Mapping) else None
    if not isinstance(universe, list):
        raise PilotRefused("io meta has no universe")
    found: dict[str, int] = {}
    for index, row in enumerate(universe):
        if not isinstance(row, Mapping) or not isinstance(row.get("name"), str) or not row["name"]:
            continue
        found[str(row["name"])] = _BUILDER_BASE + dex_index * _BUILDER_STRIDE + index
    if not found:
        raise PilotRefused("io universe is empty")
    return found


def resolve_entropy_asset(dexs: Any, meta_body: Any, symbol: str) -> dict[str, Any]:
    """Coin name, size decimals, and asset id for ``symbol`` on dex ``io``."""
    mapping = entropy_asset_map(dexs, meta_body)
    meta: Any = meta_body
    if isinstance(meta_body, list) and meta_body and isinstance(meta_body[0], Mapping):
        meta = meta_body[0]
    universe = meta.get("universe") if isinstance(meta, Mapping) else None
    if not isinstance(universe, list):
        raise PilotRefused("io meta has no universe")
    chosen: tuple[str, int] | None = None
    for row in universe:
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("name") or "")
        sz = row.get("szDecimals")
        if name == "io:" + symbol and isinstance(sz, int) and not isinstance(sz, bool) and sz >= 0:
            chosen = (name, sz)
            break
        if name == symbol and chosen is None and isinstance(sz, int) and not isinstance(sz, bool) and sz >= 0:
            chosen = (name, sz)
    if chosen is None or chosen[0] not in mapping:
        raise PilotRefused(f"io universe has no {symbol}")
    return {"coin": chosen[0], "sz_decimals": chosen[1], "asset": mapping[chosen[0]]}


def _blank_plan(symbol: str, q_usd: Decimal, direction: str | None, reason: str) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "direction": direction or "",
        "q_usd": dstr(q_usd),
        "sendable": False,
        "reason": reason,
        "arcus_side": "",
        "arcus_price": "",
        "arcus_qty": "",
        "entropy_side": "",
        "entropy_price": "",
        "entropy_qty": "",
        "entropy_coin": "",
        "entropy_asset": None,
        "notional_arcus": "",
        "notional_entropy": "",
    }


def build_plan(
        *,
        symbol: str,
        q_usd: Decimal,
        direction: str | None,
        arcus_bid: Decimal,
        arcus_ask: Decimal,
        arcus_spec: Mapping[str, Any],
        entropy_bid: Decimal,
        entropy_ask: Decimal,
        sz_decimals: int,
        coin: str,
        asset: int,
) -> dict[str, Any]:
    """Post-only prices and a shared base quantity. Neither leg's notional may exceed ``q_usd``."""
    if direction not in _DIRECTIONS:
        return _blank_plan(symbol, q_usd, direction, "no actionable direction")
    if arcus_bid <= ZERO or arcus_ask <= ZERO or arcus_bid >= arcus_ask:
        return _blank_plan(symbol, q_usd, direction, "arcus book is not usable")
    if entropy_bid <= ZERO or entropy_ask <= ZERO or entropy_bid >= entropy_ask:
        return _blank_plan(symbol, q_usd, direction, "entropy book is not usable")
    if not isinstance(sz_decimals, int) or isinstance(sz_decimals, bool) or sz_decimals < 0:
        return _blank_plan(symbol, q_usd, direction, "szDecimals is missing")
    tick = arcus_spec.get("tick")
    lot = arcus_spec.get("lot")
    if not isinstance(tick, Decimal) or not isinstance(lot, Decimal) or tick <= ZERO or lot <= ZERO:
        return _blank_plan(symbol, q_usd, direction, "arcus tick or lot is missing")
    tiers = arcus_spec.get("tiers")
    tier_rows = tiers if isinstance(tiers, list) else []
    arcus_buy = direction == LONG_ARCUS
    raw_arcus = arcus_bid if arcus_buy else arcus_ask
    raw_entropy = entropy_ask if arcus_buy else entropy_bid
    try:
        grid = _tier_tick(tier_rows, raw_arcus, tick)
        arcus_px = _on_grid(raw_arcus, grid, buy=arcus_buy)
        grid_at_px = _tier_tick(tier_rows, arcus_px, tick)
        if grid_at_px != grid:
            arcus_px = _on_grid(arcus_px, grid_at_px, buy=arcus_buy)
        entropy_px = format_price(
            raw_entropy, sz_decimals, rounding=conservative_price_rounding(not arcus_buy))
    except (HlFormatError, PilotRefused):
        return _blank_plan(symbol, q_usd, direction, "price is not on the venue grid")
    if arcus_buy and not (arcus_px <= arcus_bid and arcus_px < arcus_ask):
        return _blank_plan(symbol, q_usd, direction, "arcus price would cross")
    if not arcus_buy and not (arcus_px >= arcus_ask and arcus_px > arcus_bid):
        return _blank_plan(symbol, q_usd, direction, "arcus price would cross")
    entropy_buy = not arcus_buy
    if entropy_buy and not (entropy_px <= entropy_bid and entropy_px < entropy_ask):
        return _blank_plan(symbol, q_usd, direction, "entropy price would cross")
    if not entropy_buy and not (entropy_px >= entropy_ask and entropy_px > entropy_bid):
        return _blank_plan(symbol, q_usd, direction, "entropy price would cross")
    limit_px = arcus_px if arcus_px >= entropy_px else entropy_px
    qty = floor_to_step(q_usd / limit_px, lot)
    try:
        entropy_qty = format_size(qty, sz_decimals) if qty > ZERO else ZERO
    except HlFormatError:
        entropy_qty = ZERO
    if entropy_qty > ZERO:
        qty = floor_to_step(entropy_qty, lot)
        try:
            entropy_qty = format_size(qty, sz_decimals)
        except HlFormatError:
            entropy_qty = ZERO
    if qty <= ZERO or entropy_qty != qty:
        return _blank_plan(symbol, q_usd, direction, "quantity is below one lot")
    notional_arcus = qty * arcus_px
    notional_entropy = qty * entropy_px
    if notional_arcus > q_usd or notional_entropy > q_usd or notional_arcus > Q_USD_MAX or notional_entropy > Q_USD_MAX:
        return _blank_plan(symbol, q_usd, direction, "leg notional is above the cap")
    min_size = arcus_spec.get("min_size")
    min_notional = arcus_spec.get("min_notional")
    if isinstance(min_size, Decimal) and qty < min_size:
        return _blank_plan(symbol, q_usd, direction, "quantity is below the arcus minimum")
    if isinstance(min_notional, Decimal) and min_notional > ZERO and (
            notional_arcus < min_notional or notional_entropy < min_notional):
        return _blank_plan(symbol, q_usd, direction, "notional is below the arcus minimum")
    return {
        "symbol": symbol,
        "direction": direction,
        "q_usd": dstr(q_usd),
        "sendable": True,
        "reason": "",
        "arcus_side": "BUY" if arcus_buy else "SELL",
        "arcus_price": dstr(arcus_px),
        "arcus_qty": dstr(qty),
        "entropy_side": "SELL" if arcus_buy else "BUY",
        "entropy_price": to_wire(entropy_px),
        "entropy_qty": to_wire(entropy_qty),
        "entropy_coin": coin,
        "entropy_asset": asset,
        "notional_arcus": dstr(notional_arcus),
        "notional_entropy": dstr(notional_entropy),
        "arcus_tick": dstr(_tier_tick(tier_rows, arcus_px, tick)),
        "arcus_lot": dstr(lot),
        "arcus_market_id": arcus_spec.get("market_id"),
        "arcus_native": arcus_spec.get("native") or "",
    }


def render_plan(plan: Mapping[str, Any]) -> str:
    sendable = "true" if plan.get("sendable") else "false"
    lines = [
        "plan: symbol={symbol} direction={direction} q_usd={q_usd} sendable={sendable}".format(
            symbol=plan.get("symbol") or "-",
            direction=plan.get("direction") or "-",
            q_usd=plan.get("q_usd") or "-",
            sendable=sendable),
        "  arcus {side} post-only px={px} qty={qty} notional={notional}".format(
            side=plan.get("arcus_side") or "-",
            px=plan.get("arcus_price") or "-",
            qty=plan.get("arcus_qty") or "-",
            notional=plan.get("notional_arcus") or "-"),
        "  entropy {side} post-only coin={coin} asset={asset} px={px} qty={qty} notional={notional}".format(
            side=plan.get("entropy_side") or "-",
            coin=plan.get("entropy_coin") or "-",
            asset=plan.get("entropy_asset") if plan.get("entropy_asset") is not None else "-",
            px=plan.get("entropy_price") or "-",
            qty=plan.get("entropy_qty") or "-",
            notional=plan.get("notional_entropy") or "-"),
        "  reason={reason}".format(reason=plan.get("reason") or "-"),
    ]
    return "\n".join(lines)


def _oid(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def entropy_cancel_targets(rows: Any, coin_to_asset: Mapping[str, int]) -> tuple[list[dict[str, int]], int]:
    """Asset/oid pairs for an io cancel. An unmapped row is counted and not guessed."""
    if not isinstance(rows, list):
        raise PilotRefused("open orders body is not a list")
    targets: list[dict[str, int]] = []
    skipped = 0
    for row in rows:
        if not isinstance(row, Mapping):
            skipped += 1
            continue
        asset = coin_to_asset.get(str(row.get("coin") or ""))
        oid = _oid(row.get("oid"))
        if asset is None or oid is None:
            skipped += 1
            continue
        targets.append({"a": asset, "o": oid})
    return targets, skipped


def order_status_counts(data: Mapping[str, Any]) -> dict[str, int]:
    response = data.get("response")
    payload = response.get("data") if isinstance(response, Mapping) else None
    statuses = payload.get("statuses") if isinstance(payload, Mapping) else None
    resting = filled = errors = 0
    if not isinstance(statuses, list):
        return {"resting": 0, "filled": 0, "errors": 1}
    for item in statuses:
        if not isinstance(item, Mapping):
            errors += 1
        elif "resting" in item:
            resting += 1
        elif "filled" in item:
            filled += 1
        else:
            errors += 1
    return {"resting": resting, "filled": filled, "errors": errors}


def arcus_residual_rows(body: Any) -> tuple[list[dict[str, str]], str | None]:
    if not isinstance(body, Mapping) or not isinstance(body.get("positions"), Mapping):
        return [], "positions unverified"
    positions = body["positions"]
    total = body.get("total")
    if isinstance(total, bool) or (isinstance(total, int) and total != len(positions)):
        return [], "positions unverified"
    rows: list[dict[str, str]] = []
    for row in positions.values():
        if not isinstance(row, Mapping) or "size" not in row:
            return [], "positions unverified"
        symbol = str(row.get("marketDisplayName") or "")
        if not symbol:
            return [], "positions unverified"
        try:
            qty = D(str(row["size"]))
        except (TypeError, ValueError):
            return [], "positions unverified"
        if qty != ZERO:
            rows.append({"venue": "arcus", "symbol": symbol, "qty": dstr(qty) or "0"})
    return rows, None


def entropy_residual_rows(body: Any) -> tuple[list[dict[str, str]], str | None]:
    if not isinstance(body, Mapping) or not isinstance(body.get("assetPositions"), list):
        return [], "positions unverified"
    rows: list[dict[str, str]] = []
    for item in body["assetPositions"]:
        pos = item.get("position") if isinstance(item, Mapping) else None
        if not isinstance(pos, Mapping) or "szi" not in pos or "coin" not in pos:
            return [], "positions unverified"
        try:
            qty = D(str(pos["szi"]))
        except (TypeError, ValueError):
            return [], "positions unverified"
        if qty != ZERO:
            rows.append({"venue": "entropy", "symbol": str(pos["coin"]), "qty": dstr(qty) or "0"})
    return rows, None


def render_residuals(
        arcus_rows: list[dict[str, str]],
        arcus_problem: str | None,
        entropy_rows: list[dict[str, str]],
        entropy_problem: str | None,
) -> str:
    lines = ["residual:"]
    if arcus_problem:
        lines.append(f"  arcus {arcus_problem}")
    if entropy_problem:
        lines.append(f"  entropy {entropy_problem}")
    if arcus_problem or entropy_problem:
        lines.append("  manual close: unverified book, do not assume flat")
        return "\n".join(lines)
    rows = list(arcus_rows) + list(entropy_rows)
    if not rows:
        lines.append("  flat")
        return "\n".join(lines)
    lines.append("  manual close required")
    for row in rows:
        lines.append(f"  {row['venue']} {row['symbol']} qty={row['qty']}")
    return "\n".join(lines)


def shutdown_report(
        arcus: Mapping[str, Any],
        entropy: Mapping[str, Any],
        arcus_body: Any,
        entropy_body: Any,
) -> tuple[int, str]:
    """Exit 2 when a cancel failed, the book was truncated, or a residual quantity remains."""
    a_rows, a_problem = arcus_residual_rows(arcus_body)
    e_rows, e_problem = entropy_residual_rows(entropy_body)
    lines = [
        "arcus cancelled={cancelled} failed={failed} truncated={truncated}".format(
            cancelled=arcus.get("cancelled"), failed=arcus.get("failed"),
            truncated=str(bool(arcus.get("truncated"))).lower()),
        "entropy cancelled={cancelled} failed={failed}".format(
            cancelled=entropy.get("cancelled"), failed=entropy.get("failed")),
        render_residuals(a_rows, a_problem, e_rows, e_problem),
    ]
    bad = bool(arcus.get("failed") or entropy.get("failed") or arcus.get("truncated")
               or a_problem or e_problem or a_rows or e_rows)
    return (2 if bad else 0), "\n".join(lines)


def stop_text(*, placed: bool) -> str:
    if placed:
        return "stop: new opens halted; bilateral cancel requested"
    return "stop: new opens halted; no order was sent; residual exposure from this process: none"


def render_emergency(*, execute: bool) -> str:
    mode = "EXECUTE" if execute else "DRY_RUN"
    lines = [
        f"phase21 emergency cancel  mode={mode}  orders_sent=false",
        "venues: arcus, entropy dex=io",
    ]
    if not execute:
        lines.append("cancel: not sent")
        lines.append("positions: not queried")
    return "\n".join(lines)


__all__ = [
    "ALLOWED_SYMBOLS", "CREDENTIAL_NAMES", "LONG_ARCUS", "MANUAL_SWITCH", "MAX_CYCLES_DEFAULT",
    "MAX_CYCLES_MAX", "PAIR", "Q_USD_DEFAULT", "Q_USD_MAX", "RESTING_MS", "SHORT_ARCUS",
    "PilotRefused", "actionable_direction", "admission_blockers", "arcus_residual_rows",
    "build_plan", "credential_states", "entropy_asset_map", "entropy_cancel_targets",
    "entropy_residual_rows", "missing_credentials", "order_status_counts", "parse_arcus_market",
    "parse_limits", "pilot_mode", "render_emergency", "render_plan", "render_residuals",
    "resolve_entropy_asset", "shutdown_report", "stop_text",
]
