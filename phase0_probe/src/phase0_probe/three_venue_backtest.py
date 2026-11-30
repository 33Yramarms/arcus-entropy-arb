"""Sprint 3A — walk-forward funding-differential back-test for ANY two venues, reusing the validated PR #1.7 engine
(:mod:`phase0_probe.backtest`: ``decide`` / ``simulate`` / ``metrics`` / ``portfolio`` / ``grid`` / ``split_halves``)
unchanged. Decimal only, no float; READ-ONLY (no order or key-handling code).

Pair convention: ``rows = [(hour_ms, leg_a_rate, leg_b_rate)]`` aligned hourly payments (``funding.align_hourly``),
hourly fractions, positive => longs pay. ``simulate`` computes ``diff = leg_b − leg_a``: direction +1 = LONG leg A /
SHORT leg B (receives b − a), −1 = SHORT A / LONG B. All three venues pay funding every hour (Arcus docs, HL docs,
Lighter trading/funding.md + contract-specifications.md), so no interval rescaling is needed; Lighter's percent rate
is converted to a fraction in :func:`phase0_probe.lighter.funding_row_hourly`.

No look-ahead (structural, inherited): the decision for payment i only sees diff[0..i−1]; parameters for the
out-of-sample half are chosen on the in-sample half ONLY (:func:`walk_forward`), so OOS data never influences them.

Costs are PER SYMBOL (Arcus maker is 0 for equities but 1.5 bp for crypto; HL fees depend on dex), as a round-trip
fraction of per-leg notional (both legs, open + close), half charged at open and half at close (PR #1.7 rule).
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from phase0_probe.backtest import MARGIN_BUFFER, Params, RunResult, grid, metrics, portfolio, simulate, split_halves
from phase0_probe.dec import BPS, ZERO

Rows = list[tuple[int, Decimal, Decimal]]


def capital_per_notional(imf_a: Decimal, imf_b: Decimal, buffer: Decimal = MARGIN_BUFFER) -> Decimal:
    """Capital per $1 notional per leg = (IMF_a + IMF_b) × buffer (PR #1.7 rule generalised to any two venues)."""
    return (imf_a + imf_b) * buffer


def round_trip(fee_a: Decimal, fee_b: Decimal, slippage_bps: Decimal) -> Decimal:
    """2 × (fee leg A + fee leg B) + total round-trip slippage (bps -> fraction)."""
    return 2 * (fee_a + fee_b) + slippage_bps / BPS


def reversals(res: RunResult) -> int:
    """Position direction reversals: consecutive trades with opposite directions."""
    return sum(1 for a, b in zip(res.trades, res.trades[1:]) if a.direction != b.direction)


def extra_metrics(res: RunResult, rows: Rows) -> dict[str, Any]:
    held = sum(t.hours for t in res.trades)
    gross = sum((t.gross for t in res.trades), ZERO)
    n_tr = len(res.trades)
    diffs = [b - a for _, a, b in rows]
    mean_abs = abs(sum(diffs, ZERO) / Decimal(len(diffs))) if diffs else ZERO
    return {
        "reversals": reversals(res),
        # hours of in-position carry needed to pay one round trip at the realised carry rate (None if carry ≤ 0)
        "breakeven_h_in_position": (res.round_trip / (gross / Decimal(held))) if held and gross > ZERO and n_tr else None,
        # static view: round trip / |mean hourly differential| of the sample
        "breakeven_h_static": (res.round_trip / mean_abs) if mean_abs > ZERO else None,
    }


def run_params(data: dict[str, Rows], capital: dict[str, Decimal], p: Params, rt: dict[str, Decimal]
               ) -> dict[str, Any]:
    per: dict[str, dict[str, Any]] = {}
    for s, rows in data.items():
        if not rows:
            continue
        res = simulate(rows, p, rt[s])
        per[s] = metrics(res, capital[s]) | extra_metrics(res, rows) | {"round_trip_bps": rt[s] * BPS}
    pf = portfolio(per) if per else {}
    if per:
        pf["reversals"] = sum(m["reversals"] for m in per.values())
        be = sorted(m["breakeven_h_in_position"] for m in per.values() if m["breakeven_h_in_position"] is not None)
        pf["median_breakeven_h_in_position"] = be[len(be) // 2] if be else None
        st = sorted(m["breakeven_h_static"] for m in per.values() if m["breakeven_h_static"] is not None)
        pf["median_breakeven_h_static"] = st[len(st) // 2] if st else None
        pf["sample_hours_total"] = sum(m["sample_hours"] for m in per.values())
    return {"params": {"strategy": p.strategy, "k": p.k, "entry_apr": p.entry_apr, "exit_apr": p.exit_apr,
                       "label": p.label()}, "portfolio": pf, "per_symbol": per}


def best_of(data: dict[str, Rows], capital: dict[str, Decimal], params: list[Params], rt: dict[str, Decimal]
            ) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    for p in params:
        r = run_params(data, capital, p, rt)
        if not r["portfolio"]:
            continue
        key = r["portfolio"]["roe_annualized_pct_capital_always_allocated"]
        if best is None or key > best["portfolio"]["roe_annualized_pct_capital_always_allocated"]:
            best = r
    return best


def walk_forward(data: dict[str, Rows], capital: dict[str, Decimal], rt: dict[str, Decimal],
                 strategies: tuple[str, ...] = ("A", "B")) -> dict[str, Any]:
    """First half (chronological, per symbol): pick the portfolio-ROE-best parameter set; second half: run ONLY that
    set. Also reports the full-sample best (in-sample over everything, for reference only)."""
    params = [p for p in grid() if p.strategy in strategies]
    ins, oos = split_halves(data)
    is_best = best_of(ins, capital, params, rt)
    if is_best is None:
        return {"in_sample": None, "out_of_sample": None, "full_sample_best": None}
    pp = is_best["params"]
    chosen = Params(pp["strategy"], pp["k"], pp["entry_apr"], pp["exit_apr"])
    return {"in_sample": is_best, "out_of_sample": run_params(oos, capital, chosen, rt),
            "full_sample_best": best_of(data, capital, params, rt),
            "split": {s: {"in_sample_h": len(ins[s]), "out_of_sample_h": len(oos[s]),
                          "oos_first_hour_ms": oos[s][0][0] if oos[s] else None} for s in data}}
