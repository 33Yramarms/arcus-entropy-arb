from decimal import Decimal
from types import SimpleNamespace

import trader_core.live_testnet as lt
from trader_core.coordinator import _maker_cancel_reason
from trader_core.decision_loop import DecisionLoopConfig
from trader_core.live_mainnet import MainnetLiveLimits
from trader_core.live_testnet import CappedDecisionLoop
from trader_core.models import ExecutionMode, OpportunityStatus, Pair, VenueId


def test_maker_cancel_reason_dynamic_live_net():
    # High-margin order (6.5 bps) survives 3.5 bps adverse drift because live_net=3.0 >= 0.3
    assert _maker_cancel_reason(Decimal("3.5"), Decimal("6.5"), Decimal("6.0"), Decimal("0.3")) is None
    # Low-margin order (1.5 bps) cancels on 1.3 bps drift because live_net=0.2 < 0.3
    why = _maker_cancel_reason(Decimal("1.3"), Decimal("1.5"), Decimal("6.0"), Decimal("0.3"))
    assert why is not None and "live net 0.20 bps < 0.3 bps" in why
    # Hard drift cap still triggers even when live_net remains above floor
    why_cap = _maker_cancel_reason(Decimal("6.1"), Decimal("9.0"), Decimal("6.0"), Decimal("0.3"))
    assert why_cap is not None and "hedge drift 6.10 bps > 6.0 bps" in why_cap
    # Favorable (negative) drift never cancels
    assert _maker_cancel_reason(Decimal("-2.0"), Decimal("1.0"), Decimal("6.0"), Decimal("0.3")) is None
    # Insufficient depth always cancels when either guard is active
    assert _maker_cancel_reason(None, Decimal("5.0"), None, Decimal("0.3")) == "hedge depth insufficient"
    # Disabled when both guards are None
    assert _maker_cancel_reason(Decimal("20.0"), Decimal("1.0"), None, None) is None


def test_open_confirm_ticks_filters_single_tick_spike(monkeypatch):
    pair = Pair(VenueId.ARCUS, VenueId.LIGHTER)
    opp_buy = SimpleNamespace(
        canonical_symbol="CRCL", status=OpportunityStatus.OK, pair=pair,
        buy_venue=VenueId.ARCUS, sell_venue=VenueId.LIGHTER,
        execution_mode=ExecutionMode.MAKER_A_TAKER_B,
        risk_adjusted_net_bps=Decimal("2.5"), net_bps=Decimal("2.5"),
    )
    opp_sell = SimpleNamespace(
        canonical_symbol="CRCL", status=OpportunityStatus.OK, pair=pair,
        buy_venue=VenueId.LIGHTER, sell_venue=VenueId.ARCUS,
        execution_mode=ExecutionMode.MAKER_A_TAKER_B,
        risk_adjusted_net_bps=Decimal("2.5"), net_bps=Decimal("2.5"),
    )

    seq = [[opp_buy], [], [opp_buy], [opp_sell], [opp_sell]]
    idx = {"i": 0}

    def fake_eval(*_args, **_kwargs):
        out = seq[idx["i"]]
        idx["i"] += 1
        return SimpleNamespace(arbitrage=out, low_wear_hedge=[])

    monkeypatch.setattr(lt, "evaluate_all", fake_eval)

    loop = object.__new__(CappedDecisionLoop)
    loop.max_opens = 3
    loop.max_attempts = 20
    loop.symbol = "CRCL"
    loop.events = []
    loop._confirm_key = None
    loop._confirm_streak = 0
    loop.cfg = DecisionLoopConfig(policy="arbitrage", min_net_bps=Decimal("1.0"), open_confirm_ticks=2)
    loop.risk = SimpleNamespace(kill_switch=SimpleNamespace(engaged=False))
    loop.co = SimpleNamespace(groups={})
    loop.agg = SimpleNamespace(state=lambda: None)
    loop.registry = None
    loop.ev_cfg = None
    loop.basis = SimpleNamespace(snapshot=lambda _now: {}, observe=lambda *_a: None)
    loop.pair_allowed = lambda _p: True

    assert loop.pick_candidate(100) is None   # tick 1: BUY streak=1
    assert loop.pick_candidate(200) is None   # tick 2: empty -> reset
    assert loop.pick_candidate(300) is None   # tick 3: BUY streak=1
    assert loop.pick_candidate(400) is None   # tick 4: direction flips to SELL -> streak=1
    assert loop.pick_candidate(500) is opp_sell  # tick 5: SELL streak=2 -> confirmed


def test_mainnet_limits_accepts_maker_min_keep_net_bps():
    lim = MainnetLiveLimits(q_usd=Decimal("12"), max_cycles=3, duration_s=600,
                            maker_cancel_drift_bps=Decimal("6.0"),
                            maker_min_keep_net_bps=Decimal("0.3"))
    assert lim.maker_min_keep_net_bps == Decimal("0.3")
