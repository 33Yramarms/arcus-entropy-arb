# smoke_live_adapters — 120 s, symbols NVDA,BTC,SNDK, lighter tier premium, preset green-poke-1, Q ['1000', '5000']

registry_sync: 9 listings, 0 CRITICAL, 3 WARN

## sessions
- arcus: connects=1 disconnects=1 frames=50546 decode_errors=0 json_pings=0 watchdog=0 adapter_reconnects=0 conn_errors=0 unexpected=0 last_error='stopped'
- hyperliquid: connects=1 disconnects=1 frames=1313 decode_errors=0 json_pings=22 watchdog=0 adapter_reconnects=0 conn_errors=0 unexpected=0 last_error='stopped'
- lighter: connects=1 disconnects=1 frames=6450 decode_errors=0 json_pings=0 watchdog=0 adapter_reconnects=0 conn_errors=0 unexpected=0 last_error='stopped'

## 1. HL single-socket multiplex (BTC, io:GPRO, io:NVDA, io:SNDK, io:TCNT; quiet probes ['io:TCNT', 'io:GPRO']): subscriptionResponse=10 errors=0 unrouted=0
| coin | snapshots | diffs u / c | EMPTY diffs | gap p50 / p99 / max ms | gaps>5s | resyncs |
|---|---|---|---|---|---|---|
| io:SNDK | 1 | 2 / 219 | 0 | 539 / 836 / 1041 | 0 | 0 |
| io:GPRO | 1 | 22 / 6 | 0 | 635 / 21727 / 21727 | 6 | 0 |
| io:TCNT | 1 | 0 / 0 | 0 | None / None / None | 0 | 0 |
| BTC | 1 | 0 / 223 | 0 | 539 / 825 / 855 | 0 | 0 |
| io:NVDA | 1 | 27 / 187 | 0 | 541 / 1135 / 1337 | 0 | 0 |

## 2. Oracle frames
- HL activeAssetCtx io:SNDK: frames=118 oraclePx ok=118 (100.0%) funding ok=118 keys=['dayBaseVlm,dayNtlVlm,funding,impactPxs,markPx,midPx,openInterest,oraclePx,premium,prevDayPx']
- HL activeAssetCtx io:GPRO: frames=118 oraclePx ok=118 (100.0%) funding ok=118 keys=['dayBaseVlm,dayNtlVlm,funding,impactPxs,markPx,midPx,openInterest,oraclePx,premium,prevDayPx']
- HL activeAssetCtx io:TCNT: frames=118 oraclePx ok=118 (100.0%) funding ok=118 keys=['dayBaseVlm,dayNtlVlm,funding,impactPxs,markPx,midPx,openInterest,oraclePx,premium,prevDayPx']
- HL activeAssetCtx BTC: frames=118 oraclePx ok=118 (100.0%) funding ok=118 keys=['dayBaseVlm,dayNtlVlm,funding,impactPxs,markPx,midPx,openInterest,oraclePx,premium,prevDayPx']
- HL activeAssetCtx io:NVDA: frames=118 oraclePx ok=118 (100.0%) funding ok=118 keys=['dayBaseVlm,dayNtlVlm,funding,impactPxs,markPx,midPx,openInterest,oraclePx,premium,prevDayPx']
- Arcus oraclePrices: frames=1441 rows=1441 rows(subscribed)=1441 price ok=1441 (100.0%) with oracleEpoch=1082 without=359
  contents keys=['epoch,prices'] row keys=['markPrice,marketDisplayName,marketId,price', 'markEpochNanos,markPrice,marketDisplayName,marketId,price', 'markEpochNanos,markPrice,marketDisplayName,marketId,oracleEpoch,price']
- Lighter market_stats: {'frames': 301, 'index_ok': 301, 'funding_ok': 301}
- oracle deviation (bps): BTC ARCUS↔HYPERLIQUID med 11.12 max 13.66; BTC ARCUS↔LIGHTER med 10.89 max 12.21; BTC HYPERLIQUID↔LIGHTER med 0.31 max 4.02; NVDA ARCUS↔HYPERLIQUID med 1.98 max 7.28; NVDA ARCUS↔LIGHTER med 0.33 max 2.32; NVDA HYPERLIQUID↔LIGHTER med 1.72 max 6.35; SNDK ARCUS↔HYPERLIQUID med 3.29 max 17.55; SNDK ARCUS↔LIGHTER med 1.10 max 9.89; SNDK HYPERLIQUID↔LIGHTER med 2.20 max 17.55

