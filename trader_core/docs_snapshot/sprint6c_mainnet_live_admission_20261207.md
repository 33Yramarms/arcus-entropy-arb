# Sprint 6C: mainnet mode comparison + controlled live admission (2026-12-07)

## Fee inputs
- Arcus maker 1.5 bps and Lighter taker 0 bps are USER-PROVIDED (t48u), in `presets.MAINNET_USER_*_FEE_BPS`.
- Arcus maker is consistent with the public mainnet `GET /v1/markets` BTC-USD `effectiveMakerFeePpm = 150`
  (150 ppm = 1.5 bps), seen 2026-12-07.
- Lighter taker is consistent with the public mainnet `orderBookDetails` BTC `taker_fee = "0.0000"`. The unit and tier
  semantics of that raw field are unconfirmed: TODO: VERIFY_FROM_DOCS.
- The Arcus taker leg (DUAL_TAKER) uses the registry tier (4.5 bps, `effectiveTakerFeePpm = 450`).

## Keyless mainnet shadow smoke (`--modes all --duration-s 20`, `env -i`)
- Orders: 0 venue orders. 1 intended order was logged: an Arcus POST_ONLY BUY at the Arcus best bid (maker_a_taker_b).
- max_mid_diff_bps: 3.29 over 17 mid samples. CROSS_VENUE_MID_DIVERGENCE rejects: 0. Breaker-would-reject samples: 0.
- Theoretical round-trip wear (q = $15, 17 samples each):
  - DUAL_TAKER: min 13.39, avg 14.30, max 15.81 bps.
  - MAKER_A_TAKER_B: min 5.68, avg 7.50, max 8.23 bps.
- Maker-leg assumption: shadow cannot fill a resting maker order, so maker wear is theoretical. It assumes a fill at
  the quoted Arcus touch, the 0.5 bps adverse-selection placeholder, and a Lighter taker VWAP hedge.

## Live admission
- No live mainnet run was made from the dev box. The live script is offline-tested only.
