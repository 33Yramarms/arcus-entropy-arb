> For the complete documentation index, see [llms.txt](https://docs.lighter.xyz/llms.txt). Markdown versions of documentation pages are available by appending `.md` to page URLs; this page is available as [Markdown](https://docs.lighter.xyz/api/transactions/sendtx.md). Agents can also search and read this documentation through its [MCP server](https://docs.lighter.xyz/~gitbook/mcp).

# sendTx

You need to sign the transaction body before sending it to the server. More details can be found here: <https://docs.lighter.xyz/developers>

```json
{"openapi":"3.0.0","info":{"title":"Lighter API","version":"1.0.0"},"tags":[{"name":"transactions"}],"servers":[{"url":"https://mainnet.zklighter.elliot.ai","description":"Lighter mainnet"},{"url":"https://api.testnet.lighter.xyz","description":"Lighter testnet"},{"url":"https://api.rh.lighter.xyz","description":"Lighter on Robinhood Chain mainnet"},{"url":"https://api.rh-testnet.lighter.xyz","description":"Lighter on Robinhood Chain testnet"}],"paths":{"/api/v1/sendTx":{"post":{"summary":"sendTx","operationId":"sendTx","tags":["transactions"],"description":"You need to sign the transaction body before sending it to the server. More details can be found here: https://docs.lighter.xyz/developers","parameters":[],"requestBody":{"required":true,"content":{"application/x-www-form-urlencoded":{"schema":{"$ref":"#/components/schemas/ReqSendTx"}}}},"responses":{"200":{"description":"A successful response.","content":{"application/json":{"schema":{"$ref":"#/components/schemas/RespSendTx"}}}},"400":{"description":"Bad request","content":{"application/json":{"schema":{"$ref":"#/components/schemas/ResultCode"}}}}}}}},"components":{"schemas":{"ReqSendTx":{"type":"object","properties":{"tx_type":{"type":"integer","format":"uint8","description":"Numeric transaction type returned by the signer."},"tx_info":{"type":"string","description":"Signed transaction object serialized as a JSON string. Pass the tx_info string returned by the signer unchanged; its fields depend on tx_type."},"price_protection":{"type":"boolean","default":true}},"title":"ReqSendTx","required":["tx_type","tx_info"]},"RespSendTx":{"type":"object","properties":{"code":{"type":"integer","format":"int32"},"message":{"type":"string"},"tx_hash":{"type":"string"},"predicted_execution_time_ms":{"type":"integer","format":"int64"},"volume_quota_remaining":{"type":"integer","format":"int64"},"remaining_send_tx":{"type":"integer","format":"int64","description":"Remaining sendTx requests in the current per-minute bucket. Only returned for Premium accounts; omitted otherwise."}},"title":"RespSendTx","required":["code","tx_hash","predicted_execution_time_ms"],"description":"Fields with zero or empty values may be omitted; handle optional properties when decoding responses."},"ResultCode":{"type":"object","properties":{"code":{"type":"integer","format":"int32"},"message":{"type":"string"}},"title":"ResultCode","required":["code"]}}}}
```


---

# Agent Instructions
This documentation is published with GitBook. GitBook is the documentation platform designed so that both humans and AI agents can read, navigate, and reason over technical content effectively. Learn more at gitbook.com.

## Querying This Documentation
If you need additional information that is not directly available in this page, you can query the documentation by asking a question.

Perform an HTTP GET request on the following URL with the `ask` and `goal` query parameters:

```
GET https://docs.lighter.xyz/api/transactions/sendtx.md?ask=<question>&goal=<user_goal>
```

`ask` is the immediate question: it should be specific, self-contained, and written in natural language.
`goal` is what the user is ultimately trying to achieve, the reason they need the answer. Sharing it helps GitBook give you a better, more relevant answer. A goal is most helpful when it describes the outcome the user wants rather than restating the question. For example, with `ask=how do I create an API token`, a goal like `automate deployments from our CI pipeline` lets GitBook tailor the answer to that use case.

The response will contain a direct answer to the question and relevant excerpts and sources from the documentation.

Use this mechanism when the answer is not explicitly present in the current page, you need clarification or additional context, or you want to retrieve related documentation sections.
