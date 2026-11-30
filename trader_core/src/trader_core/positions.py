"""Position ledger (PURE, Decimal only, no I/O): per (venue, canonical symbol) signed base position built ONLY from
confirmed, de-duplicated fills handed over by the OMS (``OrderManager`` calls :meth:`PositionBook.apply_fill` once per
unique ``(venue, trade_id)``). Average-cost accounting:

* a fill that increases |position| moves the average entry price (cost basis);
* a fill that reduces |position| realises PnL = (exit − avg entry) × closed qty × sign; a fill that crosses zero
  closes the old position and opens the remainder at the fill price;
* fees (USD, positive = paid) are accumulated separately and never mixed into the price.

Exposure (for the RiskEngine ``PortfolioState``) is marked with caller-supplied marks (e.g. book mid / Q-depth fair):
``venue_gross_usd[v]`` = Σ |qty| × mark over the venue's symbols, ``net_unhedged_usd`` = Σ signed qty × mark over all
venues (a delta-neutral pair nets to ~0). Positions are rebuilt deterministically from the fills table on recovery
(``OrderManager.recover_from_store``), so this ledger holds no state that is not derivable from persisted fills.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Mapping

from trader_core.dec import ZERO, require_decimal
from trader_core.models import Side, VenueId
from trader_core.risk import PortfolioState


@dataclass(frozen=True)
class PositionView:
    venue: VenueId
    canonical_symbol: str
    qty: Decimal                 # signed base (long +)
    avg_entry: Decimal           # 0 when flat
    realized_pnl_usd: Decimal
    fees_usd: Decimal
    fills: int


class _Pos:
    __slots__ = ("qty", "avg", "realized", "fees", "fills")

    def __init__(self) -> None:
        self.qty, self.avg, self.realized, self.fees, self.fills = ZERO, ZERO, ZERO, ZERO, 0


class PositionBook:
    def __init__(self) -> None:
        self._p: dict[tuple[VenueId, str], _Pos] = {}

    # ------------------------------------------------------------------ mutation (OMS only)
    def apply_fill(self, venue: VenueId, symbol: str, side: Side, qty: Decimal, price: Decimal,
                   fee_usd: Decimal = ZERO) -> None:
        require_decimal("fill qty", qty, positive=True)
        require_decimal("fill price", price, positive=True)
        require_decimal("fill fee", fee_usd)
        p = self._p.setdefault((venue, symbol), _Pos())
        signed = qty * side.sign
        p.fees += fee_usd
        p.fills += 1
        if p.qty == ZERO or (p.qty > ZERO) == (signed > ZERO):          # open / increase
            new = p.qty + signed
            p.avg = (p.avg * abs(p.qty) + price * qty) / abs(new)
            p.qty = new
            return
        closed = min(abs(signed), abs(p.qty))                               # reduce (maybe cross zero)
        direction = Decimal(1) if p.qty > ZERO else Decimal(-1)
        p.realized += (price - p.avg) * closed * direction
        rest = abs(signed) - closed
        if rest > ZERO:                                                     # crossed zero: remainder opens
            p.qty, p.avg = rest * side.sign, price
        else:
            p.qty += signed
            if p.qty == ZERO:
                p.avg = ZERO

    # ------------------------------------------------------------------ reads
    def qty(self, venue: VenueId, symbol: str) -> Decimal:
        p = self._p.get((venue, symbol))
        return ZERO if p is None else p.qty

    def net_base(self, symbol: str) -> Decimal:
        """Signed base exposure of ``symbol`` summed over venues (0 = delta neutral in base units)."""
        return sum((p.qty for (v, s), p in self._p.items() if s == symbol), ZERO)

    def symbols(self) -> tuple[str, ...]:
        return tuple(sorted({s for (_v, s) in self._p}))

    def view(self, venue: VenueId, symbol: str) -> PositionView:
        p = self._p.get((venue, symbol)) or _Pos()
        return PositionView(venue, symbol, p.qty, p.avg, p.realized, p.fees, p.fills)

    def views(self) -> tuple[PositionView, ...]:
        return tuple(self.view(v, s) for (v, s) in sorted(self._p, key=lambda k: (k[1], k[0].value)))

    @property
    def realized_pnl_usd(self) -> Decimal:
        return sum((p.realized for p in self._p.values()), ZERO)

    @property
    def fees_usd(self) -> Decimal:
        return sum((p.fees for p in self._p.values()), ZERO)

    def unrealized_pnl_usd(self, marks: Mapping[tuple[VenueId, str], Decimal]) -> Decimal:
        out = ZERO
        for k, p in self._p.items():
            if p.qty != ZERO:
                m = marks.get(k)
                if m is None:
                    raise KeyError(f"no mark for {k[0].name} {k[1]}")
                out += (m - p.avg) * p.qty
        return out

    def exposures(self, marks: Mapping[tuple[VenueId, str], Decimal]) -> tuple[dict[VenueId, Decimal], Decimal]:
        gross: dict[VenueId, Decimal] = {}
        net = ZERO
        for (v, s), p in self._p.items():
            if p.qty == ZERO:
                continue
            m = marks.get((v, s))
            if m is None:
                raise KeyError(f"no mark for {v.name} {s}")
            gross[v] = gross.get(v, ZERO) + abs(p.qty) * m
            net += p.qty * m
        return gross, net

    def portfolio_state(self, marks: Mapping[tuple[VenueId, str], Decimal],
                        consecutive_losses: int = 0) -> PortfolioState:
        gross, net = self.exposures(marks)
        return PortfolioState(venue_gross_usd=MappingProxyType(gross), net_unhedged_usd=net,
                              consecutive_losses=consecutive_losses)


__all__ = ["PositionBook", "PositionView"]
