> For the complete documentation index, see [llms.txt](https://docs.lighter.xyz/llms.txt). Markdown versions of documentation pages are available by appending `.md` to page URLs; this page is available as [Markdown](https://docs.lighter.xyz/api/funding/funding-rates.md). Agents can also search and read this documentation through its [MCP server](https://docs.lighter.xyz/~gitbook/mcp).

# funding-rates

Get funding rates across venues. For real-time funding rates, use the market\_stats WebSocket channel.

```json
{"openapi":"3.0.0","info":{"title":"Lighter API","version":"1.0.0"},"tags":[{"name":"funding"}],"servers":[{"url":"https://mainnet.zklighter.elliot.ai","description":"Lighter mainnet"},{"url":"https://api.testnet.lighter.xyz","description":"Lighter testnet"},{"url":"https://api.rh.lighter.xyz","description":"Lighter on Robinhood Chain mainnet"},{"url":"https://api.rh-testnet.lighter.xyz","description":"Lighter on Robinhood Chain testnet"}],"paths":{"/api/v1/funding-rates":{"get":{"summary":"funding-rates","operationId":"funding-rates","tags":["funding"],"description":"Get funding rates across venues. For real-time funding rates, use the market_stats WebSocket channel.","responses":{"200":{"description":"A successful response.","content":{"application/json":{"schema":{"$ref":"#/components/schemas/FundingRates"}}}},"400":{"description":"Bad request","content":{"application/json":{"schema":{"$ref":"#/components/schemas/ResultCode"}}}}}}}},"components":{"schemas":{"FundingRates":{"type":"object","properties":{"code":{"type":"integer","format":"int32"},"message":{"type":"string"},"funding_rates":{"type":"array","items":{"$ref":"#/components/schemas/FundingRate"}}},"title":"FundingRates","required":["code","funding_rates"]},"FundingRate":{"type":"object","properties":{"market_id":{"type":"integer","format":"int16"},"exchange":{"type":"string","enum":["binance","bybit","hyperliquid","lighter"]},"symbol":{"type":"string"},"rate":{"type":"number","format":"double"}},"title":"FundingRate","required":["market_id","exchange","symbol","rate"]},"ResultCode":{"type":"object","properties":{"code":{"type":"integer","format":"int32"},"message":{"type":"string"}},"title":"ResultCode","required":["code"]}}}}
```


---

# Agent Instructions
This documentation is published with GitBook. GitBook is the documentation platform designed so that both humans and AI agents can read, navigate, and reason over technical content effectively. Learn more at gitbook.com.

## Querying This Documentation
If you need additional information that is not directly available in this page, you can query the documentation by asking a question.

Perform an HTTP GET request on the following URL with the `ask` and `goal` query parameters:

```
GET https://docs.lighter.xyz/api/funding/funding-rates.md?ask=<question>&goal=<user_goal>
```

`ask` is the immediate question: it should be specific, self-contained, and written in natural language.
`goal` is what the user is ultimately trying to achieve, the reason they need the answer. Sharing it helps GitBook give you a better, more relevant answer. A goal is most helpful when it describes the outcome the user wants rather than restating the question. For example, with `ask=how do I create an API token`, a goal like `automate deployments from our CI pipeline` lets GitBook tailor the answer to that use case.

The response will contain a direct answer to the question and relevant excerpts and sources from the documentation.

Use this mechanism when the answer is not explicitly present in the current page, you need clarification or additional context, or you want to retrieve related documentation sections.
