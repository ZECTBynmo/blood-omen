# WebSocket fanout and small-instance sizing

One publisher sent one 64-byte binary message through a root and a single edge to every subscriber on one topic. Each reader checked the WebSocket frame and payload. **All-reader latency** starts just before the publisher writes and ends when all eight reader processes confirm receipt. Setup is outside that interval.

## Linux ARM64

One release edge had two pinned logical CPUs and a 1 GiB Docker limit. The root and readers used separate CPUs and a separate cgroup on the same VM. There was no rate cap. The edge used up to two writers. The VM ran Linux 7.0.11 under OrbStack on an Apple M3 Max with 36 GiB of RAM. These are loopback measurements, with no EC2 hardware, WAN or TLS in the path.

| Subscribers | First send | Median reader | p99 reader | All p50 | All p95 | Mean CPU per send | Edge RSS | Idle CPU with pings |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 1.75 ms | 0.22 ms | 0.43 ms | 0.51 ms | 1.16 ms | 0.28 ms | 2.27 MiB | 0.12% |
| 1,000 | 12.83 ms | 0.60 ms | 1.05 ms | 1.11 ms | 5.60 ms | 1.87 ms | 2.48 MiB | 0.22% |
| 10,000 | 36.41 ms | 5.81 ms | 11.47 ms | 11.74 ms | 15.25 ms | 23.55 ms | 3.98 MiB | 0.55% |
| 100,000 | 214.62 ms | 82.07 ms | 152.23 ms | **153.56 ms** | **158.63 ms** | **277.05 ms** | **16.20 MiB** | **3.70%** |

[Linux round data](benchmarks/linux.csv) includes the first send as round zero. After two seconds idle, the first send warmed the path. Each run then measured 40 rounds, or 20 at 100,000. Reader columns are medians of within-round percentiles measured at frame verification. All p50 and p95 summarize complete rounds. CSV timing fields are milliseconds rounded to three decimals. Tables use the original samples. The p95 uses the nearest rank. Readers consume sockets in connection order, so earlier slow reads can delay later observations. With readiness-driven epoll readers, a separate 100,000-subscriber run measured 227.33 ms median and 235.69 ms p95 over ten rounds.

[Resource measurements](benchmarks/resources.csv) sum CPU time across all edge threads. RSS is the edge process after the timed rounds and excludes kernel sockets, root and readers. Idle CPU is a percentage of one CPU, measured separately over 32 seconds after 32 seconds of warmup with 30-second Ping/Pong. The four idle runs used separate CPU pairs concurrently. The 100,000 readers returned 200,000 Pongs across warmup and sampling. The quiet edge used about 0.19% of one CPU between heartbeats. Setup took 0.926 s and 859 ms of edge CPU at 100,000 connections.

## Where time went

The original **1.31 s** was measured on macOS with a **95,000-write/s benchmark limit**. At that rate, 100,000 recipients take about 1.05 s even with ideal pacing. An instrumented repeat took 1,322 ms median. Preparing the recipient snapshot took 0.20 ms, dispatch took 582 ms, and the remainder between stages took 686 ms. These are independent medians. A separate 1 ms sampling trace found 2,795 of 5,060 samples in `kevent64` and 2,214 in `__sendto`. Waiting and socket writes dominated.

On Linux the old and new versions used the same unpaced topology and CPU assignment. The old binary included the stage counters for this comparison.

| 100,000 readers | All p50 | All p95 | Mean edge CPU | Final RSS |
| --- | ---: | ---: | ---: | ---: |
| Original, one writer | 384.62 ms | 438.43 ms | 393.36 ms | 41.04 MiB |
| Compact state, one writer | 381.10 ms | 393.85 ms | 382.02 ms | 14.84 MiB |
| Compact state, two writers | 153.56 ms | 158.63 ms | 277.05 ms | 16.20 MiB |

- The edge keeps the reverse topic index in each peer. Only publishers need fragment state. Only partial reads and blocked writes need queue entries. Empty heartbeats reuse one encoded frame.
- The event loop and a worker claim blocks of 64 distinct sockets. The owner reconciles short writes in order and performs all poll changes, disconnects and slot reuse after the join. Small broadcasts stay serial.
- Median Linux stage times were 0.010 ms at the root, 0.209 ms preparing the edge snapshot, 152.949 ms dispatching and 0.215 ms in between. Median process CPU was 292.83 ms, including about 282 ms in the kernel. Timing instrumentation runs per chunk. No per-socket timer runs on the server.
- A separate two-writer run took 161.84 ms median and 172.76 ms p95. CPU scheduling and receiver behavior affect results. In a burst test, 32 consecutive 24-byte frames took 161.93 ms median to all readers, with 16 million verified deliveries over five rounds. Coalescing saves writes only when messages arrive together.

A post-review run with the shared input budget enabled verified 2,000,000 deliveries across 20 timed rounds at 100,000 subscribers. Median time was 164.60 ms and p95 was 167.50 ms on the same Linux VM.

## Small EC2 instances

**Budget for sockets first.** The VM's `cgroup.memory=nokmem,nosocket` excluded socket and kernel memory from the Docker limit. VM-wide slab usage grew 754 MiB for 200,000 connected TCP endpoints, including readers. Splitting this between the endpoints suggests roughly 380 MiB on the edge side. Allow around 400 MiB for socket structures as a starting estimate, then add RSS, the OS, TCP buffers, queues and operational headroom. The split is approximate. Slab reuse, kernel configuration, epoll registration and traffic all matter. A small container RSS alone cannot establish a minimum instance size.

