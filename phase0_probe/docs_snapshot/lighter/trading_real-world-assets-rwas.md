> For the complete documentation index, see [llms.txt](https://docs.lighter.xyz/llms.txt). Markdown versions of documentation pages are available by appending `.md` to page URLs; this page is available as [Markdown](https://docs.lighter.xyz/trading/real-world-assets-rwas.md). Agents can also search and read this documentation through its [MCP server](https://docs.lighter.xyz/~gitbook/mcp).

# Real World Assets (RWAs)

RWAs are tradeable 24/7 and include commodities, equities, and fixed income markets. The Experimental Liquidity Provider (XLP) previously served as the primary liquidity provider for these markets. The Lighter Liquidity Provider (LLP) now manages liquidity and handles liquidations. RWAs are subject to liquidations in the same manner as all other markets on the exchange.

#### Leverage

Leverage does not change outside trading hours. A 10× long position on Gold (XAU) remains unchanged, and there is no requirement to reduce exposure. However, price volatility may increase at market open.

#### Pricing

Outside the underlying's trading hours, external prices can become stale and pricing switches to the price derived from the order book. Markets with an enabled price cap limit that internal price relative to the last oracle price. See [Internal Pricing Mechanism](https://docs.lighter.xyz/trading/internal-pricing-mechanism.md) for the methodology and cap exceptions.

#### Market structure

Most RWA markets support both isolated and cross margin. H100, GEV and TUR30 are isolated-only (`market_config.market_margin_mode = 1`). Check `market_margin_mode` in `orderBookDetails` for the current setting.

#### Corporate actions

Open equity and ETF perp positions are not adjusted for stock splits or other corporate actions. Affected markets are delisted and settled before the change takes effect. See [Corporate Actions](https://docs.lighter.xyz/trading/real-world-assets-rwas/corporate-actions.md).


---

# Agent Instructions
This documentation is published with GitBook. GitBook is the documentation platform designed so that both humans and AI agents can read, navigate, and reason over technical content effectively. Learn more at gitbook.com.

## Querying This Documentation
If you need additional information that is not directly available in this page, you can query the documentation by asking a question.

Perform an HTTP GET request on the following URL with the `ask` and `goal` query parameters:

```
GET https://docs.lighter.xyz/trading/real-world-assets-rwas.md?ask=<question>&goal=<user_goal>
```

`ask` is the immediate question: it should be specific, self-contained, and written in natural language.
`goal` is what the user is ultimately trying to achieve, the reason they need the answer. Sharing it helps GitBook give you a better, more relevant answer. A goal is most helpful when it describes the outcome the user wants rather than restating the question. For example, with `ask=how do I create an API token`, a goal like `automate deployments from our CI pipeline` lets GitBook tailor the answer to that use case.

The response will contain a direct answer to the question and relevant excerpts and sources from the documentation.

Use this mechanism when the answer is not explicitly present in the current page, you need clarification or additional context, or you want to retrieve related documentation sections.