## 3. BookView readiness (sampled)
| venue/symbol | HEALTHY | STALE | NOT_READY | UNHEALTHY | first HEALTHY after ms |
|---|---|---|---|---|---|
| arcus/BTC | 99.2% | 0 | 1 | 0 | 2002 |
| arcus/NVDA | 99.2% | 0 | 1 | 0 | 2002 |
| arcus/SNDK | 99.2% | 0 | 1 | 0 | 2002 |
| hyperliquid/BTC | 100.0% | 0 | 0 | 0 | 1000 |
| hyperliquid/NVDA | 100.0% | 0 | 0 | 0 | 1000 |
| hyperliquid/SNDK | 100.0% | 0 | 0 | 0 | 1000 |
| lighter/BTC | 100.0% | 0 | 0 | 0 | 1000 |
| lighter/NVDA | 100.0% | 0 | 0 | 0 | 1000 |
| lighter/SNDK | 100.0% | 0 | 0 | 0 | 1000 |
- Arcus markets: {'NVDA-USD': {'gaps': 0, 'baseline_gaps': 1, 'hb_confirmed': 133, 'hb_mismatch': 0, 'stall_rebuilds': 0}, 'BTC-USD': {'gaps': 0, 'baseline_gaps': 1, 'hb_confirmed': 180, 'hb_mismatch': 0, 'stall_rebuilds': 0}, 'SNDK-USD': {'gaps': 0, 'baseline_gaps': 1, 'hb_confirmed': 88, 'hb_mismatch': 0, 'stall_rebuilds': 0}}
- Lighter markets: {'NVDA': {'gaps': 0, 'resubscribes': 0, 'updates': 1821, 'dropped_while_resyncing': 0}, 'BTC': {'gaps': 0, 'resubscribes': 0, 'updates': 2329, 'dropped_while_resyncing': 0}, 'SNDK': {'gaps': 0, 'resubscribes': 0, 'updates': 1995, 'dropped_while_resyncing': 0}}
- pair active rate: BTC ARCUS↔HYPERLIQUID 99.2%; BTC ARCUS↔LIGHTER 99.2%; BTC HYPERLIQUID↔LIGHTER 100.0%; NVDA ARCUS↔HYPERLIQUID 99.2%; NVDA ARCUS↔LIGHTER 99.2%; NVDA HYPERLIQUID↔LIGHTER 100.0%; SNDK ARCUS↔HYPERLIQUID 99.2%; SNDK ARCUS↔LIGHTER 99.2%; SNDK HYPERLIQUID↔LIGHTER 100.0%

## 4. Evaluator: rows over run {'ARBITRAGE': 3216, 'LOW_WEAR_HEDGE': 2148}; masked top {'BTC ARCUS↔LIGHTER: ARCUS=NOT_READY': 1, 'BTC ARCUS↔HYPERLIQUID: ARCUS=NOT_READY': 1, 'NVDA ARCUS↔LIGHTER: ARCUS=NOT_READY': 1, 'NVDA ARCUS↔HYPERLIQUID: ARCUS=NOT_READY': 1, 'SNDK ARCUS↔LIGHTER: ARCUS=NOT_READY': 1, 'SNDK ARCUS↔HYPERLIQUID: ARCUS=NOT_READY': 1}

