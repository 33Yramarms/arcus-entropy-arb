> For the complete documentation index, see [llms.txt](https://docs.lighter.xyz/llms.txt). Markdown versions of documentation pages are available by appending `.md` to page URLs; this page is available as [Markdown](https://docs.lighter.xyz/api/info/exchangestats.md). Agents can also search and read this documentation through its [MCP server](https://docs.lighter.xyz/~gitbook/mcp).

# exchangeStats

Get exchange stats

```json
{"openapi":"3.0.0","info":{"title":"Lighter API","version":"1.0.0"},"tags":[{"name":"info"}],"servers":[{"url":"https://mainnet.zklighter.elliot.ai","description":"Lighter mainnet"},{"url":"https://api.testnet.lighter.xyz","description":"Lighter testnet"},{"url":"https://api.rh.lighter.xyz","description":"Lighter on Robinhood Chain mainnet"},{"url":"https://api.rh-testnet.lighter.xyz","description":"Lighter on Robinhood Chain testnet"}],"paths":{"/api/v1/exchangeStats":{"get":{"summary":"exchangeStats","operationId":"exchangeStats","tags":["info"],"description":"Get exchange stats","responses":{"200":{"description":"A successful response.","content":{"application/json":{"schema":{"$ref":"#/components/schemas/ExchangeStats"}}}},"400":{"description":"Bad request","content":{"application/json":{"schema":{"$ref":"#/components/schemas/ResultCode"}}}}}}}},"components":{"schemas":{"ExchangeStats":{"type":"object","properties":{"code":{"type":"integer","format":"int32"},"message":{"type":"string"},"total":{"type":"integer","format":"int64"},"order_book_stats":{"type":"array","items":{"$ref":"#/components/schemas/OrderBookStats"}},"daily_usd_volume":{"type":"number","format":"double"},"daily_trades_count":{"type":"integer","format":"int64"}},"title":"ExchangeStats","required":["code","total","order_book_stats","daily_usd_volume","daily_trades_count"]},"OrderBookStats":{"type":"object","properties":{"symbol":{"type":"string"},"last_trade_price":{"type":"number","format":"double"},"daily_trades_count":{"type":"integer","format":"int64"},"daily_base_token_volume":{"type":"number","format":"double"},"daily_quote_token_volume":{"type":"number","format":"double"},"daily_price_change":{"type":"number","format":"double"}},"title":"OrderBookStats","required":["symbol","last_trade_price","daily_trades_count","daily_base_token_volume","daily_quote_token_volume","daily_price_change"]},"ResultCode":{"type":"object","properties":{"code":{"type":"integer","format":"int32"},"message":{"type":"string"}},"title":"ResultCode","required":["code"]}}}}
```


---

# Agent Instructions
This documentation is published with GitBook. GitBook is the documentation platform designed so that both humans and AI agents can read, navigate, and reason over technical content effectively. Learn more at gitbook.com.

## Querying This Documentation
If you need additional information that is not directly available in this page, you can query the documentation by asking a question.

Perform an HTTP GET request on the following URL with the `ask` and `goal` query parameters:

```
GET https://docs.lighter.xyz/api/info/exchangestats.md?ask=<question>&goal=<user_goal>
```

`ask` is the immediate question: it should be specific, self-contained, and written in natural language.
`goal` is what the user is ultimately trying to achieve, the reason they need the answer. Sharing it helps GitBook give you a better, more relevant answer. A goal is most helpful when it describes the outcome the user wants rather than restating the question. For example, with `ask=how do I create an API token`, a goal like `automate deployments from our CI pipeline` lets GitBook tailor the answer to that use case.

The response will contain a direct answer to the question and relevant excerpts and sources from the documentation.

Use this mechanism when the answer is not explicitly present in the current page, you need clarification or additional context, or you want to retrieve related documentation sections.
