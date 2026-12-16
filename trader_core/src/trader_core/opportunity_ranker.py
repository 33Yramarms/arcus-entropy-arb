"""Phase 15 read-only opportunity filter. No network and no credentials.

Executable spread walks real depth for a target notional: buy the long venue's asks, then sell that
base size into the short venue's bids. ``net_spread_bps`` subtracts the taker fee to open and to
close both legs. Maker fees are reported beside that cost and are not substituted for it.

A missing fee stays unknown. It is never stored as zero. Lighter's raw fee strings are not converted:
their unit is not confirmed, and the account tier is not part of this scan. A published zero, such as
Arcus ``effectiveMakerFeePpm = 0``, is kept.

``WATCH_ONLY`` rows and mid-price gaps above the divergence threshold stay out of the actionable list.
The US session label is a risk note. It does not reject a row.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping

from trader_core.canonical_mapping import ELIGIBLE
from trader_core.dec import TWO, ZERO, D, dstr
from trader_core.evaluator import base_for_notional, vwap_for_base
from trader_core.models import OrderLevel
from trader_core.registry import oracle_deviation_bps
from trader_core.registry_sync import HL_BASE_MAKER_BPS, HL_BASE_TAKER_BPS, PPM_PER_BPS, hip3_fee_scale
from trader_core.universe_scanner import gross_spread_bps

ACTIONABLE = "ACTIONABLE"
FILTERED = "FILTERED"
US_REGULAR = "US_REGULAR"
US_EXTENDED_OR_CLOSED = "US_EXTENDED_OR_CLOSED"
CRYPTO_24_7 = "CRYPTO_24_7"
SESSION_UNKNOWN = "SESSION_UNKNOWN"

WATCH_ONLY_UNVERIFIED = "WATCH_ONLY_UNVERIFIED"
SUSPECTED_ASSET_MISMATCH = "SUSPECTED_ASSET_MISMATCH"
INSUFFICIENT_DEPTH = "INSUFFICIENT_DEPTH"
FEE_UNKNOWN = "FEE_UNKNOWN"
NET_SPREAD_BELOW_MIN = "NET_SPREAD_BELOW_MIN"
REJECT_REASONS = (
    WATCH_ONLY_UNVERIFIED, SUSPECTED_ASSET_MISMATCH, INSUFFICIENT_DEPTH, FEE_UNKNOWN, NET_SPREAD_BELOW_MIN,
)
TOP_N = 10
_EQUITY_CLASSES = frozenset({"equity", "index"})
_CRYPTO_CLASSES = frozenset({"crypto"})
_DAY_S = 86_400
_HOUR_S = 3_600

POLICY = (
    "Executable spread is the VWAP cross for the target notional: lift the long-venue asks, hit the short-venue bids.",
    "total_cost_bps is 2 * (long taker + short taker): the taker fee to open and to close both legs.",
    "maker_round_trip_bps uses the same 2x shape and is not the cost subtracted from a taking spread.",
    "A fee with no explicit published basis is null. It is not filled with zero.",
    "Lighter raw fee strings are not converted. The account tier is not known for this scan.",
    "Arcus fees are effectiveMakerFeePpm / effectiveTakerFeePpm divided by 100. A published 0 stays 0.",
    "Entropy fees are the documented 1.5 / 4.5 bps base times the HIP-3 deployer fee scale. A missing scale stays unknown.",
    "WATCH_ONLY pairs are not actionable. Mid divergence above the threshold is SUSPECTED_ASSET_MISMATCH.",
    "US_REGULAR is 09:30-16:00 America/New_York on weekdays. The label does not reject a row.",
)


@dataclass(frozen=True)
class FeeQuote:
    """One venue's published maker and taker rates. ``None`` means the rate was not published."""
    maker_bps: Decimal | None
    taker_bps: Decimal | None
    source: str

    @property
    def known(self) -> bool:
        return self.maker_bps is not None and self.taker_bps is not None


UNKNOWN_FEE = FeeQuote(None, None, "no explicit fee basis")
LIGHTER_FEE = FeeQuote(
    None, None,
    "Lighter fee strings are not converted; the account tier is not in this scan",
)


