from __future__ import annotations

import asyncio

from paper_harness import A, Rig
from trader_core import live_testnet as lt
from trader_core.coordinator import CoordinatorConfig, GroupStatus
from trader_core.models import PAIR_ARCUS_LIGHTER
from trader_core.oms import LegRole, OrderStatus, TimeInForce


def test_soft_close_zero_fill_cancel_reverts_to_open() -> None:
    r = Rig(cfg=CoordinatorConfig(close_mode="maker_first", maker_timeout_ms=5_000))
    opp = r.opp("BTC", PAIR_ARCUS_LIGHTER, A)
    gid = r.co.open(opp).group_id
    r.run(2_000)
    g = r.co.groups[gid]
    assert g.status is GroupStatus.OPEN

    # Soft take-profit close: if canceled with 0 close fills, must revert to OPEN (no taker fallback)
    assert r.co.close(gid, soft=True) is True
    assert g.status is GroupStatus.CLOSING
    r.run(6_000)

    assert g.status is GroupStatus.OPEN
    closes = [o for o in r.oms.orders_for_group(gid) if o.request.role is LegRole.CLOSE]
    assert len(closes) == 1
    assert closes[0].request.tif is TimeInForce.POST_ONLY
    assert closes[0].status is OrderStatus.CANCELED


def test_session_run_calls_shutdown_on_unhandled_exception() -> None:
    session_cls = next(
        v for v in vars(lt).values()
        if isinstance(v, type) and hasattr(v, "run") and hasattr(v, "shutdown")
    )

    class _DummySession(session_cls):  # type: ignore[valid-type, misc]
        def __init__(self) -> None:
            self.mode = "paper"
            self.dms = None
            self.halted_reason = None
            self.stop_reason = None
            self.shutdown_called = False
            self.lim = type("L", (), {"step_ms": 10})()

        def should_stop(self, stop_flag: bool):
            return None

        async def tick(self) -> None:
            raise RuntimeError("boom in tick")

        def halt(self, reason: str) -> None:
            self.halted_reason = reason

        async def shutdown(self, sleep) -> None:
            self.shutdown_called = True

    s = _DummySession()
    stop = asyncio.Event()

    async def _sleep(_ms: int) -> None:
        pass

    reason = asyncio.run(s.run(stop, _sleep))
    assert reason == "exception:RuntimeError"
    assert s.halted_reason is not None and "boom in tick" in s.halted_reason
    assert s.shutdown_called is True
