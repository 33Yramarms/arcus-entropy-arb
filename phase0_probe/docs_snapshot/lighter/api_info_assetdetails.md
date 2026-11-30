> For the complete documentation index, see [llms.txt](https://docs.lighter.xyz/llms.txt). Markdown versions of documentation pages are available by appending `.md` to page URLs; this page is available as [Markdown](https://docs.lighter.xyz/api/info/assetdetails.md). Agents can also search and read this documentation through its [MCP server](https://docs.lighter.xyz/~gitbook/mcp).

# assetDetails

Get asset details for a specific asset or all assets

```json
{"openapi":"3.0.0","info":{"title":"Lighter API","version":"1.0.0"},"tags":[{"name":"info"}],"servers":[{"url":"https://mainnet.zklighter.elliot.ai","description":"Lighter mainnet"},{"url":"https://api.testnet.lighter.xyz","description":"Lighter testnet"},{"url":"https://api.rh.lighter.xyz","description":"Lighter on Robinhood Chain mainnet"},{"url":"https://api.rh-testnet.lighter.xyz","description":"Lighter on Robinhood Chain testnet"}],"paths":{"/api/v1/assetDetails":{"get":{"summary":"assetDetails","operationId":"assetDetails","tags":["info"],"description":"Get asset details for a specific asset or all assets","parameters":[{"name":"asset_id","in":"query","required":false,"schema":{"type":"integer","format":"int16"},"description":"Asset identifier returned by assetDetails; omit to return all supported assets."}],"responses":{"200":{"description":"A successful response.","content":{"application/json":{"schema":{"$ref":"#/components/schemas/AssetDetails"}}}},"400":{"description":"Bad request","content":{"application/json":{"schema":{"$ref":"#/components/schemas/ResultCode"}}}}}}}},"components":{"schemas":{"AssetDetails":{"type":"object","properties":{"code":{"type":"integer","format":"int32"},"message":{"type":"string"},"asset_details":{"type":"array","items":{"$ref":"#/components/schemas/Asset"}}},"title":"AssetDetails","required":["code","asset_details"]},"Asset":{"type":"object","properties":{"asset_id":{"type":"integer","format":"int16"},"symbol":{"type":"string"},"l1_decimals":{"type":"integer","format":"uint8"},"decimals":{"type":"integer","format":"uint8"},"min_transfer_amount":{"type":"string"},"min_withdrawal_amount":{"type":"string"},"margin_mode":{"type":"string","enum":["enabled","disabled","priced_only"],"description":"enabled: asset can be used as margin; disabled: asset cannot be used as margin; priced_only: asset has a witnessed index price and is included in the margin-asset list, but cannot be used as margin."},"index_price":{"type":"string"},"l1_address":{"type":"string"},"global_supply_cap":{"type":"string"},"liquidation_fee":{"type":"string"},"liquidation_threshold":{"type":"string"},"loan_to_value":{"type":"string"},"price_decimals":{"type":"integer","format":"uint8"},"total_supplied":{"type":"string"},"user_supply_cap":{"type":"string"},"liquidation_factor":{"type":"string"},"multiplier":{"type":"string"}},"title":"Asset","required":["asset_id","symbol","l1_decimals","decimals","min_transfer_amount","min_withdrawal_amount","margin_mode","index_price","price_decimals","l1_address","loan_to_value","liquidation_threshold","liquidation_factor","liquidation_fee","global_supply_cap","user_supply_cap","total_supplied","multiplier"]},"ResultCode":{"type":"object","properties":{"code":{"type":"integer","format":"int32"},"message":{"type":"string"}},"title":"ResultCode","required":["code"]}}}}
```


---

# Agent Instructions
This documentation is published with GitBook. GitBook is the documentation platform designed so that both humans and AI agents can read, navigate, and reason over technical content effectively. Learn more at gitbook.com.

## Querying This Documentation
If you need additional information that is not directly available in this page, you can query the documentation by asking a question.

Perform an HTTP GET request on the following URL with the `ask` and `goal` query parameters:

```
GET https://docs.lighter.xyz/api/info/assetdetails.md?ask=<question>&goal=<user_goal>
```

`ask` is the immediate question: it should be specific, self-contained, and written in natural language.
`goal` is what the user is ultimately trying to achieve, the reason they need the answer. Sharing it helps GitBook give you a better, more relevant answer. A goal is most helpful when it describes the outcome the user wants rather than restating the question. For example, with `ask=how do I create an API token`, a goal like `automate deployments from our CI pipeline` lets GitBook tailor the answer to that use case.

The response will contain a direct answer to the question and relevant excerpts and sources from the documentation.

Use this mechanism when the answer is not explicitly present in the current page, you need clarification or additional context, or you want to retrieve related documentation sections.
