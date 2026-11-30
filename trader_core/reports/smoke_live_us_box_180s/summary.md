# smoke_live_adapters — 181 s, symbols NVDA,BTC,SNDK, lighter tier standard, preset none, Q ['1000']

registry_sync: 9 listings, 0 CRITICAL, 3 WARN

## sessions
- arcus: connects=1 disconnects=1 frames=73155 decode_errors=0 json_pings=0 watchdog=0 adapter_reconnects=0 conn_errors=0 unexpected=0 last_error='stopped'
- hyperliquid: connects=1 disconnects=1 frames=2003 decode_errors=0 json_pings=35 watchdog=0 adapter_reconnects=0 conn_errors=0 unexpected=0 last_error='stopped'
- lighter: connects=1 disconnects=1 frames=9684 decode_errors=0 json_pings=0 watchdog=0 adapter_reconnects=0 conn_errors=0 unexpected=0 last_error='stopped'

## 1. HL single-socket multiplex (BTC, io:GPRO, io:NVDA, io:SNDK, io:TCNT; quiet probes ['io:TCNT', 'io:GPRO']): subscriptionResponse=10 errors=0 unrouted=0
| coin | snapshots | diffs u / c | EMPTY diffs | gap p50 / p99 / max ms | gaps>5s | resyncs |
|---|---|---|---|---|---|---|
| io:NVDA | 1 | 11 / 314 | 0 | 547 / 1089 / 1113 | 0 | 0 |
| io:GPRO | 1 | 42 / 16 | 0 | 852 / 31896 / 31896 | 9 | 0 |
| BTC | 1 | 1 / 331 | 0 | 545 / 810 / 969 | 0 | 0 |
| io:SNDK | 1 | 2 / 329 | 0 | 545 / 810 / 969 | 0 | 0 |
| io:TCNT | 1 | 18 / 4 | 0 | 1032 / 49833 / 49833 | 5 | 0 |

## 2. Oracle frames
- HL activeAssetCtx io:NVDA: frames=177 oraclePx ok=177 (100.0%) funding ok=177 keys=['dayBaseVlm,dayNtlVlm,funding,impactPxs,markPx,midPx,openInterest,oraclePx,premium,prevDayPx']
- HL activeAssetCtx io:GPRO: frames=177 oraclePx ok=177 (100.0%) funding ok=177 keys=['dayBaseVlm,dayNtlVlm,funding,impactPxs,markPx,midPx,openInterest,oraclePx,premium,prevDayPx']
- HL activeAssetCtx BTC: frames=177 oraclePx ok=177 (100.0%) funding ok=177 keys=['dayBaseVlm,dayNtlVlm,funding,impactPxs,markPx,midPx,openInterest,oraclePx,premium,prevDayPx']
- HL activeAssetCtx io:SNDK: frames=177 oraclePx ok=177 (100.0%) funding ok=177 keys=['dayBaseVlm,dayNtlVlm,funding,impactPxs,markPx,midPx,openInterest,oraclePx,premium,prevDayPx']
- HL activeAssetCtx io:TCNT: frames=177 oraclePx ok=177 (100.0%) funding ok=177 keys=['dayBaseVlm,dayNtlVlm,funding,impactPxs,markPx,midPx,openInterest,oraclePx,premium,prevDayPx']
- Arcus oraclePrices: frames=2084 rows=2084 rows(subscribed)=2084 price ok=2084 (100.0%) with oracleEpoch=1559 without=525
  contents keys=['epoch,prices'] row keys=['markPrice,marketDisplayName,marketId,price', 'markEpochNanos,markPrice,marketDisplayName,marketId,oracleEpoch,price', 'markEpochNanos,markPrice,marketDisplayName,marketId,price']
- Lighter market_stats: {'frames': 456, 'index_ok': 456, 'funding_ok': 456}
- oracle deviation (bps): BTC ARCUS↔HYPERLIQUID med 10.92 max 13.68; BTC ARCUS↔LIGHTER med 10.50 max 11.71; BTC HYPERLIQUID↔LIGHTER med 0.50 max 3.28; NVDA ARCUS↔HYPERLIQUID med 1.98 max 5.96; NVDA ARCUS↔LIGHTER med 0.33 max 1.72; NVDA HYPERLIQUID↔LIGHTER med 1.72 max 5.62; SNDK ARCUS↔HYPERLIQUID med 3.30 max 16.55; SNDK ARCUS↔LIGHTER med 1.10 max 9.89; SNDK HYPERLIQUID↔LIGHTER med 3.30 max 16.55

