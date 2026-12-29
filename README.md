# Omen

Omen is a WebSocket pub/sub library for [Blood](https://github.com/anomalyco/blood). Embed it in an application or run the included relay. Each edge opens one upstream connection per topic and distributes messages to local subscribers. The same binary runs as a root, intermediate relay, or edge.

**Experimental · Linux and macOS · [MIT](LICENSE)**

Omen serves plaintext `ws://`. Subscribers and metrics are unauthenticated. Read the [deployment notes](#deployment-boundary) before exposing a listener. The API may change before 1.0.

On Linux ARM64 loopback, one edge with two pinned CPUs delivered a 64-byte message to **100,000 subscribers** in a median of **154 ms** over 20 rounds. Timing starts when the publisher sends and ends when all readers confirm receipt. [Benchmarks and sizing](BENCHMARKS.md) include repeat runs, smaller audiences, CPU, RSS and kernel socket memory estimates.

## Quick start

Install [Blood 0.0.23](https://github.com/anomalyco/blood/releases/tag/v0.0.23), Clang 16+, Git and Make. Tests and benchmarks use Python 3.9+ and its standard library. From the checkout, build the CLI and start the [embedded ticker](relay/ticker.blood).

```sh
blood pkg fetch
make build
blood run relay.ticker.main
```

The ticker publishes one text message per second. Try this in a browser console on a page that permits local WebSockets.

```js
const ws = new WebSocket("ws://127.0.0.1:9000/sub/ticks")
ws.onmessage = event => console.log(event.data)
```

## Run a root and an edge

Stop the ticker with Ctrl+C to free port 9000. Start the root and edge in separate terminals. The token below is for this loopback demo only.

```sh
# Terminal 1 — accept publishers on the root
OMEN_PUBLISH_TOKEN=local-demo bin/omen --listen 127.0.0.1:9000

# Terminal 2 — subscribe the edge to prices
bin/omen --listen 127.0.0.1:9001 --upstream 127.0.0.1:9000/prices
```

From the checkout in a third terminal, use the [test client](tests/wire.py) to subscribe on the edge, publish on the root and print `hello`.

```sh
PYTHONPATH=tests python3 - <<'PY'
from wire import client, frame, get, receive, until

until(lambda: get(9001, "/health"))
with client(9001, "/sub/prices") as reader, client(9000, "/pub/prices", token="local-demo") as publisher:
    publisher.sendall(frame(b"hello", opcode=1))
    print(receive(reader)[1].decode())
PY
```

### Endpoints

| Request | Behavior |
| --- | --- |
| `GET /pub/prices` with WebSocket upgrade | Root only. Requires `Authorization: Bearer <token>` matching `OMEN_PUBLISH_TOKEN`. An unset or empty token disables publishing. Each text or binary message publishes to `prices`. |
| `GET /sub/prices` with WebSocket upgrade | Receives the original text or binary messages. A data write by a subscriber closes it with code 1008. Ping, Pong and Close are supported. |
| `GET /health` | HTTP 200 on a root or when all direct upstream connections are open, otherwise 503. |
| `GET /metrics` | JSON counters, queue sizes and fanout timings. Excludes the metrics request from connection counts. |

Each WebSocket selects one topic. Names are case-sensitive, 1–128 ASCII letters, digits, dots, underscores or hyphens. The names `.` and `..` are reserved. Query strings are rejected. Compression and subprotocols are never negotiated. The [WebSocket protocol](https://www.rfc-editor.org/rfc/rfc6455.html) is handled using Blood's `http` package and Omen's server-side upgrade, masking, control and fragmentation checks.

Repeat `--listen IP:PORT` to share a hub across listeners. Repeat `--upstream IP:PORT/TOPIC` to select different topics or parents. Keep the topology acyclic. Relays accept only configured topics, reject network publishing, and return 503 for new subscriptions to a disconnected feed. Existing subscribers stay connected across parent reconnects. Reconnect delay doubles from 100 ms to 10 s.

## Embed Omen

The [omen package](omen/package.blood) contains the library. For a Git dependency, copy the four grants from [the external consumer manifest](tests/consumer/package.blood) into your root `workspace.blood` or standalone `package.blood`. The paths start at `omen` because `http` is a transitive dependency.

From the consuming package, add the library and commit the resulting `package.lock` to pin the resolved revision. For a local Git checkout, replace the URL with its absolute `file://` URL.

```sh
blood pkg add https://github.com/ZECTBynmo/blood-omen.git --branch=main \
  --path=omen --caps=Clock,Fs,Net,Process,Random,Scheduler
blood check
```

For a local workspace with both packages as members, follow [relay/package.blood](relay/package.blood) and [workspace.blood](workspace.blood). The [minimal consumer](tests/consumer/main.blood) and [ticker](relay/ticker.blood) demonstrate the two event loop options.

- `omen.Server.bind(move config)` opens the listeners. Use `server.addresses()` to inspect assigned ports.
- Drive `server.tick(wait_ms)?` repeatedly from a single owner for serial operation. Zero requests a nonblocking poll. Use `defer omen.Server.close(move server)?` to release sockets.
- For parallel fanout, use `server.tick_parallel(wait_ms)?` under `provide { std.sys.Host, std.tasks.PoolTasks }`, as in [the CLI](relay/main.blood). `Config.writers` defaults to 2, including the caller. The runtime limits concurrency to its available width.
- `server.publish_text(topic, text)?` and `server.publish_binary(topic, bytes)?` schedule delivery on later ticks and return the local recipient count. Each downstream relay counts once. Check `server.stats()` and `server.ready()` for runtime state.
- For a custom transport, `omen.Hub.new()?` provides `subscribe(topic, id)`, `unsubscribe(id)` and a borrowed `members(topic)` slice. IDs are unique within a hub. Removing an ID swaps the last member into the gap.

## Delivery and limits

Messages are ordered as each relay processes them. Delivery is best effort while connected. There is no durable log, replay, delivery acknowledgement or cross-root ordering. During an upstream outage, subscribers can miss messages. Include a sequence number and resync from an authoritative store if gaps matter.

| CLI flags | Defaults | Scope |
| --- | --- | --- |
| `--max-connections`, `--max-handshakes`, `--max-publishers` | 125,000 / 4,096 / 256 | Concurrent clients, handshakes and publishers per server |
| `--max-message` | 64 KiB | One complete message, including all fragments |
| `--max-total-input` | 32 MiB | Incomplete downstream handshakes, frames and fragmented messages |
| `--max-fanout` | 32 MiB | Shared queue of encoded frames and recipient IDs, up to 256 batches |
| `--max-pending`, `--max-total-pending` | 256 KiB / 128 MiB | Unsent data per socket and across the server |
| `--handshake-ms`, `--heartbeat-ms` | 5,000 / 30,000 | Upgrade deadline and heartbeat interval in milliseconds |
| `--writers` | 2 | Maximum parallel writers including the caller, from 1 to 32 |
| `--fanout-rate` | 0 (unlimited) | Recipient writes per second per process. One write can carry several messages. |

Pass sizes in bytes. Limits cover logical bytes and exclude allocator overhead and kernel buffers. See [Config](omen/config.blood) or `bin/omen --help` for exact values.

- **Input.** The event loop reads up to 16 KiB at a time and retains incomplete input separately from idle peers. Exceeding the input budget rejects the handshake with HTTP 503 or closes the socket with code 1013. Track `input_bytes` and `input_overloads` on `/metrics`.
- **Fanout.** A broadcast snapshots generation-tagged socket IDs so a new connection cannot receive data meant for a recycled socket. Adjacent messages can share a write while membership is unchanged. A full queue returns `PublishError.Overloaded` to embedded publishers or disconnects the network source.
- **Output.** The event loop polls after at most 512 recipients per available writer. Chunks below 128 recipients stay serial. Parallel writers share the encoded frame and claim blocks of 64 sockets. The owner queues only unsent suffixes and disconnects a socket that exceeds either pending limit. `deliveries` counts messages accepted for output, including queued bytes.

## Testing and profiling

`make test` checks and lints Blood, builds the relay and runs unit and loopback integration tests. `make sanitize` runs the Blood tests under ASan and UBSan. `make test-package` imports a temporary local Git tag into a separate application and runs it. The test creates no tags in your checkout.

`make bench` runs a small smoke test. `make profile` measures 100, 1,000, 10,000 and 100,000 real subscribers on one edge. For a serial comparison use `make profile WRITERS=1`. The full sweep needs more than 200,000 available descriptors on the host. [Benchmark instructions](BENCHMARKS.md#reproduce) include a Linux container run with separate CPU and memory accounting.

The edge exposes `last_prepare_ns` for the recipient snapshot, `last_dispatch_ns` for time in the write loop, and `last_wait_ns` for time outside those stages, including pacing and time queued behind other broadcasts. They sum to `last_fanout_ns` for the last completed batch. `last_chunks` counts its write chunks. The endpoint measures time until the edge has processed the recipients. Use reader timestamps to assess client receipt.

## Deployment boundary

This is a plaintext `ws://` server. Use trusted links or terminate TLS and enforce access controls at the ingress. The publisher token travels in the upgrade header. Reader and metrics endpoints have no built-in authentication. `--origin` checks an exact browser Origin when present. Clients without that header are allowed. [Blood 0.0.23](https://github.com/anomalyco/blood/tree/v0.0.23#readme) warns against production use of its unaudited cryptography. Omen relies on it for the WebSocket accept key.

For a hot topic, distribute readers across independent edges behind a WebSocket-aware load balancer. Give each process enough file descriptors for listeners, clients, parent links and overhead. Size capacity with your message rate, payload distribution, TLS, kernel buffers and slow-reader population. Measure those conditions on your deployment before setting a capacity target.