def _days_from_civil(year: int, month: int, day: int) -> int:
    """Unix day count. Howard Hinnant's civil calendar, integer arithmetic only."""
    year -= 1 if month <= 2 else 0
    era = (year if year >= 0 else year - 399) // 400
    yoe = year - era * 400
    doy = (153 * (month + (-3 if month > 2 else 9)) + 2) // 5 + day - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def _civil_from_days(days: int) -> tuple[int, int, int]:
    z = days + 719468
    era = (z if z >= 0 else z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    year = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    day = doy - (153 * mp + 2) // 5 + 1
    month = mp + 3 if mp < 10 else mp - 9
    if month <= 2:
        year += 1
    return year, month, day


def _weekday_monday0(days: int) -> int:
    """Monday is 0. 1970-01-01 was a Thursday."""
    return (days + 3) % 7


def _nth_sunday(year: int, month: int, n: int) -> int:
    first = _weekday_monday0(_days_from_civil(year, month, 1))
    return 1 + (6 - first) % 7 + (n - 1) * 7


def _us_dst(unix_seconds: int) -> bool:
    """US Eastern daylight time. Starts 07:00 UTC on the second Sunday of March, ends 06:00 UTC on the first Sunday of November."""
    year, _, _ = _civil_from_days(unix_seconds // _DAY_S)
    start = _days_from_civil(year, 3, _nth_sunday(year, 3, 2)) * _DAY_S + 7 * _HOUR_S
    end = _days_from_civil(year, 11, _nth_sunday(year, 11, 1)) * _DAY_S + 6 * _HOUR_S
    return start <= unix_seconds < end


def us_session(now_ms: int) -> str:
    """``US_REGULAR`` inside 09:30-16:00 America/New_York on weekdays, otherwise ``US_EXTENDED_OR_CLOSED``."""
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("now_ms must be a non-negative int")
    unix_seconds = now_ms // 1000
    offset = 4 * _HOUR_S if _us_dst(unix_seconds) else 5 * _HOUR_S
    local = unix_seconds - offset
    days, tod = divmod(local, _DAY_S)
    if _weekday_monday0(days) >= 5:
        return US_EXTENDED_OR_CLOSED
    minute = tod // 60
    if 9 * 60 + 30 <= minute < 16 * 60:
        return US_REGULAR
    return US_EXTENDED_OR_CLOSED


def session_for_class(asset_class: str | None, now_ms: int) -> str:
    """Session label for one listing. Unknown and non-equity classes are not guessed into a US session."""
    if asset_class in _CRYPTO_CLASSES:
        return CRYPTO_24_7
    if asset_class in _EQUITY_CLASSES:
        return us_session(now_ms)
    return SESSION_UNKNOWN


def pair_session(class_a: str | None, class_b: str | None, now_ms: int) -> str:
    kinds: set[str] = set()
    for asset_class in (class_a, class_b):
        if not asset_class or asset_class == "UNKNOWN":
            continue
        if asset_class in _CRYPTO_CLASSES:
            kinds.add("crypto")
        elif asset_class in _EQUITY_CLASSES:
            kinds.add("equity")
        else:
            kinds.add("other")
    if kinds == {"crypto"}:
        return CRYPTO_24_7
    if kinds == {"equity"}:
        return us_session(now_ms)
    return SESSION_UNKNOWN


def _ppm_to_bps(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return D(raw) / PPM_PER_BPS
    except (TypeError, ValueError):
        return None


def fees_from_arcus_markets(body: Any) -> dict[str, FeeQuote]:
    """Per-market Arcus rates from ``effectiveMakerFeePpm`` / ``effectiveTakerFeePpm``. Absent fields stay unknown."""
    if not isinstance(body, Mapping):
        return {}
    out: dict[str, FeeQuote] = {}
    for row in body.get("markets") or []:
        if not isinstance(row, Mapping):
            continue
        symbol = str(row.get("marketDisplayName") or "")
        if not symbol:
            continue
        maker, taker = _ppm_to_bps(row.get("effectiveMakerFeePpm")), _ppm_to_bps(row.get("effectiveTakerFeePpm"))
        out[symbol] = FeeQuote(maker, taker, "Arcus effectiveMakerFeePpm/effectiveTakerFeePpm")
    return out


def fees_from_entropy_meta(body: Any) -> dict[str, FeeQuote]:
    """Entropy rates from the documented 1.5/4.5 bps base and the coin's ``deployerFeeScale``. Missing scale stays unknown."""
    meta = body[0] if isinstance(body, list) and body and isinstance(body[0], Mapping) else None
    if meta is None:
        return {}
    out: dict[str, FeeQuote] = {}
    for row in meta.get("universe") or []:
        if not isinstance(row, Mapping):
            continue
        symbol = str(row.get("name") or "")
        if not symbol:
            continue
        scale_raw = row.get("deployerFeeScale")
        if scale_raw is None:
            out[symbol] = FeeQuote(None, None, "Entropy deployerFeeScale absent")
            continue
        try:
            scale = hip3_fee_scale(D(scale_raw), str(row.get("growthMode", "")).lower() == "enabled")
        except (TypeError, ValueError):
            out[symbol] = FeeQuote(None, None, "Entropy deployerFeeScale unusable")
            continue
        out[symbol] = FeeQuote(
            HL_BASE_MAKER_BPS * scale, HL_BASE_TAKER_BPS * scale,
            "HL base tier 1.5/4.5 bps * hip3 deployerFeeScale",
        )
    return out


def _price_size(raw_price: Any, raw_size: Any) -> OrderLevel | None:
    if raw_price is None or raw_size is None or isinstance(raw_price, bool) or isinstance(raw_size, bool):
        return None
    try:
        price, size = D(raw_price), D(raw_size)
    except (TypeError, ValueError):
        return None
    if price <= ZERO or size <= ZERO:
        return None
    return OrderLevel(price, size)


def _ordered(levels: list[OrderLevel], *, bids: bool) -> tuple[OrderLevel, ...]:
    return tuple(sorted(levels, key=lambda level: level.price, reverse=bids))


def _pair_levels(rows: Any, price_at: int | str, size_at: int | str) -> list[OrderLevel]:
    out: list[OrderLevel] = []
    if not isinstance(rows, list):
        return out
    for row in rows:
        if isinstance(row, (list, tuple)) and isinstance(price_at, int) and len(row) > max(price_at, size_at):
            level = _price_size(row[price_at], row[size_at])
        elif isinstance(row, Mapping) and isinstance(price_at, str):
            level = _price_size(row.get(price_at), row.get(size_at))
        else:
            level = None
        if level is not None:
            out.append(level)
    return out


def parse_depth(exchange: str, body: Any) -> tuple[tuple[OrderLevel, ...], tuple[OrderLevel, ...], str | None]:
    """Best-first bids and asks from one public book body."""
    if not isinstance(body, Mapping):
        return (), (), f"{exchange} book body is not an object"
    if exchange == "arcus":
        bids, asks = _pair_levels(body.get("bids"), 0, 1), _pair_levels(body.get("asks"), 0, 1)
    elif exchange == "entropy":
        levels = body.get("levels")
        if not isinstance(levels, list) or len(levels) != 2:
            return (), (), "l2Book levels missing"
        bids, asks = _pair_levels(levels[0], "px", "sz"), _pair_levels(levels[1], "px", "sz")
    elif exchange == "lighter":
        code = body.get("code")
        if isinstance(code, int) and not isinstance(code, bool) and code != 200:
            return (), (), f"orderBookOrders code {code}"
        bids = _pair_levels(body.get("bids"), "price", "remaining_base_amount")
        asks = _pair_levels(body.get("asks"), "price", "remaining_base_amount")
    else:
        return (), (), f"unknown exchange {exchange}"
    return _ordered(bids, bids=True), _ordered(asks, bids=False), None


def _mid(bids: tuple[OrderLevel, ...], asks: tuple[OrderLevel, ...]) -> Decimal | None:
    if not bids or not asks:
        return None
    return (bids[0].price + asks[0].price) / TWO


def _walk(buy_asks: tuple[OrderLevel, ...], sell_bids: tuple[OrderLevel, ...], notional: Decimal):
    """Buy ``notional`` of quote on the asks, then sell that base on the bids. ``None`` when either side is short."""
    if notional <= ZERO:
        raise ValueError("notional must be positive")
    bought = base_for_notional(buy_asks, notional)
    if bought is None:
        return None
    sold = vwap_for_base(sell_bids, bought.base_qty)
    if sold is None:
        return None
    return bought, sold


def _fee_text(fee: FeeQuote) -> dict[str, Any]:
    return {"maker_bps": dstr(fee.maker_bps), "taker_bps": dstr(fee.taker_bps), "source": fee.source}


def _round_trip(maker_or_taker_a: Decimal, maker_or_taker_b: Decimal) -> Decimal:
    return (maker_or_taker_a + maker_or_taker_b) * TWO


def rank_directions(*, directions: list[Mapping[str, Any]],
                    books: Mapping[tuple[str, str], tuple[tuple[OrderLevel, ...], tuple[OrderLevel, ...]]],
                    fees: Mapping[tuple[str, str], FeeQuote],
                    asset_classes: Mapping[tuple[str, str], str],
                    now_ms: int, notional: Decimal, max_divergence_bps: Decimal,
                    min_net_bps: Decimal) -> list[dict[str, Any]]:
    """One row per Phase 14 direction. Actionable rows have an empty reject list and net above the minimum."""
    if notional <= ZERO:
        raise ValueError("notional must be positive")
    if max_divergence_bps < ZERO:
        raise ValueError("max divergence must be >= 0")
    rows: list[dict[str, Any]] = []
    for direction in directions:
        long_key = (direction["long_exchange"], direction["long_symbol"])
        short_key = (direction["short_exchange"], direction["short_symbol"])
        long_book = books.get(long_key, ((), ()))
        short_book = books.get(short_key, ((), ()))
        long_fee = fees.get(long_key, LIGHTER_FEE if long_key[0] == "lighter" else UNKNOWN_FEE)
        short_fee = fees.get(short_key, LIGHTER_FEE if short_key[0] == "lighter" else UNKNOWN_FEE)
        reasons: list[str] = []
        if direction.get("eligibility") != ELIGIBLE:
            reasons.append(WATCH_ONLY_UNVERIFIED)
        long_mid, short_mid = _mid(*long_book), _mid(*short_book)
        divergence = None
        if long_mid is not None and short_mid is not None and long_mid > ZERO and short_mid > ZERO:
            divergence = oracle_deviation_bps(long_mid, short_mid)
            if divergence > max_divergence_bps:
                reasons.append(SUSPECTED_ASSET_MISMATCH)
        walked = None
        long_crossed = bool(long_book[0] and long_book[1] and long_book[0][0].price >= long_book[1][0].price)
        short_crossed = bool(short_book[0] and short_book[1] and short_book[0][0].price >= short_book[1][0].price)
        if not long_crossed and not short_crossed:
            walked = _walk(long_book[1], short_book[0], notional)
        if walked is None:
            reasons.append(INSUFFICIENT_DEPTH)
        if not long_fee.known or not short_fee.known:
            reasons.append(FEE_UNKNOWN)
        exec_bps = cost = maker_cost = net = None
        buy_vwap = sell_vwap = base_qty = None
        if walked is not None:
            bought, sold = walked
            exec_bps = D(gross_spread_bps(bought.vwap, sold.vwap))
            buy_vwap, sell_vwap, base_qty = bought.vwap, sold.vwap, bought.base_qty
        if (long_fee.known and short_fee.known and long_fee.taker_bps is not None
                and short_fee.taker_bps is not None and long_fee.maker_bps is not None
                and short_fee.maker_bps is not None):
            cost = _round_trip(long_fee.taker_bps, short_fee.taker_bps)
            maker_cost = _round_trip(long_fee.maker_bps, short_fee.maker_bps)
        if exec_bps is not None and cost is not None:
            net = exec_bps - cost
            if net <= min_net_bps:
                reasons.append(NET_SPREAD_BELOW_MIN)
        status = ACTIONABLE if not reasons else FILTERED
        rows.append({
            "pair": direction["pair"],
            "underlying": direction["underlying"],
            "eligibility": direction.get("eligibility"),
            "direction": direction["direction"],
            "session": pair_session(asset_classes.get(long_key), asset_classes.get(short_key), now_ms),
            "exec_spread_bps": dstr(exec_bps),
            "total_cost_bps": dstr(cost),
            "maker_round_trip_bps": dstr(maker_cost) if long_fee.known and short_fee.known else None,
            "net_spread_bps": dstr(net),
            "price_divergence_bps": dstr(divergence),
            "buy_vwap": dstr(buy_vwap),
            "sell_vwap": dstr(sell_vwap),
            "base_qty": dstr(base_qty),
            "status": status,
            "reject_reasons": reasons,
            "long_exchange": long_key[0],
            "long_symbol": long_key[1],
            "short_exchange": short_key[0],
            "short_symbol": short_key[1],
            "fees": {"long": _fee_text(long_fee), "short": _fee_text(short_fee)},
        })
    return rows


def top_candidates(rows: list[Mapping[str, Any]], n: int = TOP_N) -> list[dict[str, Any]]:
    """Actionable rows first, then the highest net, then the highest executable spread."""
    def key(row: Mapping[str, Any]) -> tuple:
        net = row.get("net_spread_bps")
        exe = row.get("exec_spread_bps")
        return (
            0 if row.get("status") == ACTIONABLE else 1,
            net is None,
            -(D(net) if net is not None else ZERO),
            exe is None,
            -(D(exe) if exe is not None else ZERO),
            str(row.get("underlying") or ""),
            str(row.get("direction") or ""),
        )
    return [dict(row) for row in sorted(rows, key=key)[:n]]


def funnel(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    counts = {reason: 0 for reason in REJECT_REASONS}
    actionable = 0
    for row in rows:
        if row.get("status") == ACTIONABLE:
            actionable += 1
        for reason in row.get("reject_reasons") or []:
            counts[reason] = counts.get(reason, 0) + 1
    return {
        "candidates": len(rows),
        "actionable": actionable,
        "filtered": len(rows) - actionable,
        "reject_reason_counts": counts,
    }


def build_opportunity_report(*, directions: list[Mapping[str, Any]],
                             books: Mapping[tuple[str, str], tuple[tuple[OrderLevel, ...], tuple[OrderLevel, ...]]],
                             fees: Mapping[tuple[str, str], FeeQuote],
                             asset_classes: Mapping[tuple[str, str], str],
                             now_ms: int, fetched_at_utc: str, notional: Decimal,
                             max_divergence_bps: Decimal, min_net_bps: Decimal) -> dict[str, Any]:
    ranked = rank_directions(
        directions=directions, books=books, fees=fees, asset_classes=asset_classes, now_ms=now_ms,
        notional=notional, max_divergence_bps=max_divergence_bps, min_net_bps=min_net_bps)
    return {
        "schema": 1,
        "phase": 15,
        "read_only": True,
        "fetched_at_utc": fetched_at_utc,
        "notional_usd": dstr(notional),
        "max_price_divergence_bps": dstr(max_divergence_bps),
        "min_net_bps": dstr(min_net_bps),
        "policy": list(POLICY),
        "funnel": funnel(ranked),
        "top_candidates": top_candidates(ranked),
        "opportunities": ranked,
    }


def render_text(report: Mapping[str, Any]) -> str:
    stats = report["funnel"]
    counts = stats["reject_reason_counts"]
    lines = [
        f"phase15 opportunity rank  notional_usd={report['notional_usd']}"
        f"  max_price_divergence_bps={report['max_price_divergence_bps']}"
        f"  min_net_bps={report['min_net_bps']}",
        f"funnel: candidates={stats['candidates']} actionable={stats['actionable']} filtered={stats['filtered']}",
        "reject reasons: " + " ".join(f"{reason}={counts.get(reason, 0)}" for reason in REJECT_REASONS),
        "top 10 candidates:",
        f"{'pair':<16} {'underlying':<12} {'direction':<28} {'session':<22}"
        f" {'exec_spread_bps':>16} {'total_cost_bps':>14} {'net_spread_bps':>16} {'status':<12} reject_reasons",
    ]
    top = report["top_candidates"]
    if not top:
        lines.append("(none)")
    for row in top:
        reasons = ",".join(row["reject_reasons"]) if row["reject_reasons"] else "-"
        lines.append(
            f"{row['pair']:<16} {row['underlying']:<12} {row['direction']:<28} {row['session']:<22}"
            f" {str(row['exec_spread_bps']):>16} {str(row['total_cost_bps']):>14}"
            f" {str(row['net_spread_bps']):>16} {row['status']:<12} {reasons}")
    return "\n".join(lines) + "\n"