## 3. BookView readiness (sampled)
| venue/symbol | HEALTHY | STALE | NOT_READY | UNHEALTHY | first HEALTHY after ms |
|---|---|---|---|---|---|
| arcus/BTC | 99.4% | 0 | 1 | 0 | 2014 |
| arcus/NVDA | 99.4% | 0 | 1 | 0 | 2014 |
| arcus/SNDK | 99.4% | 0 | 1 | 0 | 2014 |
| hyperliquid/BTC | 100.0% | 0 | 0 | 0 | 1000 |
| hyperliquid/NVDA | 100.0% | 0 | 0 | 0 | 1000 |
| hyperliquid/SNDK | 100.0% | 0 | 0 | 0 | 1000 |
| lighter/BTC | 100.0% | 0 | 0 | 0 | 1000 |
| lighter/NVDA | 100.0% | 0 | 0 | 0 | 1000 |
| lighter/SNDK | 100.0% | 0 | 0 | 0 | 1000 |
- Arcus markets: {'NVDA-USD': {'gaps': 0, 'baseline_gaps': 1, 'hb_confirmed': 205, 'hb_mismatch': 0, 'stall_rebuilds': 0}, 'BTC-USD': {'gaps': 0, 'baseline_gaps': 1, 'hb_confirmed': 269, 'hb_mismatch': 0, 'stall_rebuilds': 0}, 'SNDK-USD': {'gaps': 0, 'baseline_gaps': 1, 'hb_confirmed': 161, 'hb_mismatch': 0, 'stall_rebuilds': 0}}
- Lighter markets: {'NVDA': {'gaps': 0, 'resubscribes': 0, 'updates': 2807, 'dropped_while_resyncing': 0}, 'BTC': {'gaps': 0, 'resubscribes': 0, 'updates': 3505, 'dropped_while_resyncing': 0}, 'SNDK': {'gaps': 0, 'resubscribes': 0, 'updates': 2912, 'dropped_while_resyncing': 0}}
- pair active rate: BTC ARCUS↔HYPERLIQUID 99.4%; BTC ARCUS↔LIGHTER 99.4%; BTC HYPERLIQUID↔LIGHTER 100.0%; NVDA ARCUS↔HYPERLIQUID 99.4%; NVDA ARCUS↔LIGHTER 99.4%; NVDA HYPERLIQUID↔LIGHTER 100.0%; SNDK ARCUS↔HYPERLIQUID 99.4%; SNDK ARCUS↔LIGHTER 99.4%; SNDK HYPERLIQUID↔LIGHTER 100.0%

## 4. Evaluator: rows over run {'ARBITRAGE': 2688, 'LOW_WEAR_HEDGE': 1614}; masked top {'BTC ARCUS↔LIGHTER: ARCUS=NOT_READY': 1, 'BTC ARCUS↔HYPERLIQUID: ARCUS=NOT_READY': 1, 'NVDA ARCUS↔LIGHTER: ARCUS=NOT_READY': 1, 'NVDA ARCUS↔HYPERLIQUID: ARCUS=NOT_READY': 1, 'SNDK ARCUS↔LIGHTER: ARCUS=NOT_READY': 1, 'SNDK ARCUS↔HYPERLIQUID: ARCUS=NOT_READY': 1}

