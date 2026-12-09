import asyncio
import time
from decimal import Decimal
from types import SimpleNamespace

from trader_core.clock import FakeClock
from trader_core.lighter_rest import parse_order
from trader_core.live_testnet import LiveGateway, SessionLimits, TestnetLiveSession
from trader_core.models import Side, VenueId
from trader_core.oms import EventKind, ExchangeEvent, OrderStatus, QueryResult, VenueOrderState


class _SlowAdapter:
    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.started = asyncio.Event()
        self.completed = False
        self.cancelled = False

    async def submit_order(self, _order):
        self.started.set()
        try:
            await self.release.wait()
            self.completed = True
        except asyncio.CancelledError:
            self.cancelled = True
            raise


def test_live_gateway_flush_preempts_on_ws_event_without_cancelling_http():
    async def go() -> None:
        clock = FakeClock(1_000)
        ad = _SlowAdapter()
        gw = LiveGateway(clock, {VenueId.ARCUS: ad})
        order = SimpleNamespace(
            client_order_id="cid-1",
            venue=VenueId.ARCUS,
            request=SimpleNamespace(
                venue=VenueId.ARCUS, canonical_symbol="SOL", native_symbol="SOL-USD",
                side=Side.SELL, qty=Decimal("0.227"), price=Decimal("61.605"),
                tif=SimpleNamespace(value="POST_ONLY"), order_type=SimpleNamespace(value="LIMIT"),
                reduce_only=False, role=SimpleNamespace(value="PRIMARY"),
                group_id="g1", expiry_ms=None,
            ),
        )

        gw.submit(order)

        async def push_soon():
            await ad.started.wait()
            await asyncio.sleep(0.01)
            gw.push(ExchangeEvent(EventKind.ACK, VenueId.ARCUS, "cid-1", 1_010))

        t0 = time.monotonic()
        pusher = asyncio.create_task(push_soon())
        await gw.flush(timeout_ms=2_000, preempt_on_event=True)
        elapsed_ms = (time.monotonic() - t0) * 1000
        await pusher

        assert elapsed_ms < 400, f"flush blocked too long: {elapsed_ms:.1f} ms"
        assert not ad.cancelled, "in-flight HTTP request must never be cancelled"
        assert not ad.completed, "slow request should still be running in background"

        t1 = time.monotonic()
        await gw.flush(timeout_ms=50, preempt_on_event=True)
        assert (time.monotonic() - t1) * 1000 < 40

        ad.release.set()
        await gw.flush()
        assert ad.completed and not ad.cancelled

    asyncio.run(go())


def test_tick_fast_paths_queued_ws_events_before_reconcile():
    async def go() -> None:
        order_of_calls: list[str] = []
        sess = object.__new__(TestnetLiveSession)
        sess.ticks = 0
        sess.halted = None
        gw = LiveGateway(FakeClock(1_000), {})
        gw.push(ExchangeEvent(EventKind.ACK, VenueId.ARCUS, "cid-1", 1_000))
        sess.gateway = gw

        async def fake_dms():
            order_of_calls.append("dms")

        async def fake_reconcile():
            order_of_calls.append("reconcile")

        def fake_step():
            order_of_calls.append(f"step(events={len(gw._events)})")
            gw.poll(1_000)

        sess.dms_tick = fake_dms
        sess._maybe_reconcile = fake_reconcile
        sess.loop = SimpleNamespace(step=fake_step)

        await sess.tick()
        assert order_of_calls[:3] == ["step(events=1)", "dms", "reconcile"]

    asyncio.run(go())


def test_lighter_parse_order_extracts_avg_fill_price():
    vs = parse_order({
        "order_id": "1125898325069127",
        "client_order_index": 1796849391040,
        "status": "filled",
        "price": "61.652",
        "initial_base_amount": "0.227",
        "filled_base_amount": "0.227",
        "filled_quote_amount": "13.986151",
    })
    assert vs.status is OrderStatus.FILLED
    assert vs.filled_qty == Decimal("0.227")
    assert vs.avg_fill_price == Decimal("61.613")


def test_translate_synth_uses_venue_avg_fill_price_when_available():
    async def go() -> None:
        clock = FakeClock(10_000)
        gw = LiveGateway(clock, {})
        sess = object.__new__(TestnetLiveSession)
        sess.clock = clock
        sess.gateway = gw
        sess.lim = SessionLimits(terminal_poll_ms=2_000)
        sess.fill_sources = {}
        sess.notes = []
        sess.anomalies = []
        sess.synthesized = []
        sess._xid = {}
        sess._applied = set()
        sess._gap_since = {"lt-1": 7_000}
        sess._synth_orders = set()

        order = SimpleNamespace(
            client_order_id="lt-1",
            venue=VenueId.LIGHTER,
            client_order_index=1796849391040,
            exchange_order_id="1125898325069127",
            filled_qty=Decimal("0"),
            status=OrderStatus.ACKED,
            request=SimpleNamespace(qty=Decimal("0.227"), price=Decimal("61.652")),
        )
        vs = VenueOrderState(
            client_order_id="lt-1",
            status=OrderStatus.FILLED,
            filled_qty=Decimal("0.227"),
            fills=(),
            exchange_order_id="1125898325069127",
            reason="filled",
            avg_fill_price=Decimal("61.613"),
        )

        await sess._translate(order, QueryResult(found=vs), {})
        evs = gw.poll(10_000)
        fill_evs = [e for e in evs if e.kind is EventKind.FILL]
        assert len(fill_evs) == 1
        assert fill_evs[0].fill is not None
        assert fill_evs[0].fill.price == Decimal("61.613")
        assert sess.synthesized[0]["price"] == "61.613"
        assert "venue avg_fill_price" in sess.synthesized[0]["why"]

    asyncio.run(go())
