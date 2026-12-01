> For the complete documentation index, see [llms.txt](https://docs.lighter.xyz/llms.txt). Markdown versions of documentation pages are available by appending `.md` to page URLs; this page is available as [Markdown](https://docs.lighter.xyz/developers/getting-started/environments.md). Agents can also search and read this documentation through its [MCP server](https://docs.lighter.xyz/~gitbook/mcp).

# Environments & endpoints

Base URLs, chain IDs and contract addresses for mainnet and testnet.

| Item                      | Mainnet                                    | Testnet                                                    |
| ------------------------- | ------------------------------------------ | ---------------------------------------------------------- |
| REST base URL             | `https://mainnet.zklighter.elliot.ai`      | `https://api.testnet.lighter.xyz`                          |
| REST API prefix           | `/api/v1/`                                 | `/api/v1/`                                                 |
| WebSocket                 | `wss://mainnet.zklighter.elliot.ai/stream` | `wss://api.testnet.lighter.xyz/stream`                     |
| L2 chain ID (for signing) | `304`                                      | `300`                                                      |
| L1 chain                  | Ethereum (`1`)                             | Ethereum Sepolia (`11155111`)                              |
| Web app                   | [app.lighter.xyz](https://app.lighter.xyz) | [testnet.app.lighter.xyz](https://testnet.app.lighter.xyz) |
| Explorer API              | `https://explorer.elliot.ai/api/`          | `https://explorerapi.testnet.lighter.xyz/api/`             |
| Deposit bridge API        | `https://bridge.lighter.xyz`               | –                                                          |

{% hint style="warning" %}
**Chain ID must match the environment**

The chain ID you pass to the signer must match the environment you send to. A transaction signed for `304` will be rejected by testnet, and vice versa.
{% endhint %}

{% hint style="info" %}
**Lighter on Robinhood Chain**

Lighter on Robinhood Chain is a separate exchange with its own endpoints (`api.rh.lighter.xyz`) and chain ID (`466324`). See [Lighter on Robinhood Chain](https://docs.lighter.xyz/developers/robinhood-chain/overview.md).
{% endhint %}

## Ethereum contracts (mainnet)

| Contract        | Address                                      |
| --------------- | -------------------------------------------- |
| ZkLighter       | `0x3B4D794a66304F130a4Db8F2551B0070dfCf5ca7` |
| L1CoreMessaging | `0x183ef7195d443a3dA7EC1d7003BaCa1ff490757D` |
| USDC            | `0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48` |

ZkLighter holds platform collateral and handles deposits, `withdrawPendingBalance` and read calls. The L1 Priority Transactions `createOrder`, `cancelAllOrders`, `withdraw`, `changePubKey` and `burnShares` are sent to L1CoreMessaging; calling them on ZkLighter reverts. See [Priority Transactions](https://docs.lighter.xyz/developers/reference/priority-transactions.md).

## Ethereum contracts (testnet, Sepolia)

| Contract        | Address                                      |
| --------------- | -------------------------------------------- |
| ZkLighter       | `0x8097184DC3855088d3FC70D1573aaB68b8B0bec5` |
| L1CoreMessaging | `0x3c2e94e027194142b47D6A28C644bdFB670133eA` |
| USDC (test)     | `0x3A89B754Db3a1DD32c84E79823B2A75b5e4c5D6f` |
| Faucet          | `0x9CE4bd0fAA329431357A51063cB3d4DB3bFA2b78` |

{% hint style="warning" %}
**Testnet contracts change on every hard reset**

A testnet hard reset redeploys these contracts and wipes all accounts, API keys and balances. Read the current addresses from `GET https://api.testnet.lighter.xyz/api/v1/layer1BasicInfo` (`contract_addresses`) instead of hard-coding them, and after a reset re-run the faucet and register your API keys again.
{% endhint %}

Testnet uses the same split between ZkLighter and L1CoreMessaging as mainnet.

On both environments, `GET /api/v1/layer1BasicInfo` returns the L1CoreMessaging address as the `L1CoreMessagingContract` entry in `contract_addresses`.

The testnet faucet gives test USDC and LIT but no ETH. Get Sepolia ETH for gas from a public Sepolia faucet.

## Read-only WebSocket for restricted regions

Clients in restricted regions can still read market data:

```
wss://mainnet.zklighter.elliot.ai/stream?readonly=true
```

## Latency & colocation

For the lowest latency, run in **AWS Tokyo `ap-northeast-1`, AZ `apne1-az4`**. Premium/Advanced accounts on the top staking tier can request direct access that skips AWS CloudFront via the [#support](https://discord.com/channels/987399783985590322/1383469922943766608) Discord channel.

## Quick smoke test

```shell
# All markets with decimals and minimums
curl "https://mainnet.zklighter.elliot.ai/api/v1/orderBookDetails"

# System config (integrator fee caps, pool indexes)
curl "https://mainnet.zklighter.elliot.ai/api/v1/systemConfig"
```


---

# Agent Instructions
This documentation is published with GitBook. GitBook is the documentation platform designed so that both humans and AI agents can read, navigate, and reason over technical content effectively. Learn more at gitbook.com.

## Querying This Documentation
If you need additional information that is not directly available in this page, you can query the documentation by asking a question.

Perform an HTTP GET request on the following URL with the `ask` and `goal` query parameters:

```
GET https://docs.lighter.xyz/developers/getting-started/environments.md?ask=<question>&goal=<user_goal>
```

`ask` is the immediate question: it should be specific, self-contained, and written in natural language.
`goal` is what the user is ultimately trying to achieve, the reason they need the answer. Sharing it helps GitBook give you a better, more relevant answer. A goal is most helpful when it describes the outcome the user wants rather than restating the question. For example, with `ask=how do I create an API token`, a goal like `automate deployments from our CI pipeline` lets GitBook tailor the answer to that use case.

The response will contain a direct answer to the question and relevant excerpts and sources from the documentation.

Use this mechanism when the answer is not explicitly present in the current page, you need clarification or additional context, or you want to retrieve related documentation sections.
