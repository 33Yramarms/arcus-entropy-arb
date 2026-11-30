# Sprint 3A — Lighter field verification & discrepancies vs. the t27u brief

Fetched 2026-12-01 00:55–01:25 MYT (2026-11-30 11:55–12:25 ET, NYSE RTH) from a US-East box. Docs: `docs_snapshot/lighter/`
(26 pages + llms.txt). Raw API / WS: `reports/raw/lighter_*` (local only, .gitignored — regenerate with `scripts/discover_three_venues.py`; trimmed WS fixture in `tests/fixtures/`). READ-ONLY: only public GET endpoints and the public WS.

## Verified fields (docs + live data)

| Item | Docs | Live evidence | Used as |
|---|---|---|---|
| REST base | `https://mainnet.zklighter.elliot.ai` (environments.md) | 200 OK | `LIGHTER_REST` |
| WS URL | `wss://mainnet.zklighter.elliot.ai/stream`; `?readonly=true` for restricted regions | plain URL → **HTTP 400 code 20558 "restricted jurisdiction"** from the US box; `?readonly=true` → 101 + `connected` | `LIGHTER_WS = …/stream?readonly=true` |
| orderBookDetails | `filter` ∈ all/spot/perp, `order_book_details[]` schema | 246 perps (209 active), all fields of the schema present | `parse_lighter` |
| margin fractions | integers (uint16); contract-specifications.md: BTC 50x / IMR 2 % | BTC `min_initial_margin_fraction` 200, default 500 | fraction = int / 10 000; max lev = 1 / min IMF |
| multiplier | schema field, **no description** | `"1.000000000000000000"` for all 246 perps; `quote_multiplier` 1 | recorded only — `# TODO: VERIFY_FROM_DOCS` |
| min order | core-concepts.md: larger of `min_base_amount` and `min_quote_amount` (USDC), applies to maker orders | `min_quote_amount` "10.000000" everywhere | `min_notional` = $10 |
| precision | `size_decimals` / `price_decimals` | BTC 5 / 1 → step 0.00001 / tick 0.1 (= docs table) | `amount_step`, `price_step` |
| asset class | RWA table (market-specifications.md, as of 2026-10-22) + `funding_premium_multiplier` (1, 1/2, 1/100 in funding.md) | live FPM integers 100 / 50 / 1 (hundredths) | docs table first, FPM fallback |
| funding period | contract-specifications.md: "each deployed market has a funding period of 1 hour" | hourly rows, timestamps on the hour | no interval rescaling (Arcus / HL are hourly too) |
| `fundings.rate` | `rate` string, `direction` long/short, `timestamp` Unix **seconds**, ≤ 750 rows | rate **unsigned percent**: BTC `value` 0.7069 / index 58 949 = 1.2e-5 = 0.0012 %; `direction: short` rows (DOT 0.0022, XLM 0.0026, ZORA 0.0181) == WS `funding_rate` "-0.0022" / "-0.0026" / "-0.0181" at the same `funding_timestamp` | signed hourly fraction = ±rate/100 (`long` = longs pay = positive) |
| `funding-rates` endpoint | "across venues", `rate` number | Lighter BTC 9.6e-5 = 8 × 1.2e-5 → **8-hour-normalised fraction** | NOT used for the back-test (reference raw only) |
| WS market_stats | `current_funding_rate` (estimate), `funding_rate` (last), `premium` "percentage" | values in percent per hour (BTC "0.0012") | `ws_funding_pct_to_hourly` |
| WS order_book continuity | "check that `begin_nonce` on the current update matches the `nonce` of the previous update"; offset not continuous | snapshot `begin_nonce = 0`, first update `begin_nonce` = snapshot `nonce`; 0 gaps in 908 updates (BTC, NVDA); nonce is ONE engine counter shared by all markets | `lighter_book.py` |
| resubscribe | "resubscribe" on a gap | second `subscribe` → error 30003 "Already Subscribed"; `unsubscribe` → `unsubscribed`, then `subscribe` → fresh snapshot | unsubscribe + subscribe per market |
| error frames | `error: {code, message}`, no `type` | 30003, 30005 "Invalid Channel" | logged, never fatal |
| keepalive | one frame per 2 min; WS ping frames do NOT count toward 200 msgs/min, `{"type":"ping"}` does | native ping RTT 154 ms | `ping_interval=20`, never JSON ping |
| WS limits | 50 conns / 1000 subs / 200 client msgs per minute per IP; `/stream` costs REST weight 90 | — | one connection for all markets |
| REST limit | Standard / anonymous: 60 requests per rolling minute | — | 1.1 s pacing |

