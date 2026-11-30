> For the complete documentation index, see [llms.txt](https://docs.lighter.xyz/llms.txt). Markdown versions of documentation pages are available by appending `.md` to page URLs; this page is available as [Markdown](https://docs.lighter.xyz/api/orders/orderbooks.md). Agents can also search and read this documentation through its [MCP server](https://docs.lighter.xyz/~gitbook/mcp).

# orderBooks

Get order books metadata.

***

**Response Description:**\
\
1\) **Taker and maker fees** are in percentage.\
2\) **Min base amount:** The minimum amount of base token that can be traded in a single order.\
3\) **Min quote amount:** The amount of quote token that can be traded in a single order.\
4\) **Supported size decimals:** The number of decimal places that can be used for the size of the order.\
5\) **Supported price decimals:** The number of decimal places that can be used for the price of the order.\
6\) **Supported quote decimals:** supported size decimals + supported price decimals.

```json
{"openapi":"3.0.0","info":{"title":"Lighter API","version":"1.0.0"},"tags":[{"name":"orders"}],"servers":[{"url":"https://mainnet.zklighter.elliot.ai","description":"Lighter mainnet"},{"url":"https://api.testnet.lighter.xyz","description":"Lighter testnet"},{"url":"https://api.rh.lighter.xyz","description":"Lighter on Robinhood Chain mainnet"},{"url":"https://api.rh-testnet.lighter.xyz","description":"Lighter on Robinhood Chain testnet"}],"paths":{"/api/v1/orderBooks":{"get":{"summary":"orderBooks","operationId":"orderBooks","tags":["orders"],"description":"Get order books metadata.<hr>**Response Description:**<br><br>1) **Taker and maker fees** are in percentage.<br>2) **Min base amount:** The minimum amount of base token that can be traded in a single order.<br>3) **Min quote amount:** The amount of quote token that can be traded in a single order.<br>4) **Supported size decimals:** The number of decimal places that can be used for the size of the order.<br>5) **Supported price decimals:** The number of decimal places that can be used for the price of the order.<br>6) **Supported quote decimals:** supported size decimals + supported price decimals.","parameters":[{"name":"market_id","in":"query","required":false,"schema":{"type":"integer","format":"int16","default":255},"description":"Public market identifier returned by orderBooks or events."},{"name":"filter","in":"query","required":false,"schema":{"type":"string","enum":["all","spot","perp"],"default":"all"},"description":"Select the records to include using the listed filter values. Allowed values: all, spot, perp."}],"responses":{"200":{"description":"A successful response.","content":{"application/json":{"schema":{"$ref":"#/components/schemas/OrderBooks"}}}},"400":{"description":"Bad request","content":{"application/json":{"schema":{"$ref":"#/components/schemas/ResultCode"}}}}}}}},"components":{"schemas":{"OrderBooks":{"type":"object","properties":{"code":{"type":"integer","format":"int32"},"message":{"type":"string"},"order_books":{"type":"array","items":{"$ref":"#/components/schemas/OrderBook"}}},"title":"OrderBooks","required":["code","order_books"]},"OrderBook":{"type":"object","properties":{"symbol":{"type":"string"},"market_id":{"type":"integer","format":"int64"},"market_type":{"type":"string","enum":["perp","spot","binary_options"]},"base_asset_id":{"type":"integer","format":"int16"},"quote_asset_id":{"type":"integer","format":"int16"},"status":{"type":"string","enum":["inactive","active","in-settlement","waiting-for-settlement","settled"]},"taker_fee":{"type":"string"},"maker_fee":{"type":"string"},"liquidation_fee":{"type":"string"},"min_base_amount":{"type":"string"},"min_quote_amount":{"type":"string"},"supported_size_decimals":{"type":"integer","format":"uint8"},"supported_price_decimals":{"type":"integer","format":"uint8"},"supported_quote_decimals":{"type":"integer","format":"uint8"},"order_quote_limit":{"type":"string"},"is_maker_fee_enabled":{"type":"boolean"},"is_taker_fee_enabled":{"type":"boolean"},"created_at":{"type":"string","description":"Unix timestamp in milliseconds, encoded as a decimal string."},"multiplier":{"type":"string"},"start_timestamp":{"type":"integer","format":"int64","description":"Unix timestamp in milliseconds."},"end_timestamp":{"type":"integer","format":"int64","description":"Unix timestamp in milliseconds."},"open_interest":{"type":"string"},"open_interest_limit":{"type":"string"},"open_interest_usd":{"type":"string"},"outcome":{"type":"integer","format":"int32","enum":[0,1,2]},"operator_account_index":{"type":"integer","format":"int64"},"settlement_cap":{"type":"integer","format":"int32"},"settlement_type":{"type":"integer","format":"int32","enum":[0,1]},"settlement_price":{"type":"integer","format":"int32"},"default_price":{"type":"integer","format":"int32"},"is_frozen":{"type":"boolean"},"market_deployer":{"type":"string","description":"Market deployer identifier, for example lighter."}},"title":"OrderBook","required":["symbol","market_id","market_type","base_asset_id","quote_asset_id","status","taker_fee","is_taker_fee_enabled","maker_fee","is_maker_fee_enabled","liquidation_fee","min_base_amount","min_quote_amount","order_quote_limit","supported_size_decimals","supported_price_decimals","supported_quote_decimals","created_at","multiplier","start_timestamp","end_timestamp","open_interest","outcome","operator_account_index","settlement_cap","settlement_type","settlement_price","default_price","is_frozen","market_deployer"],"description":"Fields with zero or empty values may be omitted; handle optional properties when decoding responses."},"ResultCode":{"type":"object","properties":{"code":{"type":"integer","format":"int32"},"message":{"type":"string"}},"title":"ResultCode","required":["code"]}}}}
```


---

# Agent Instructions
This documentation is published with GitBook. GitBook is the documentation platform designed so that both humans and AI agents can read, navigate, and reason over technical content effectively. Learn more at gitbook.com.

## Querying This Documentation
If you need additional information that is not directly available in this page, you can query the documentation by asking a question.

Perform an HTTP GET request on the following URL with the `ask` and `goal` query parameters:

```
GET https://docs.lighter.xyz/api/orders/orderbooks.md?ask=<question>&goal=<user_goal>
```

`ask` is the immediate question: it should be specific, self-contained, and written in natural language.
`goal` is what the user is ultimately trying to achieve, the reason they need the answer. Sharing it helps GitBook give you a better, more relevant answer. A goal is most helpful when it describes the outcome the user wants rather than restating the question. For example, with `ask=how do I create an API token`, a goal like `automate deployments from our CI pipeline` lets GitBook tailor the answer to that use case.

The response will contain a direct answer to the question and relevant excerpts and sources from the documentation.

Use this mechanism when the answer is not explicitly present in the current page, you need clarification or additional context, or you want to retrieve related documentation sections.
