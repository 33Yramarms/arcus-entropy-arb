> For the complete documentation index, see [llms.txt](https://docs.lighter.xyz/llms.txt). Markdown versions of documentation pages are available by appending `.md` to page URLs; this page is available as [Markdown](https://docs.lighter.xyz/api/funding/fundings.md). Agents can also search and read this documentation through its [MCP server](https://docs.lighter.xyz/~gitbook/mcp).

# fundings

Get fundings. At most 750 funding entries are returned per call. `count_back` indicates the number of fundings you would like to be returned, starting from `start_timestamp`, if set to 0, all fundings will be returned.

```json
{"openapi":"3.0.0","info":{"title":"Lighter API","version":"1.0.0"},"tags":[{"name":"funding"}],"servers":[{"url":"https://mainnet.zklighter.elliot.ai","description":"Lighter mainnet"},{"url":"https://api.testnet.lighter.xyz","description":"Lighter testnet"},{"url":"https://api.rh.lighter.xyz","description":"Lighter on Robinhood Chain mainnet"},{"url":"https://api.rh-testnet.lighter.xyz","description":"Lighter on Robinhood Chain testnet"}],"paths":{"/api/v1/fundings":{"get":{"summary":"fundings","operationId":"fundings","tags":["funding"],"description":"Get fundings. At most 750 funding entries are returned per call. `count_back` indicates the number of fundings you would like to be returned, starting from `start_timestamp`, if set to 0, all fundings will be returned.","parameters":[{"name":"market_id","in":"query","required":true,"schema":{"type":"integer","format":"int16"},"description":"Public market identifier returned by orderBooks or events."},{"name":"resolution","in":"query","required":true,"schema":{"type":"string","enum":["1h","1d"]},"description":"Time interval for each returned data point. Allowed values: 1h, 1d."},{"name":"start_timestamp","in":"query","required":true,"schema":{"type":"integer","format":"int64","minimum":0,"maximum":5000000000000},"description":"Inclusive start of the requested time range, as a Unix timestamp in milliseconds. These history endpoints also accept Unix seconds."},{"name":"end_timestamp","in":"query","required":true,"schema":{"type":"integer","format":"int64","minimum":0,"maximum":5000000000000},"description":"End of the requested time range, as a Unix timestamp in milliseconds. These history endpoints also accept Unix seconds."},{"name":"count_back","in":"query","required":true,"schema":{"type":"integer","format":"int64"},"description":"Backward-window sizing hint when start_timestamp is 0. An explicit start/end range takes precedence; this is not a strict limit on response length."}],"responses":{"200":{"description":"A successful response.","content":{"application/json":{"schema":{"$ref":"#/components/schemas/Fundings"}}}},"400":{"description":"Bad request","content":{"application/json":{"schema":{"$ref":"#/components/schemas/ResultCode"}}}}}}}},"components":{"schemas":{"Fundings":{"type":"object","properties":{"code":{"type":"integer","format":"int32"},"message":{"type":"string"},"resolution":{"type":"string"},"fundings":{"type":"array","items":{"$ref":"#/components/schemas/Funding"}}},"title":"Fundings","required":["code","resolution","fundings"]},"Funding":{"type":"object","properties":{"timestamp":{"type":"integer","format":"int64","description":"Unix timestamp in seconds."},"value":{"type":"string"},"rate":{"type":"string"},"direction":{"type":"string","enum":["long","short"]}},"title":"Funding","required":["timestamp","value","rate","direction"]},"ResultCode":{"type":"object","properties":{"code":{"type":"integer","format":"int32"},"message":{"type":"string"}},"title":"ResultCode","required":["code"]}}}}
```


---

# Agent Instructions
This documentation is published with GitBook. GitBook is the documentation platform designed so that both humans and AI agents can read, navigate, and reason over technical content effectively. Learn more at gitbook.com.

## Querying This Documentation
If you need additional information that is not directly available in this page, you can query the documentation by asking a question.

Perform an HTTP GET request on the following URL with the `ask` and `goal` query parameters:

```
GET https://docs.lighter.xyz/api/funding/fundings.md?ask=<question>&goal=<user_goal>
```

`ask` is the immediate question: it should be specific, self-contained, and written in natural language.
`goal` is what the user is ultimately trying to achieve, the reason they need the answer. Sharing it helps GitBook give you a better, more relevant answer. A goal is most helpful when it describes the outcome the user wants rather than restating the question. For example, with `ask=how do I create an API token`, a goal like `automate deployments from our CI pipeline` lets GitBook tailor the answer to that use case.

The response will contain a direct answer to the question and relevant excerpts and sources from the documentation.

Use this mechanism when the answer is not explicitly present in the current page, you need clarification or additional context, or you want to retrieve related documentation sections.
