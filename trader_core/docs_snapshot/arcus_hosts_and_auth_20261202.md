Source: https://docs.arcus.xyz/api-reference/introduction.md and authentication.md and schedule-cancel
Local snapshot /workspace/arcus-docs (official docs.arcus.xyz), copied 2026-12-02.

Onboarding & deposits](https://docs.arcus.xyz/concepts/onboarding.md)). On testnet, use the **Testnet Deposit** button in the [testnet web app](https://testnet.arcus.xyz) for a quick \~\$1,000, or deposit on-chain via the bridge — see [Your testnet account](https://docs.arcus.xyz/api-reference/authentication.md#your-testnet-account).

## Base URLs

| Environment | REST | WebSocket |
| - | - | - |
| Mainnet | `https://api.arcus.xyz` | `wss://api.arcus.xyz/v1/ws` |
| Testnet | `https://api.testnet.arcus.xyz` | `wss://api.testnet.arcus.xyz/v1/ws` |

Both environments share identical paths, payloads, and signing — only the host differs, selectable from the server dropdown on each endpoint page. The code samples and API playground throughout these docs default to **mainnet**. New API features ship to testnet first, so the two environments can differ for a while: the [changelog](https://docs.arcus.xyz/changelog.md) tracks what is live in production, and the [testnet changelog](https://docs.arcus.xyz/changelog/testnet.md) tracks spec changes as they land on testnet ahead of it.

## Where to next

> [card] [Authentication](https://docs.arcus.xyz/api-reference/authentication.md)
>
> Generat

--- authentication excerpt ---

> ## Documentation Index
> Fetch the complete documentation index at: https://docs.arcus.xyz/llms.txt
> Use this file to discover all available pages before exploring further.

# Authentication

> Ed25519 API keys and request signing

Arcus is non-custodial. The server holds only the public half of your API key, and registration is gated by an ECDSA signature from the master Ethereum address that owns the key.

## Generate an Ed25519 key pair

The public key becomes your `apiKey`. The Arcus web app — [mainnet](https://app.arcus.xyz/api-keys) or [testnet](https://testnet.arcus.xyz/api-keys) — can generate and register a key for you in a few clicks — the easiest path, and where the [trading guides](https://docs.arcus.xyz/guides/rest-trading.md#step-2-get-an-api-key) start; the manual steps below are for managing keys yourself.

```bash theme={null}
openssl genpkey -algorithm ed25519 -out private.pem
API_KEY=$(openssl pkey -in private.pem -pubout -outform DER | tail -c 32 | xxd -p -c 32)
```

## Register the key (REST)

The registration request must be ECDSA-signed by the Ethereum address that owns the key.

```bash theme={null}
VALID_UNTIL=$(( ($(date +%s) + 30 * 86400) * 1000 ))   # key expiry: now + 30 days, epoch ms (sign this same value)

curl -X POST https://api.testnet.arcus.xyz/v1/createApiKey \
  -H "Content-Type: application/json" \
  -d "{
    \"address\": \"0x...\",
    \"publicKey\": \"$API_KEY\",
    \"apiWalletName\": \"Arcus\",
    \"validUntil\": $VALID_UNTIL,
    \"signature\": { \"r\": \"0x...\", \"s\": \"0x...\", \"v\": \"0x1b\" }
  }"
```

The `signature` is the `(r, s, v)` triple from the wallet's **EIP-712 typed-data signature** (`eth_signTypedData_v4`) — see the [`POST /v1/createApiKey`](https://docs.arcus.xyz/api-reference/onboarding/create-api-key) endpoint reference for the domain, types, and complete signing examples.

`createApiKey` is REST-only. The WebSocket server returns `501 NotImplemented` for it.

## Sign protected requests

Every mutating request is authenticated with your Ed25519 API key. You always send the **same three values** — only *what you put in the signature* changes per operation:

| Value | REST | WebSocket |
| - | - | - |
| API key (the public key) | `X-API-Key` header | `apiKey` envelope field |
| Unix-**nanosecond** timestamp | `X-Timestamp` header | `timestamp` envelope field |
| Ed25519 signature (128 hex chars) | `X-Signature` header | `signature` envelope field |

There are **two signing schemes**. Pick by operation:

| Operation | Scheme |
| - | - |
| `placeOrder`, `cancelOrder`, `modifyOrder` | **Scheme 1 — typed payload** |
| `batchPlaceOrders`, `batchCancelOrders` | **Scheme 1**, applied once per element (see [Batches](#batches)) |
| `cancelAllOrders`, `scheduleCancel`, `setLeverage`, `settleLoan`, WebSocket `authenticate` | **Scheme 2 — legacy message** |
| Referral writes (`/v1/affiliate/*` POSTs) and signed referral reads (`inviteCodes`, `info`, `code`, `referees`, `commissions`, `claims`, `claimStatus`) | **Scheme 2** (a read has no body, so it signs `timestamp + action`) |
| Internal transfer (`POST /v1/transfer`) sent with an API key | **Scheme 1** with its own `TransferV1` payload (see [Internal transfers](#internal-transfers)) |
| Withdrawal (`POST /v1/withdraw`) sent with an API key that has the `withdraw` permission | **Scheme 1** with its own `WithdrawV1` payload (see [Withdrawals](#withdrawals)) |

Batches are **not** a third scheme — they are Scheme 1 signed separately for each order. Both schemes produce an Ed25519 signature; they differ only in which bytes you sign.

`POST /v1/transfer` and `POST /v1/withdraw` don't need an API key: by default the wallet signs them instead. See [Internal transfers](#internal-transfers) and [Withdrawals](#withdrawals).

### Scheme 1 — typed payload

For `placeOrder`, `cancelOrder`, and `modifyOrder`, the signed message **is the request payload itself** — a compact, key-sorted JSON object built from engine-native integer values. There is no timestamp or action prefix:

```
signature = ed25519(canonical_payload)
```

The timestamp lives *inside* the payload as `ct` (it must equal the `X-Timestamp` you send). Keys are in fixed alphabetical order with no whitespace. The address (`ad`) is the **only** case-folded field — it is lowercased before signing. Every other string is signed **exactly as you send it**: the client id (`c`) and the order id (`id`) are byte-for-byte verbatim, so a mixed-case `clientId` must be signed in its original case and sent in that same case, or verification fails.

| Operation | `op` | Canonical payload |
| - | - | - |
| `placeOrder` | `1` | `{"ad":"0x…","ai":N,"c":"…","ct":N,"g":N,"m":N,"op":1,"p":N,"q":N,"r":0,"s":N,"t":N,"v":1}` |
| `cancelOrder` | `2` | `{"ad":"0x…","ai":N,"c":"…","ct":N,"id":"…","m":N,"op":2,"v":1}` |
| `modifyOrder` | `3` | `{"ad":"0x…","ai":N,"c":"…","ct":N,"g":N,"id":"…","m":N,"op":3,"p":N,"q":N,"r":0,"s":N,"t":N,"v":1}` |

Fields:

* `ad` — master Ethereum address, lowercase `0x`-hex
* `ai` — account (subaccount) index
* `c` — client id; **omitted entirely when empty**
* `ct` — client timestamp in Unix **nanoseconds**; equals the `X-Timestamp` you send
* `g` — `goodTilTime` in **nanoseconds** (the request's microsecond `goodTilTime` × 1000; required on every order — see below) — `placeOrder` and `modifyOrder`
* `id` — server `orderId`. **Required** for `modifyOrder`; for `cancelOrder` it is **omitted when canceling by client id**
* `m` — market id
* `op` — operation: `1` place, `2` cancel, `3` modify (`4` = untriggered TPSL — same fields as place)
* `p` — price in **integer ticks** = `price ÷ market tickSize`
* `q` — quantity in **integer quantums** = `size ÷ market stepSize`
* `r` — reduce-only, `0` or `1` (integer, not a boolean) — `placeOrder` and `modifyOrder`
* `s` — side: `0` buy, `1` sell — `placeOrder` and `modifyOrder`
* `t` — time-in-force: `0` GTT, `1` FOK, `2` IOC, `3` ALO — `placeOrder` and `modifyOrder`
* `v` — payload ver

--- schedule-cancel lead times ---

> ## Documentation Index
> Fetch the complete documentation index at: https://docs.arcus.xyz/llms.txt
> Use this file to discover all available pages before exploring further.

# Schedule cancel-all (dead man's switch)

> Arm, refresh, or disarm a per-subaccount dead man's switch.

> [!NOTE]
>
> **The response body shown here is a static example, not live data.** After you click **Send**, your live result appears in a separate panel headed **200 OK**. The panel under the status-code tabs is a fixed sample from the spec — its field values (fees, prices, sizes, IDs, timestamps) are placeholders. Use **Send**, or call the endpoint, for current values.

Arm, refresh, or disarm a per-subaccount dead man's switch. If the deadline passes without a refresh, the gateway fires `cancelAllOrders` for the subaccount (account-wide).

Keep the switch armed by posting a **new** `time` before the current deadline: each refresh is a full re-arm with an updated absolute epoch **microseconds** timestamp (typically `now + 60s`). Reusing a past deadline, or letting `time` elapse, does not extend the previous arm.

Pass `time` to arm or refresh. Omit `time` (or send null) to disarm. Minimum lead is 5 seconds; maximum lead is 5 minutes. Successful auto-fires are capped at 10 per UTC day per subaccount (429 when exceeded).


## OpenAPI

````yaml /api-reference/openapi.yml post /v1/scheduleCancel
openapi: 3.1.0
info:
  title: Arcus API
  version: openapi-2026.11.23
  description: >
    REST API for the Arcus exchange. Provides endpoints for order management,
    market data, and account onboarding.


    ## Authentication

    Order management and credential-creating endpoints require **three** request
    headers:


    - `X-API-Key` — hex-encoded Ed25519 public key (64 chars). The public key
    *is* the API key. Obtain/register one via `POST /createApiKey`.


--- Scheme 2 exact message (api-reference/authentication.md, local snapshot 2026-12-02) ---

`cancelAllOrders`, `scheduleCancel`, `setLeverage`, `settleLoan`, WebSocket `authenticate`, and referral
endpoints sign the timestamp, then the action, then the canonical JSON body — concatenated with no delimiters:

    signature = ed25519(timestamp + action + canonical_json(body))

`action` is the camelCase final path segment (`/v1/cancelAllOrders` → `cancelAllOrders`); over WebSocket it's
the request `type`. A signed GET has no body, so its message is `timestamp + action`. The HTTP method is not
part of the message. `canonical_json` serializes the body with sorted keys and no whitespace.
