# Sprint 5C5: Lighter trade fee scale and smoke poll tuning

Recorded 2026-12-02 (America/Los_Angeles). Public docs + operator-reported RH
testnet numbers only. This box did not send authenticated or order requests
and did not GET any real user address.

## Official Trade fields used (already in the repo extract)

Source: `lighter_openapi_account_orders_extract_20261202.txt` (official OpenAPI
`Trade`). Fields used by the parser / fixture:

* `trade_id` (int64), `trade_id_str` (string)
* `size`, `price`, `usd_amount` (strings)
* `ask_account_id`, `bid_account_id` (int64)
* `is_maker_ask` (boolean): true iff the *ask* was the maker
* `taker_fee`, `maker_fee` (int32) — present on Trade; not in the OpenAPI
  `required` list, so empty/missing is treated as fee `0`
* `ask_account_pnl`, `bid_account_pnl` (strings). Official prose:
  `ask_account_pnl` is realized PnL for the queried account when reducing a
  long (or a spot position); `bid_account_pnl` when reducing a short
* `ask_client_id` / `ask_client_id_str`, `bid_client_id` / `bid_client_id_str`
* `timestamp`, `market_id`, `type`, `market_symbol`

Official Order `integrator_taker_fee` / `integrator_maker_fee` prose (same
extract): "Fee rate in millionths (100 = 1 bp). Encoded as a string on Order;
Trade uses an integer." That is a *rate* of 1e-6 (350 = 3.5 bps), not a
USD micro-unit.

No field names were invented. `integrator_*` fees are official but are not
the account's trade fee; they are not used for `FillReport.fee_usd`.

## Maker / taker selection (`our_trade_is_maker`)

When `account_index` is provided:

* `ask_account_id` matches us → `is_maker = bool(is_maker_ask)`
* `bid_account_id` matches us → `is_maker = not bool(is_maker_ask)`

Then `parse_trades` uses `maker_fee` if we are maker, else `taker_fee`.

**Ambiguous case:** if `account_index` is omitted, or matches neither
`ask_account_id` nor `bid_account_id`, maker/taker cannot be determined from
the official fields. The helper returns False (taker) — the historic default
— and `taker_fee` is applied (or `0` if empty). Callers that must not guess
should pass a known `account_index`. A self-trade (same account on both
sides) is resolved as the ask side first.

## Verified fee formula

```
fee_usd = Decimal(usd_amount) * Decimal(raw_fee) / Decimal(1_000_000)
```

Empty / `None` `usd_amount` or `raw_fee` → `Decimal("0")`. The fee does
**not** use `size * price`; official `usd_amount` is the notional.

### Empirical evidence (operator, Lighter RH testnet, 2026-12-02)

The operator message concatenated some fields (`trade_id
10000006421000000643usd_amount` … `19.614738taker_fee=350ask_account_pnl=…`).
Those tokens are **not** treated as a parseable official `trade_id`. The
fixture uses placeholder ids `9000000000000000001` / `9000000000000000002`
and fake account indices `1001` (ours) / `2002` (counterparty). `size` and
`price` were not in the message; the fixture uses placeholders `1` / `1` so
`FillReport` can be built. The live numbers used as-is:

* two BTC fills, `usd_amount` `19.620480` and `19.614738`
* `taker_fee = 350` on each
* `ask_account_pnl = -0.005742` (reported once; placed on the reconstructed
  closing / ask-side fill, which is the official field for reducing a long)
* account USDC `500.000000` → `499.980525`

Exact fees from the formula:

* `19.620480 * 350 / 1_000_000 = 0.006867168`
* `19.614738 * 350 / 1_000_000 = 0.0068651583`
* sum `= 0.0137323263`

The operator's rounded display `0.00686717 + 0.00686516 = 0.01373233` matches
those values to 8 decimal places. Adding the realized pnl:

* `0.0137323263 + 0.005742 = 0.0194743263`

Observed USDC debit: `500.000000 - 499.980525 = 0.019475`. Residual versus
the exact fee+pnl reconstruction is `0.0000006737`, consistent with a 6
decimal-place collateral rounding (the operator wrote `≈ 0.019475`). The
parser stores the exact Decimal fees; it does not force a 6dp round to match
the balance.

The side reconstruction (first fill: we are bid / taker because
`is_maker_ask=true`; second fill: we are ask / taker because
`is_maker_ask=false`) is for parser wiring only. The message confirmed
`taker_fee=350` but did not include the live `is_maker_ask` bits or
account ids.

## Smoke poll tuning

`--test-dms-kill` post-window poll timeout: **30s → 90s** (interval still
0.5s). Covers the later RH observation of a ~60s background cancel-scan
cycle plus ~15s read-index lag. The 5C4 13s `transaction_time` lag remains
covered. Post-place OPEN poll stays **8s**.

`--phase 3` order terminal-state polls (open FILLED, close/flatten
terminal): **8s → 20s**, as a new constant `PHASE3_ORDER_POLL_TIMEOUT_MS`,
split from `POLL_TIMEOUT_MS`. Position short polls stay **8s**. This avoids
leaving a filled Lighter close in OMS `SUBMITTING` while
accountActive/Inactive indexes lag.

## Remaining TODOs (unchanged)

* `AccountPosition.sign` convention is still `# TODO: VERIFY_FROM_DOCS`
  (`qty = sign * position` with `sign ∈ {-1,0,1}`).
* `VENUE_COLLATERAL[LIGHTER]` remains `"USDC"` for OMS/risk/peg vs Arcus USDG.
* Phase 0 remains frozen.