## Fee tiers (trading/trading-fees.md, developers/reference/account-types.md)

| Tier | maker | taker | taker latency | maker latency | cancel/modify | t27u brief |
|---|---|---|---|---|---|---|
| Standard (default) | 0 | 0 | 300 ms | 0 ms | 300 ms | ✅ 0/0 + 300 ms (the bump applies to TAKER and cancel/modify, NOT to makers); 1 bp on TWAP/advanced/RFQ |
| Premium/Advanced, 0 LIT | 0.40 bp | 2.80 bp | 140 ms | 0 ms | 0 ms (cancels + post-only no extra latency) | ✅ 0.4/2.8 + 140 ms; staking discounts down to 0.28/1.96 bp at 500k LIT |
| Plus | 0.5 bp | 0.5 bp | 300 ms | 0 ms | 300 ms | not in brief |

Per-market API `maker_fee` / `taker_fee` = "0.0000" on every perp (unit undocumented; consistent with Standard 0/0).

## Discrepancies / surprises vs. the brief

1. **Region block**: the plain mainnet WS returns HTTP 400 (code 20558, restricted jurisdiction) from a US IP; the documented
   `?readonly=true` URL works and is the default here. Whether Tokyo is restricted for *trading* — [待实测确认] (run the curl
   check in the VPS commands); read-only market data works either way.
2. **Snapshot `begin_nonce` = 0** (not the previous nonce) — continuity starts at the snapshot's `nonce`. The nonce is a global
   engine counter: per-market streams skip numbers, so "nonce + 1" checks would be wrong; only `begin_nonce == prev nonce` is valid.
3. **Funding sign / unit**: REST `rate` is unsigned percent with a separate `direction`; `timestamp` is in seconds (WS
   `funding_timestamp` is ms). Resolution 0.0001 % per hour (0.876 %/yr). `/funding-rates` returns an 8h-normalised fraction.
4. **Arcus maker fee is not 0 for crypto**: tier-0 maker is 0 only for equities; BTC/ETH/SOL maker = 1.5 bp (taker 4.5 bp). Cost tier
   a) "Arcus maker 0 + Lighter Standard 0 = 2.0 / 4.0 bps" is exact for equities; for BTC/ETH/SOL it is 5.0 / 7.0 bps.
5. **Quote currencies**: Arcus prices in USD (`quoteAsset`), collateral USDG; HL USDC collateral with USDT-denominated core oracles
   (quanto); Entropy io collateralToken 0 = USDC; Lighter USDC. Live: Arcus crypto oracles sit **11–15 bps below** HL core and
   Lighter, while HL ≈ Lighter (±3 bps) → Lighter's crypto index likely tracks the same (USDT-referenced) sources as HL [待实测确认].
6. **SNDK on Lighter was relisted** (market 11649 created 2026-11-20; old market 139 `SNDK_DELISTED` inactive) → only 242 h of
   Lighter SNDK funding. HL io history is short for GOOGL 146 h, MU 242 h, META 290 h, INTC 314 h, CRCL 649 h, AAPL 671 h.
7. **DRAM** is an `index` on Lighter (docs table) but EQUITIES on Arcus; grouped as US equity/ETF/index either way.
8. **Lighter max vs default leverage** differ (BTC 50x max, 20x default; NVDA 20x / 15x) — capital uses max (min IMF), like HL `maxLeverage`.
9. **RWA funding floor**: RWA `base_interest_rate` 0.0032 %/8h → payments floor at 0.0004 %/h (3.5 %/yr) when the premium is inside
   the small clamp (FundingPremiumMultiplier 1/2 for RWA).
10. The trade channel is subscribed but only counted: the repo's static guard restricts the trade tape to the PR #1.6 modules, and
    the Lighter trade payload carries account ids / fees we do not need for Sprint 3A.

## Open items — [待实测确认] / TODO: VERIFY_FROM_DOCS

* `multiplier` meaning (all 1.0) — `# TODO: VERIFY_FROM_DOCS`.
* Unit of per-market API `maker_fee` / `taker_fee` (all "0.0000").
* Entropy io oracle denomination (USD vs USDT).
* Lighter crypto index quote reference (USDT vs USD) — implied by the +11–15 bp gap to Arcus.
* Tokyo VPS: Lighter WS without `readonly=true` (region status) and real latency to all three venues.
* Lighter Premium taker 140 ms / Standard 300 ms "speed bump": effect on adverse selection must be measured from fills (Phase 1, needs keys — not in this sprint).
* Name variants (1000PEPE/KPEPE, TENCENT/TCNT, OPENAI/OAI …) deliberately NOT merged.
