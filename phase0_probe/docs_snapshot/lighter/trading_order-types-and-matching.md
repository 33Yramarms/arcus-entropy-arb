> For the complete documentation index, see [llms.txt](https://docs.lighter.xyz/llms.txt). Markdown versions of documentation pages are available by appending `.md` to page URLs; this page is available as [Markdown](https://docs.lighter.xyz/trading/order-types-and-matching.md). Agents can also search and read this documentation through its [MCP server](https://docs.lighter.xyz/~gitbook/mcp).

# Order Types & Matching

Lighter supports a variety of order types for entering positions, managing risk, and executing advanced trading strategies.

## Standard Orders

### Market Order

A Market Order executes immediately against the best available prices in the order book.

#### Characteristics

* Prioritizes execution over price.
* Takes liquidity from the order book.
* May experience slippage during periods of low liquidity or high volatility.

#### Execution options

* The **Reduce-Only** execution option ensures that changes to the position only move it closer to zero, regardless of whether the position is positive or negative.

### **Limit Orders**

A limit order is a buy or sell order that executes at the limit price user sets or better. Limit orders also support enhanced order options like expiration and execution instructions.

#### Execution options

* The **Post-Only** execution option ensures that a limit order is placed only as a maker order. If there are crossing orders on the opposite side of the order book at the time of placement, the exchange automatically cancels the post-only order to prevent it from becoming a taker order. If no crossing orders are present, the order is inserted into the order book. This guarantees that the order acts only as a maker and will pay maker fees for any trades.
* The **Reduce-Only** limit order reduces the position size towards zero, executing partially if the order size exceeds the position, with any remaining portion canceled once the position reaches zero.

#### Time in Force

Time-in-force options allow users to specify the lifetime of an order.

* **Good ’Til Time** option allows users to specify a time until which the order remains valid. If the expiry time of an active order in the order book passes, the exchange automatically cancels the order.
* **The Immediate or Cancel** option automatically cancels an order if it is not immediately filled. These orders are not placed into the order book as maker orders.

### Stop-loss and Take-profit Orders

A stop-loss (SL) order is an instruction to sell (or buy) an asset when its price hits a **trigger price**, with the goal of limiting potential losses. On the other hand, a take-profit (TP) order specifies a trigger price at which an asset will be sold (or bought) to lock in gains. Both orders are automatically triggered.

In addition, there are **stop-loss limit orders** and **take-profit limit orders**. A **stop-loss limit order** combines the stop-loss trigger with a limit order, ensuring the asset will be sold (or bought) only at the specified price or better once the mark price reaches the trigger price. Similarly, a **take-profit limit order** sets a price at which the asset will be sold (or bought) to secure profits once the mark price reaches the trigger price. These limit orders offer more control over the execution price compared to standard stop-loss or take-profit orders.

#### Trigger Conditions

Stop-Loss Sell Order & Take-Profit Buy Order:

$$\text{markPrice} \le \text{triggerPrice}$$

Stop-Loss Buy Order & Take-Profit Sell Order:

$$\text{markPrice} \ge \text{triggerPrice}$$

#### Time in Force

* The **Good ’Til Time** option is available for SL/TP limit orders and it allows users to set an expiration time, after which the order is automatically canceled if not triggered.

#### Execution options

* The **Reduce-Only** option works the same way as for Limit Orders, ensuring the position size decreases towards zero and canceling the order if further fills would cause the position to exceed zero.

## Advanced Orders

Advanced Orders provide additional flexibility and execution controls for larger or more sophisticated trading strategies.

### TWAP

TWAP (Time-Weighted Average Price) Orders are a type of order designed to execute a large order over a specified time period at an average price, aiming to minimize the market impact of the order. The goal is to match the average price of the asset over the execution period, rather than executing all at once at a specific price.

#### Running Time

The running time option for a TWAP order defines the total time over which the order will be filled. Every 30 seconds, a new market order will be placed with a size of:

$$\text{order size} = \frac{\text{total amount}}{\text{#orders}}$$

where **#orders** is calculated as:

$$\text{#orders} = \frac{\text{execution duration}}{30\text{s}} + 1$$

TWAP orders have a minimum duration of 5 minutes, a maximum duration of 24 hours, and a maximum slippage of 3%. The executor adjusts the next trigger so it is no later than 5 seconds before expiry and no earlier than 5 seconds after the current block time.

#### Execution options

* The **Reduce-Only** option ensures that a trade is executed only if it reduces the position towards 0. The TWAP order will not be canceled when the position reaches 0; it will continue attempting to execute until it expires, but a trade will only happen if the position moves closer to 0. Partial fills may occur during this process.

Standard accounts pay 1 bp for TWAP and other advanced orders; see [Trading Fees](https://docs.lighter.xyz/trading/trading-fees.md).

***

### Advanced TWAP

Advanced TWAP extends the standard TWAP order with additional execution controls and customization options.

#### Characteristics

* Supports execution randomization.
* Configurable slice frequency.
* Configurable execution behavior.
* Designed to reduce market impact while maintaining execution flexibility.

#### Execution Styles

#### Passive

Prioritizes minimizing market impact and posting liquidity whenever possible.

#### Neutral

Balances execution speed and market impact.

#### Aggressive

Prioritizes execution speed and completion probability.

***

### Chase Limit Orders

Chase Limit Orders automatically adjust their limit price to maintain a competitive position in the order book.

#### Characteristics

* Dynamically updates the order price as market conditions change.
* Helps maintain queue position near the best bid or ask.
* Reduces the need for manual order modifications.
* Remains subject to configured execution limits.

***

### Atomic Orders

Atomic Orders allow traders to build a basket of positions across multiple markets and execute the entire trade in a single transaction.

#### Characteristics

* Supports multiple markets within a single order.
* Executes all components together.
* Prevents partial execution across the basket.
* Useful for portfolio rebalancing, hedging, and multi-market strategies.

***

### Order Margin

The Matching Engine performs risk checks after every trade to ensure that the health of trading accounts is maintained:

1. Healthy Accounts: A trade must not cause a currently healthy account to become unhealthy.
2. Unhealthy Accounts: If an account is unhealthy prior to a trade, the trade must improve the account's health.

If a trade violates these rules, the Matching Engine auto-cancels the corresponding order(s) that violate the risk checks.

To ensure the order book accurately reflects orders that are likely to be executable (i.e., orders that wouldn't trigger an auto-cancellation upon trade execution), the Risk Engine employs a margining system for limit orders placed onto the book. Each limit order consumes a certain amount of Order Margin.

Margin consumed by these orders does not affect the position margin; it is merely a checking mechanism used only when placing new orders. Order margin usage does not affect liquidations, etc. Available order margin is calculated as follows:

$$
\begin{align\*}
\text{orderValue}*{\text{ask/bid}} &= \sum*{i \in \text{activeLimitOrders}*{\text{ask/bid}}} (\text{limitPrice}*i \times \text{orderSize}*i) \\\[1em]
\text{orderMargin}*{\text{sameSide}} &= \frac{\text{orderValue}*{\text{ask/bid}}}{\text{leverage}} \\\[1em]
\text{orderMargin}*{\text{oppositeSide}} &=
\begin{cases}
\frac{ \text{orderValue}*{\text{ask/bid}} - 2 \times (|\text{position}| \times \text{markPrice} ) } {\text{leverage}} & \text{if Cross Margin} \\\[1.5ex]
\frac{ \text{orderValue}*{\text{ask/bid}}}{\text{leverage}} - \text{TAV}*{\text{isolated}} - \text{IMR}*{\text{isolated}} & \text{if Isolated Margin}
\end{cases} \\\[1.5em]
\text{availableOrderMargin}*{\text{mi}} &= \text{TAV}*{\text{cross}} - \text{IMR}*{\text{cross}} - \mathbf{M}*{\text{other}} - \mathbf{M}*{\text{current}}
\end{align\*}  \\\[0.5em]
\text{where} \\
\begin{align\*}
\mathbf{M}*{\text{other}} &= \sum\_{i \neq \text{mi}} \left\[ \max\left( \text{orderMargin}*{i,\text{sameSide}},
\text{orderMargin}*{i,\text{oppositeSide}} \right) \right] \\\[0.5em]
\mathbf{M}*{\text{current}} &=
\begin{cases}
\text{orderMargin}*{\text{mi},\text{sameSide}} & \text{if New Order Side} = \text{Position Side} \\
\text{orderMargin}\_{\text{mi},\text{oppositeSide}} & \text{if New Order Side} \neq \text{Position Side}
\end{cases}
\end{align\*}
$$

***

### Price Checks

Price checks are used to guarantee that order prices remain within acceptable and realistic ranges, helping to prevent erroneous or extreme values.

**Fat Finger Prevention Check (perps)**\
This check ensures that the price of a limit order is within a reasonable range to prevent errors.

* For an **ask** order, the price must be at least:

$$max(MarkPrice, bestBid)×0.95$$

* For a **bid** order, the price must be at most:

$$min(MarkPrice, bestAsk)×1.05$$

If the **bestBid** or **bestAsk** does not exist, only the **markPrice** is used for validation.

Perps SL/TP limit orders do not undergo the 5% fat-finger check. Instead, their limit price is checked against their trigger price using the market’s configured price-filter threshold; a failure returns error `21735`.

The fat-finger check (`21733`) applies to new perps limit orders submitted through `sendTx` with `price_protection=true` (the default). `sendTxBatch` skips this check because it always uses `price_protection=false`. This does not disable the separate mark/trigger price filters (`21734`/`21735`) or spot price bands (`21753`).

#### Spot Price Bands

On spot markets on Lighter and Lighter on Robinhood Chain, order prices must stay within a band around the index price of the base asset (in quote terms). The band is narrower on the side where the order would take liquidity:

* For a bid (buy) order, the price must be between `IndexPrice × 0.5` and `IndexPrice × 1.2`.
* For an ask (sell) order, the price must be between `IndexPrice × 0.8` and `IndexPrice × 1.5`.

Example: with an index price of $100, bids are accepted from $50 to $120 and asks from $80 to $150, including the endpoints.

The check applies to limit, market (using the order’s worst acceptable price) and TWAP orders, and to limit order modifications. On a modification, the new price must be between `IndexPrice × 0.5` and `IndexPrice × 1.5`. SL/TP orders are not checked. Orders outside the band are rejected with error `21753` (“order price is too far from the index price”). The check cannot be disabled with `price_protection`.

See the [full error list](https://docs.lighter.xyz/developers/reference/data-structures-constants-and-errors) for API error codes.

***

### Order Matching

When matching orders, Lighter uses a price-time priority system. When a new order is placed as the taker, the Lighter Matching Engine finds the highest-priority order on the opposite side of the order book, meaning the order with the best price. If there are multiple orders with the same best price, the oldest one is selected. The matching engine then executes the trade at the maker’s price. If the taker order is not fully filled, this process continues until the taker order is completely filled or until there are no more crossing orders. If the taker order is a limit order that needs to be placed in the order book, the Lighter Matching Engine inserts it on the corresponding side.

{% hint style="info" %}
The Lighter Matching Engine ensures that price-time priority is always respected by utilizing SNARKs to generate cryptographic proofs for fair order book matching execution. As a result, the Lighter Matching Engine operates as a trustless service, bound to function in a predefined way, making it mathematically impossible for it to act maliciously.
{% endhint %}


---

# Agent Instructions
This documentation is published with GitBook. GitBook is the documentation platform designed so that both humans and AI agents can read, navigate, and reason over technical content effectively. Learn more at gitbook.com.

## Querying This Documentation
If you need additional information that is not directly available in this page, you can query the documentation by asking a question.

Perform an HTTP GET request on the following URL with the `ask` and `goal` query parameters:

```
GET https://docs.lighter.xyz/trading/order-types-and-matching.md?ask=<question>&goal=<user_goal>
```

`ask` is the immediate question: it should be specific, self-contained, and written in natural language.
`goal` is what the user is ultimately trying to achieve, the reason they need the answer. Sharing it helps GitBook give you a better, more relevant answer. A goal is most helpful when it describes the outcome the user wants rather than restating the question. For example, with `ask=how do I create an API token`, a goal like `automate deployments from our CI pipeline` lets GitBook tailor the answer to that use case.

The response will contain a direct answer to the question and relevant excerpts and sources from the documentation.

Use this mechanism when the answer is not explicitly present in the current page, you need clarification or additional context, or you want to retrieve related documentation sections.