### ARBITRAGE (final sample, top 10)
| # | symbol | pair | buy→sell | Q | status | open spread | basis now/centre | wear | fees | latency | net | risk-adj |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | NVDA | ARCUS↔HYPERLIQUID | ARCUS→HYPERLIQUID | 1000 | OK | 10.90 | 12.27/11.91 | 11.02 | 6.30 | 0.00 | -10.67 | -11.20 |
| 2 | NVDA | ARCUS↔HYPERLIQUID | HYPERLIQUID→ARCUS | 1000 | OK | -13.63 | -12.26/-11.91 | 11.02 | 6.30 | 0.00 | -11.37 | -11.90 |
| 3 | SNDK | ARCUS↔HYPERLIQUID | ARCUS→HYPERLIQUID | 1000 | OK | 14.27 | 15.96/15.65 | 11.69 | 6.30 | 0.00 | -11.37 | -12.39 |
| 4 | NVDA | HYPERLIQUID↔LIGHTER | LIGHTER→HYPERLIQUID | 1000 | OK | -1.46 | -0.01/-0.40 | 12.72 | 1.80 | 6.00 | -12.33 | -12.92 |
| 5 | SNDK | ARCUS↔HYPERLIQUID | HYPERLIQUID→ARCUS | 1000 | OK | -17.66 | -15.96/-15.65 | 11.69 | 6.30 | 0.00 | -12.01 | -13.03 |
| 6 | NVDA | HYPERLIQUID↔LIGHTER | HYPERLIQUID→LIGHTER | 1000 | OK | -1.45 | 0.01/0.40 | 12.72 | 1.80 | 6.00 | -13.11 | -13.71 |
| 7 | NVDA | ARCUS↔LIGHTER | LIGHTER→ARCUS | 1000 | OK | -13.03 | -12.27/-12.40 | 14.02 | 4.50 | 6.00 | -13.89 | -14.24 |
| 8 | NVDA | ARCUS↔LIGHTER | ARCUS→LIGHTER | 1000 | OK | 11.51 | 12.27/12.40 | 14.02 | 4.50 | 6.00 | -14.15 | -14.50 |
| 9 | SNDK | HYPERLIQUID↔LIGHTER | LIGHTER→HYPERLIQUID | 1000 | OK | 2.86 | 5.32/4.77 | 14.72 | 1.80 | 6.00 | -14.16 | -15.08 |
| 10 | SNDK | HYPERLIQUID↔LIGHTER | HYPERLIQUID→LIGHTER | 1000 | OK | -7.78 | -5.32/-4.77 | 14.71 | 1.80 | 6.00 | -15.27 | -16.18 |

### LOW_WEAR_HEDGE (final sample, top 9)
| # | symbol | pair | buy→sell | Q | status | open spread | basis now/centre | wear | fees | latency | net | risk-adj |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | NVDA | ARCUS↔HYPERLIQUID | HYPERLIQUID→ARCUS | 1000 | OK | -13.63 | -12.26/-11.91 | 11.02 | 6.30 | 0.00 | -11.37 | -11.90 |
| 2 | SNDK | ARCUS↔HYPERLIQUID | HYPERLIQUID→ARCUS | 1000 | OK | -17.66 | -15.96/-15.65 | 11.69 | 6.30 | 0.00 | -12.01 | -13.03 |
| 3 | NVDA | HYPERLIQUID↔LIGHTER | HYPERLIQUID→LIGHTER | 1000 | OK | -1.45 | 0.01/0.40 | 12.72 | 1.80 | 6.00 | -13.11 | -13.71 |
| 4 | NVDA | ARCUS↔LIGHTER | ARCUS→LIGHTER | 1000 | OK | 11.51 | 12.27/12.40 | 14.02 | 4.50 | 6.00 | -14.15 | -14.50 |
| 5 | SNDK | HYPERLIQUID↔LIGHTER | HYPERLIQUID→LIGHTER | 1000 | OK | -7.78 | -5.32/-4.77 | 14.71 | 1.80 | 6.00 | -15.27 | -16.18 |
| 6 | SNDK | ARCUS↔LIGHTER | LIGHTER→ARCUS | 1000 | OK | -12.51 | -10.65/-10.77 | 16.22 | 4.50 | 6.00 | -16.09 | -16.40 |
| 7 | BTC | ARCUS↔LIGHTER | ARCUS→LIGHTER | 1000 | OK | 6.93 | 6.95/7.17 | 17.03 | 9.00 | 6.00 | -17.25 | -17.60 |
| 8 | BTC | HYPERLIQUID↔LIGHTER | HYPERLIQUID→LIGHTER | 1000 | OK | 0.17 | 0.27/0.80 | 17.19 | 9.00 | 6.00 | -17.72 | -18.24 |
| 9 | BTC | ARCUS↔HYPERLIQUID | ARCUS→HYPERLIQUID | 1000 | OK | 6.59 | 6.68/6.54 | 20.19 | 18.00 | 0.00 | -20.05 | -20.49 |

## events
{'arcus:baseline': 6, 'arcus:baseline_gap_resync': 3, 'arcus:connected': 1, 'arcus:disconnected': 1, 'hyperliquid:connected': 1, 'hyperliquid:disconnected': 1, 'lighter:connected': 1, 'lighter:disconnected': 1, 'lighter:snapshot': 3}

store: {'enqueued': 13348, 'written': 13348, 'batches': 48, 'dropped_rows': 0, 'retries': 0} db=reports/smoke_live_us_box_180s/smoke.sqlite