### ARBITRAGE (final sample, top 10)
| # | symbol | pair | buy→sell | Q | status | open spread | basis now/centre | wear | fees | latency | net | risk-adj |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | NVDA | ARCUS↔HYPERLIQUID | ARCUS→HYPERLIQUID | 1000 | OK | 11.24 | 12.52/11.92 | 19.60 | 6.30 | 8.74 | -18.99 | -19.45 |
| 2 | NVDA | ARCUS↔HYPERLIQUID | ARCUS→HYPERLIQUID | 5000 | OK | 11.24 | 12.84/11.92 | 20.22 | 6.30 | 8.74 | -19.30 | -19.76 |
| 3 | NVDA | ARCUS↔LIGHTER | LIGHTER→ARCUS | 1000 | OK | -12.64 | -11.47/-12.21 | 20.65 | 10.10 | 6.20 | -19.91 | -20.25 |
| 4 | NVDA | ARCUS↔HYPERLIQUID | HYPERLIQUID→ARCUS | 1000 | OK | -13.80 | -12.52/-11.92 | 19.60 | 6.30 | 8.74 | -20.21 | -20.66 |
| 5 | SNDK | ARCUS↔HYPERLIQUID | ARCUS→HYPERLIQUID | 1000 | OK | 14.25 | 15.88/15.47 | 20.31 | 6.30 | 8.74 | -19.89 | -20.97 |
| 6 | NVDA | ARCUS↔LIGHTER | LIGHTER→ARCUS | 5000 | OK | -13.08 | -11.52/-12.21 | 21.44 | 10.10 | 6.20 | -20.74 | -21.09 |
| 7 | NVDA | ARCUS↔HYPERLIQUID | HYPERLIQUID→ARCUS | 5000 | OK | -14.43 | -12.84/-11.92 | 20.22 | 6.30 | 8.74 | -21.14 | -21.60 |
| 8 | NVDA | ARCUS↔LIGHTER | ARCUS→LIGHTER | 1000 | OK | 10.29 | 11.47/12.21 | 20.65 | 10.10 | 6.20 | -21.39 | -21.74 |
| 9 | SNDK | ARCUS↔HYPERLIQUID | HYPERLIQUID→ARCUS | 1000 | OK | -17.52 | -15.88/-15.47 | 20.31 | 6.30 | 8.74 | -20.73 | -21.81 |
| 10 | SNDK | ARCUS↔HYPERLIQUID | HYPERLIQUID→ARCUS | 5000 | OK | -17.53 | -15.46/-15.47 | 21.19 | 6.30 | 8.74 | -21.18 | -22.26 |

### LOW_WEAR_HEDGE (final sample, top 10)
| # | symbol | pair | buy→sell | Q | status | open spread | basis now/centre | wear | fees | latency | net | risk-adj |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | NVDA | ARCUS↔HYPERLIQUID | HYPERLIQUID→ARCUS | 1000 | OK | -13.80 | -12.52/-11.92 | 19.60 | 6.30 | 8.74 | -20.21 | -20.66 |
| 2 | NVDA | ARCUS↔HYPERLIQUID | HYPERLIQUID→ARCUS | 5000 | OK | -14.43 | -12.84/-11.92 | 20.22 | 6.30 | 8.74 | -21.14 | -21.60 |
| 3 | SNDK | ARCUS↔HYPERLIQUID | HYPERLIQUID→ARCUS | 1000 | OK | -17.52 | -15.88/-15.47 | 20.31 | 6.30 | 8.74 | -20.73 | -21.81 |
| 4 | NVDA | ARCUS↔LIGHTER | LIGHTER→ARCUS | 1000 | OK | -12.64 | -11.47/-12.21 | 20.65 | 10.10 | 6.20 | -19.91 | -20.25 |
| 5 | SNDK | ARCUS↔HYPERLIQUID | HYPERLIQUID→ARCUS | 5000 | OK | -17.53 | -15.46/-15.47 | 21.19 | 6.30 | 8.74 | -21.18 | -22.26 |
| 6 | NVDA | ARCUS↔LIGHTER | LIGHTER→ARCUS | 5000 | OK | -13.08 | -11.52/-12.21 | 21.44 | 10.10 | 6.20 | -20.74 | -21.09 |
| 7 | BTC | ARCUS↔LIGHTER | ARCUS→LIGHTER | 1000 | OK | 6.74 | 6.91/7.30 | 23.13 | 14.60 | 6.20 | -23.52 | -23.80 |
| 8 | BTC | ARCUS↔LIGHTER | LIGHTER→ARCUS | 5000 | OK | -7.11 | -6.90/-7.30 | 23.22 | 14.60 | 6.20 | -22.81 | -23.09 |
| 9 | SNDK | ARCUS↔LIGHTER | LIGHTER→ARCUS | 1000 | OK | -12.06 | -9.58/-9.66 | 23.26 | 10.10 | 6.20 | -23.19 | -23.48 |
| 10 | SNDK | ARCUS↔LIGHTER | LIGHTER→ARCUS | 5000 | OK | -12.26 | -9.28/-9.66 | 24.27 | 10.10 | 6.20 | -23.89 | -24.18 |

## events
{'arcus:baseline': 6, 'arcus:baseline_gap_resync': 3, 'arcus:connected': 1, 'arcus:disconnected': 1, 'hyperliquid:connected': 1, 'hyperliquid:disconnected': 1, 'lighter:connected': 1, 'lighter:disconnected': 1, 'lighter:snapshot': 3}

store: {'enqueued': 9010, 'written': 9010, 'batches': 37, 'dropped_rows': 0, 'retries': 0} db=reports/smoke_live_us_box_120s_preset_green-poke-1_premium/smoke.sqlite
