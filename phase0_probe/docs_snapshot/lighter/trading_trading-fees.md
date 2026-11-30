> For the complete documentation index, see [llms.txt](https://docs.lighter.xyz/llms.txt). Markdown versions of documentation pages are available by appending `.md` to page URLs; this page is available as [Markdown](https://docs.lighter.xyz/trading/trading-fees.md). Agents can also search and read this documentation through its [MCP server](https://docs.lighter.xyz/~gitbook/mcp).

# Trading Fees

For both perpetual futures and spot markets, Standard Accounts pay no maker or taker fees on regular orders. Standard Accounts pay 1 bp (0.01%) on TWAP/advanced orders and RFQ. [Binary options](https://docs.lighter.xyz/trading/binary-options/fee-structure.md) have a separate fee model. Plus and Premium/Advanced Accounts are subject to maker and taker fees. Premium/Advanced Accounts can receive fee discounts by staking LIT.

### Account Types

#### Standard Account (Default)

* Fees: 0 maker / 0 taker on regular perpetual and spot orders; 1 bp on TWAP/advanced orders and RFQ
* Taker latency: 300ms
* Maker latency: 0ms
* Cancel/Modify latency: 300ms
* Sub-accounts: create up to 4
  * Sub accounts cannot be deleted.

#### Premium/Advanced Accounts (Opt-In) — **Subject to Staking-based Fee Tiers**

For Premium/Advanced Accounts, all order cancelations and Post Only order placements are not subject to any additional latency. For this account type, please consider the [volume quota program](https://docs.lighter.xyz/developers/reference/volume-quota).

<table><thead><tr><th width="126.85546875">Staked LIT</th><th width="136.8671875">Maker/Taker Fee Discount</th><th width="111.671875">Maker Fee</th><th width="105.89453125">Taker Fee</th><th width="140.15234375">Taker Latency</th></tr></thead><tbody><tr><td>0</td><td></td><td>0.0040%</td><td>0.0280%</td><td>140 ms</td></tr><tr><td>1,000</td><td>2.5%</td><td>0.0039%</td><td>0.0273%</td><td>140 ms</td></tr><tr><td>3,000</td><td>5%</td><td>0.0038%</td><td>0.0266%</td><td>140 ms</td></tr><tr><td>10,000</td><td>10%</td><td>0.0036%</td><td>0.0252%</td><td>140 ms</td></tr><tr><td>30,000</td><td>15%</td><td>0.0034%</td><td>0.0238%</td><td>140 ms</td></tr><tr><td>100,000</td><td>20%</td><td>0.0032%</td><td>0.0224%</td><td>140 ms</td></tr><tr><td>300,000</td><td>25%</td><td>0.0030%</td><td>0.0210%</td><td>140 ms</td></tr><tr><td>500,000</td><td>30%</td><td>0.0028%</td><td>0.0196%</td><td>140 ms</td></tr></tbody></table>

#### Plus Accounts (Opt-In) — Suitable for latency-insensitive users, looking to get increased rate limits.

This tier can be enabled using the `changeAccountTier` endpoint via API or switched to via account type on the app.

| Maker/Taker Fee | Taker Latency | Cancel/Modify Latency | Maker Latency | sendTx/sendTxBatch per minute | Read-only weighted requests per minute | Sub-accounts |
| --------------- | ------------- | --------------------- | ------------- | ----------------------------- | -------------------------------------- | ------------ |
| 0.5bps          | 300 ms        | 300 ms                | 0 ms          | 4000                          | 24000                                  | 16           |

***

### Fee Discounts for Premium/Advanced Accounts via Staking

All Premium/Advanced Account fees will be eligible for staking discounts. Staking discounts will be applied at the L1 address level, where the total staked LIT is calculated as the combined stake across the main account and all associated sub-accounts.

As a result, the main account and its sub-accounts will share the same staking tier, determined by the aggregated LIT stake.

#### Rate Limits Considerations

We’ll adjust rate limits so users can consolidate activity through subaccounts without downside.

Users can also link addresses through contacting the Lighter team to share a single tier based on total staked LIT. In-app wallet linking is coming soon.


---

# Agent Instructions
This documentation is published with GitBook. GitBook is the documentation platform designed so that both humans and AI agents can read, navigate, and reason over technical content effectively. Learn more at gitbook.com.

## Querying This Documentation
If you need additional information that is not directly available in this page, you can query the documentation by asking a question.

Perform an HTTP GET request on the following URL with the `ask` and `goal` query parameters:

```
GET https://docs.lighter.xyz/trading/trading-fees.md?ask=<question>&goal=<user_goal>
```

`ask` is the immediate question: it should be specific, self-contained, and written in natural language.
`goal` is what the user is ultimately trying to achieve, the reason they need the answer. Sharing it helps GitBook give you a better, more relevant answer. A goal is most helpful when it describes the outcome the user wants rather than restating the question. For example, with `ask=how do I create an API token`, a goal like `automate deployments from our CI pipeline` lets GitBook tailor the answer to that use case.

The response will contain a direct answer to the question and relevant excerpts and sources from the documentation.

Use this mechanism when the answer is not explicitly present in the current page, you need clarification or additional context, or you want to retrieve related documentation sections.