For infrequent broadcasts, I would start validation on a **t4g.micro** and avoid the 512 MiB nano at 100,000 connections. At one full broadcast per second, I would start with a **t4g.small**. Both have two vCPUs. The micro has 1 GiB and 64 Mbit/s baseline network bandwidth, the small has 2 GiB and 128 Mbit/s. Their CPU baselines are 10% and 20% per vCPU respectively. [AWS instance tables](https://docs.aws.amazon.com/ec2/latest/instancetypes/gp.html) and [AWS CPU credit baselines](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-credits-baseline-concepts.html).

- At 100,000 subscribers, each 64-byte broadcast produces 6.6 MB including WebSocket headers. One per second needs 52.8 Mbit/s before TCP/IP. With one IPv4 packet per recipient and minimum TCP/IP headers this rises to 84.8 Mbit/s, before options, TLS and other traffic.
- The measured CPU cost implies about `0.037 + 0.277 × broadcasts/second` cores with a 30-second heartbeat. At one per second that is roughly 0.31 cores here. This is a local planning estimate. Graviton performance, network offload and remote receivers will change it.
- Hard Linux CPU quotas of 0.2 and 0.4 cores gave 4.48 s and 0.99 s median respectively over six rounds. The runtime limited the pool to one writer under these quotas. Docker throttles periodically. EC2 credit-based bursting can behave differently.
- Before relying on an instance size, confirm the live connection-tracking allowance with `ethtool -S <interface>`, including `conntrack_allowance_available`, and monitor `pps_allowance_exceeded`, `bw_out_allowance_exceeded`, CPU credits and system memory under sustained remote traffic. A machine that fits in RAM can still hit packet or connection limits. [AWS ENA metrics](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/monitoring-network-performance-ena.html).
- Leave room above 100,000 descriptors in the server process. The default 128 MiB pending-output and 32 MiB shared fanout limits apply to logical bytes. For a constrained edge, test lower values such as `--max-total-pending 16777216 --max-fanout 8388608`. This trades burst tolerance for memory headroom and may disconnect slow readers or overloaded publishers earlier.

## Original macOS workload

The [macOS sweep](benchmarks/macos.csv) ran natively on the same Apple M3 Max, macOS 26.6.2, with two writers. The new benchmark is unpaced at the first three sizes and uses 135,000 writes/s at 100,000. The original benchmark used 95,000 at every size. This comparison includes the pacing change. The previous Linux table isolates the writer change without pacing.

| Subscribers | Old all p50 | New all p50 | New all p95 | Mean edge CPU | Final RSS |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 1.30 ms | 0.78 ms | 1.28 ms | 0.30 ms | 2.30 MiB |
| 1,000 | 9.80 ms | 3.14 ms | 8.31 ms | 4.26 ms | 2.64 MiB |
| 10,000 | 107.77 ms | 32.28 ms | 38.00 ms | 39.93 ms | 4.84 MiB |
| 100,000 | 1,321.51 ms | 916.54 ms | 945.63 ms | 423.85 ms | 22.14 MiB |

The instrumented baseline used 25 rounds for the smaller sizes and five at 100,000. The new sweep used 40 and 20, respectively. All 20 rounds at 100,000 finished in 891–969 ms. A 155,000-write/s tuning trial had an outlier of 10.23 s. The macOS benchmark therefore retains a cap. The server itself defaults to unpaced fanout on both platforms.

The eight-edge `make scale` exercise also verified 16 million deliveries. It used 12,500 subscribers per edge, a 10,000-write/s cap per edge and bursts of 32 messages of 24 bytes each. Median time to all readers was 1,551 ms, with 39.22 MiB combined root and edge RSS after setup.

## Reproduce

Build with Blood 0.0.23 and Clang at optimization level 3. Python 3.9+ runs the independent WebSocket clients. The full loopback sweep needs over 200,000 descriptors system-wide, over 100,000 on the edge and over 12,500 per reader. Run the load generators separately when sizing a small deployment.

```sh
make test
make sanitize
make profile
make profile WRITERS=1
make scale
```

The harness opens eight listeners on one edge to distribute local source ports. It validates the status and accept key at upgrade, then checks sequence, length, content and order. It requires exact root and edge counts, live subscriptions and drained queues. A new upstream disconnect, timeout, overload, protocol error, poll failure or slow-client eviction fails the run. Each new publish waits for the preceding round to finish. Throughput is measured across timed intervals only.

For the isolated Linux run, build `bin/omen` on Linux or point `OMEN_BIN` at a matching Linux executable. Set `IMAGE` to a local Docker image with Python 3.9+ and compatible libc. The two containers share only a private loopback network and PID namespace. The harness uses cgroup v2 for the user/kernel CPU split, a process clock for total CPU and `/proc` for RSS. The cgroup split can lag the process clock on short runs. The script reads the writer count and pacing cap from `WRITERS` and `RATE`. Adjust the example CPU lists to fit the host.

```sh
export IMAGE=python:3.13-slim OMEN_BIN=bin/omen
export EDGE_CPUS=4,5 READER_CPUS=0-3,6-13
for n in 100 1000 10000; do
    tests/linux.sh --clients "$n" --rounds 40
done
tests/linux.sh --clients 100000 --rounds 20
WRITERS=1 tests/linux.sh --clients 100000 --rounds 20
HEARTBEAT_SECONDS=32 tests/linux.sh --clients 100000 --rounds 1
CPU_QUOTA=0.2 tests/linux.sh --clients 100000 --rounds 6
CPU_QUOTA=0.4 tests/linux.sh --clients 100000 --rounds 6
tests/linux.sh --clients 100000 --rounds 10 --ready
tests/linux.sh --clients 100000 --rounds 5 --burst 32 --bytes 24
```

Normal latency runs set a ten-minute heartbeat interval. Heartbeat mode uses 30 seconds, so keep setup and the publication phase short enough to finish before pings begin. For this mode, readers switch to answering pings after the timed deliveries. The Make targets leave system settings unchanged.
