# Kraken public REST — Get Ticker Information (excerpt, fetched 2026-12-01)

Source: https://docs.kraken.com/api/docs/rest-api/get-ticker-information (OpenAPI `GET /public/Ticker`,
server `https://api.kraken.com/0`, `security: []` = public, no key).

Query: `pair` (optional, comma separated). Response `{"error": [...], "result": {<pair>: AssetTickerInfo}}`.

AssetTickerInfo (all prices are strings):
- `a` Ask `[<price>, <whole lot volume>, <lot volume>]`
- `b` Bid `[<price>, <whole lot volume>, <lot volume>]`
- `c` Last trade closed `[<price>, <lot volume>]`
- `v` Volume `[<today>, <last 24 hours>]`, `p` VWAP `[<today>, <last 24 hours>]`, `t` trades, `l` low, `h` high,
  `o` today's opening price.

Default (no `assetVersion`): pair keys use the INTERNAL format (e.g. `XXBTZUSD`).

Live check from the box, 2026-12-01 (`?pair=USDCUSD,USDTUSD` and `?pair=USDGUSD`):
- result keys `USDCUSD`, `USDTZUSD` (AssetPairs: altname `USDTUSD`, wsname `USDT/USD`), `USDGUSD`
- e.g. USDCUSD a=["0.99980000",...] b=["0.99970000",...]; USDTZUSD a=["0.99874000",...] b=["0.99873000",...];
  USDGUSD a=["1.00000000",...] b=["0.99990000",...]
