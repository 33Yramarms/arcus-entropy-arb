# Live-book paper report (LIVE-BOOK PAPER / SIMULATED)

> LIVE-BOOK PAPER / SIMULATED RESULT — real-time public L2 books from the venues' read-only websockets, but every fill comes from the deterministic paper matching engine; no order was sent to any venue. 'theoretical_*' = evaluator numbers at decision time; 'simulated_*' = paper fills. Neither is real or expected profit.

- source: `live read-only websockets (Arcus / Hyperliquid / Lighter ?readonly=true)`  policy: **low-wear**  modes: all  duration: 100 s
- decisions 80, intents approved 6 / rejected 0 {}
- groups {'total': 6, 'by_status': {'ABORTED': 3, 'CLOSED': 3}}

| metric | value |
|---|---|
| orders | 19 |
| fills | 21 |
| filled_orders | 16 |
| partial_fill_orders | 0 |
| partial_fill_rate | 0.0000 |
| rejected_orders | 0 |
| peak_dual_net_exposure_usd | 500.29 |
| total_explicit_fees_usd | 0.6744 |
| traded_notional_usd | 5998.01 |
| simulated_slippage_usd | 0.1318 |
| simulated_slippage_bps | 0.2198 |
| simulated_round_trips | 3 |
| simulated_net_wear_bps | 6.9636 |
| simulated_fill_net_pnl_usd | -1.0442 |
| simulated_realized_pnl_usd | -1.0442 |
| simulated_unrealized_pnl_usd | 0.0000 |
| theoretical_open_spread_bps_avg | 0.7260 |
| theoretical_net_bps_avg | -11.1435 |
| theoretical_round_trip_wear_bps_avg | 9.5938 |
| hedge_failures | 0 |
| kill_switch |  |

## Live-book execution statistics (SIMULATED fills on real books)

| metric | value |
|---|---|
| partial_fill_rate | 0.0000 |
| maker_primary_orders | 6 |
| maker_primary_filled | 3 |
| maker_fill_rate | 0.5000 |
| maker_timeout_cancels | 3 |
| maker_timeout_cancel_rate | 0.5000 |
| lighter_cancel_race_lost | 0 |
| lighter_fills_in_cancel_window | 0 |
| lighter_cancel_race_total | 0 |
| cancel_race_lost_by_venue | {'arcus': 0, 'hyperliquid': 0, 'lighter': 0} |
| fills_in_cancel_window_by_venue | {'arcus': 0, 'hyperliquid': 0, 'lighter': 0} |

## Feeds (read-only)

```
spec_check: registry_sync: 9 listings checked, 0 CRITICAL, 3 WARN
sessions:
  arcus:
    connects: 1
    disconnects: 1
    frames: 28536
    sent: 14
    adapter_reconnects: 0
    watchdog_reconnects: 0
    conn_errors: 0
    rest_reconciles: 0
    last_error: stopped
  hyperliquid:
    connects: 1
    disconnects: 1
    frames: 795
    sent: 6
    adapter_reconnects: 0
    watchdog_reconnects: 0
    conn_errors: 0
    rest_reconciles: 4
    last_error: stopped
  lighter:
    connects: 1
    disconnects: 1
    frames: 4415
    sent: 6
    adapter_reconnects: 0
    watchdog_reconnects: 0
    conn_errors: 0
    rest_reconciles: 0
    last_error: stopped
events:
  arcus.baseline: 5
  arcus.baseline_gap_resync: 1
  arcus.connected: 1
  arcus.disconnected: 1
  arcus.market_resubscribe: 1
  arcus.snapshot_too_old: 1
  hyperliquid.connected: 1
  hyperliquid.disconnected: 1
  lighter.connected: 1
  lighter.disconnected: 1
  lighter.snapshot: 3
arcus_market_rebuilds:
  BTC-USD: 1
  NVDA-USD: 0
  SNDK-USD: 0
hl_reconcile:
  BTC:
    checks: 2
    matches: 2
    mismatches: 0
    skipped: 0
  io:NVDA:
    checks: 1
    matches: 1
    mismatches: 0
    skipped: 0
  io:SNDK:
    checks: 1
    matches: 1
    mismatches: 0
    skipped: 0
hl_reconcile_fetch_errors: 0
peg:
  source: kraken public Ticker (30 s)
  degraded: False
  reason: 
  successes: 4
  failures: 0
  events: {}
  last:
    USDC: 0.99975000
    USDT: 0.99869500
    USDG: 0.99995000
```

Theoretical = evaluator numbers at decision time (visible-depth VWAP, model costs). Simulated = paper fills (latency, speed bumps, partials) on the live books. Neither is live PnL.

Notes:
- preset=green-poke-1 lighter_tier=standard q_usd=500 hold_s=15 policy=low-wear modes=all pairs=all
- latency_bps_per_ms=0.01 (evaluator penalty; placeholder unless overridden) network_latency_ms={'arcus': 17, 'lighter': 153, 'hyperliquid': 420}
- LIVE read-only websockets
- paper engine on LIVE books: no queue model, own fills do not deplete the book, deterministic latency + speed bumps; event processing granularity = --step-ms
- peg: kraken public Ticker (30 s)
