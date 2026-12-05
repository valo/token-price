# Token price API

Return the price of tokens and uniswap pairs for a given address

## Setup

You can run the server using docker. First build the image:

```
docker build . -t token-price
```

Copy `.env.example` to `.env` and put an ETH RPC endpoint in it, which the server will use to connect.

Take a look at `brownie-config.yaml` for all the env variables for the different network RPCs.

## Blockchain RPC rate limit

Outgoing HTTP(S) JSON-RPC attempts are paced before they reach the node. Price
lookups, other API routes, startup probes, and the background metrics thread share
one budget per Gunicorn worker. Calls are evenly spaced without an initial burst;
existing cache hits do not need a slot. No additional service or dependency is required.

Configure these environment variables in the deployment or its `.env` file:

| Variable | Default | Meaning |
| --- | --- | --- |
| `RPC_REQUESTS_PER_SECOND` | `5` | Maximum outbound RPC attempts per second per worker; positive decimals are supported. |
| `RPC_MAX_RETRIES` | `2` | Additional attempts after HTTP 429 for read-only RPC methods; `0` disables retries. |
| `RPC_RETRY_BACKOFF_SECONDS` | `1` | Initial 429 cooldown; doubles on each repeated 429. |
| `RPC_MAX_WAIT_SECONDS` | `10` | Per-RPC deadline for queueing, pacing, and retries; does not interrupt an in-flight HTTP request. |

A node's HTTP 429 response sets a cooldown shared by all threads and HTTP providers
in the worker. Both forms of `Retry-After` (seconds and HTTP date) are honored as a
minimum cooldown. If the retry count or wait budget is exhausted, the API responds
with HTTP 503 and a `Retry-After` header instead of exposing the node URL in a 500.
Long cooldowns are retained without keeping a request asleep beyond its wait budget.
If metrics initialization is throttled, its thread waits and retries instead of exiting.
Contract reverts and non-429 failures retain their existing behavior. Transaction
submission methods are paced but are not automatically retried after a 429.

The Docker command runs one worker by default. If you add workers or replicas,
divide the available node quota among all of them and leave headroom for other
clients. This is not a distributed/account-wide limit. WebSocket and IPC providers
are not covered. Set the rate below your node plan's request limit; plans that bill
weighted compute units may require a lower rate for expensive methods.

Pacing can increase cold-cache price lookup latency. If necessary, increase
Gunicorn's request timeout through `GUNICORN_CMD_ARGS` (for example `--timeout 120`)
rather than increasing the rate beyond the node's capacity.

Run the rate-limit tests against local RPC stubs, without external network access:

```
docker run --rm --network none --entrypoint python token-price -m unittest discover -s tests -v
```

## Usage

Run the server with:

```
docker run --env-file .env -p 5000:5000 token-price
```

To get the current UNI price open https://127.0.0.1:5000/token_price/0x1f9840a85d5af5bf1d1762f925bdaddc4201f984

To get the current ETH/UNI Uniswap LP token price open https://127.0.0.1:5000/uniswap_pair_price/0xd3d2e2692501a5c9ca623199d38826e513033a17

To open all the promethus metrics go to http://127.0.0.1:5000/metrics