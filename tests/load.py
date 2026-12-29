"""Verify end-to-end fanout through real local relays. Python 3.9+, no dependencies."""
import argparse
import array
from contextlib import ExitStack
import errno
import json
import math
import multiprocessing
import os
import selectors
import socket
import statistics
import struct
import sys
from types import SimpleNamespace
import time

from resources import cpu_delta, kernel_snapshot, resident, snapshot
from wire import LOCAL, client, exact, frame, get, server, until, upgrade


def payload(seq, size):
    return seq.to_bytes(8, "big") + b"x" * (size - 8)


def answer_pings(socks, pipe):
    # Register only after latency sampling so this mode doesn't change the
    # measured data path. Respond to normal unmasked empty WebSocket pings.
    with selectors.DefaultSelector() as selector:
        selector.register(pipe, selectors.EVENT_READ)
        for sock in socks:
            selector.register(sock, selectors.EVENT_READ)
        pipe.send(len(socks))
        total = 0
        while True:
            for key, _ in selector.select():
                if key.fileobj == pipe:
                    if pipe.recv() is None:
                        raise EOFError("heartbeat interrupted")
                    pipe.send(total)
                    return
                sock = key.fileobj
                if exact(sock, 2) != b"\x89\x00":
                    raise RuntimeError("expected empty Ping")
                sock.sendall(frame(b"", 10))
                total += 1


def readable(selector, remaining, port):
    while remaining:
        events = selector.select(20)
        if not events:
            raise TimeoutError(f"{remaining} unread sockets at port {port}")
        for key, _ in events:
            yield key.data, key.fileobj
            remaining -= 1


def readers(port, count, pipe, size, burst, profile, ready):
    # Bind the same client port range on each worker. Each worker targets
    # a different port, keeping all four-tuples distinct on one loopback IP.
    socks = []
    selector = selectors.DefaultSelector() if ready else None
    source = 12000
    try:
        while len(socks) < count:
            source += 1
            if source > 48000:
                raise RuntimeError("out of local ports, increase --edges or --ports")
            sock = socket.socket()
            sock.settimeout(20)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((LOCAL, source))
                sock.connect((LOCAL, port))
            except OSError as e:
                sock.close()
                if e.errno in (errno.EADDRINUSE, errno.EADDRNOTAVAIL):
                    continue
                raise
            socks.append(upgrade(sock, port, "/sub/hot"))
            sock.setblocking(True)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVTIMEO, struct.pack("ll", 20, 0))
            if selector:
                selector.register(sock, selectors.EVENT_READ, len(socks) - 1)
        pipe.send(len(socks))
        while True:
            first = pipe.recv()
            if first is None:
                return
            if first == "heartbeat":
                answer_pings(socks, pipe)
                continue
            expected = b"".join(frame(payload(n, size), masked=False)
                                for n in range(first, first + burst))
            # Send timestamps separately, after the timed completion signal.
            stamps = array.array("Q") if profile else None
            order = readable(selector, len(socks), port) if selector else enumerate(socks)
            for index, sock in order:
                if exact(sock, len(expected)) != expected:
                    raise RuntimeError(f"mismatch at edge {port}, subscriber {index}, sequence {first}")
                if profile:
                    stamps.append(time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW))
            pipe.send(len(socks) * burst)
            if profile:
                pipe.send_bytes(stamps)
    except Exception as exc:
        pipe.send(str(exc))
        raise
    finally:
        if selector:
            selector.close()
        for sock in socks:
            sock.close()
        pipe.close()


def collect(pipes, timeout):
    deadline = time.monotonic() + timeout
    total = 0
    for p in pipes:
        if not p.poll(max(0, deadline - time.monotonic())):
            raise TimeoutError("reader deadline exceeded")
        result = p.recv()
        if isinstance(result, str):
            raise RuntimeError(result)
        total += result
    return total


def sample_round(pipes, edges, root, start, duration):
    stamps = array.array("Q")
    for p in pipes:
        stamps.frombytes(p.recv_bytes())
    ordered = sorted(stamps)
    if not ordered or ordered[0] < start:
        raise RuntimeError("invalid reader timestamps")
    reports = [get(e.port) for e in edges]
    slow = max(reports, key=lambda row: row["last_fanout_ns"])
    samples = {
        f"read_p{p}_ms": (ordered[math.ceil(p / 100 * len(ordered)) - 1] - start) / 1e6
        for p in (50, 95, 99, 99.9, 100)
    }
    for name in ("prepare", "dispatch", "wait", "fanout"):
        if f"last_{name}_ns" in slow:
            samples[f"edge_{name}_ms"] = slow[f"last_{name}_ns"] / 1e6
    samples["chunks"] = slow.get("last_chunks", 0)
    samples["root_ms"] = get(root.port)["last_fanout_ns"] / 1e6
    samples["all_ms"] = duration
    return samples


def heartbeat_idle(pipes, edges, isolated, seconds):
    for pipe in pipes:
        pipe.send("heartbeat")
    connected = collect(pipes, 15)
    # Let every socket reach its first 30-second heartbeat before sampling.
    time.sleep(32)
    start = snapshot(edges, isolated)
    time.sleep(seconds)
    end = snapshot(edges, isolated)
    for pipe in pipes:
        pipe.send("report")
    replies = collect(pipes, 15)
    if replies < connected:
        raise RuntimeError("incomplete heartbeat coverage")
    elapsed = end["clock"] - start["clock"]
    return dict(core_pct=round(cpu_delta(start, end)["cpu_ms"] / elapsed / 10, 4),
                seconds=round(elapsed, 2), replies_including_warmup=replies,
                memory=resident(end))


def run(args):
    token = os.urandom(16).hex()
    with ExitStack() as stack:
        isolated = bool(os.getenv("OMEN_ISOLATED_EDGE"))
        root = stack.enter_context(server("--heartbeat-ms", "600000", token=token,
                                          port=9110 if isolated else 0))
        heartbeat_ms = "30000" if args.heartbeat_seconds else "600000"
        if isolated:
            if args.edges != 1 or args.ports != 8:
                raise ValueError("isolated mode requires one edge with eight listeners")
            edges = [SimpleNamespace(pid=1, port=9120, ports=range(9120, 9120 + args.ports))]
        else:
            edges = [stack.enter_context(server("--heartbeat-ms", heartbeat_ms, "--fanout-rate",
                                                str(args.rate), "--writers", str(args.writers),
                                                "--upstream", f"{LOCAL}:{root.port}/hot",
                                                listeners=args.ports)) for _ in range(args.edges)]
        ports = [port for edge in edges for port in edge.ports]
        until(lambda: all(get(e.port, "/health") for e in edges))
        initial_disconnects = sum(get(e.port)["upstream_disconnects"] for e in edges)
        pub = stack.enter_context(client(root.port, "/pub/hot", token=token))
        pub.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        ctx = multiprocessing.get_context("spawn")
        pipes, workers = [], []
        kernel = {"empty": kernel_snapshot()}
        empty = snapshot(edges, isolated)
        started = time.monotonic()
        try:
            for i, port in enumerate(ports):
                a, b = ctx.Pipe()
                count = args.clients // len(ports) + int(i < args.clients % len(ports))
                worker = ctx.Process(target=readers, args=(port, count, b, args.bytes, args.burst,
                                                          args.profile, args.ready))
                worker.start()
                b.close()
                workers.append(worker)
                pipes.append(a)
            connected = collect(pipes, 180)
            elapsed = time.monotonic() - started
            if connected != args.clients or sum(get(e.port)["subscribers"] for e in edges) != connected:
                raise RuntimeError("subscriber totals disagree")
            print(f"{connected} upgraded sockets, edges={args.edges}, {elapsed:.2f}s setup", flush=True)
            loaded = snapshot(edges, isolated)
            rss = loaded["rss_mib"] + snapshot([root])["rss_mib"]
            resources = {"loaded": resident(loaded), "empty": resident(empty),
                         "setup_cpu_ms": round(cpu_delta(empty, loaded)["cpu_ms"], 3)}
            if args.idle > 0:
                time.sleep(args.idle)
                idle = snapshot(edges, isolated)
                resources["idle_core_pct"] = round(cpu_delta(loaded, idle)["cpu_ms"] /
                                                    (idle["clock"] - loaded["clock"]) / 10, 4)
                resources["idle"] = resident(idle)
            kernel["connected"] = kernel_snapshot()
            print("resources", json.dumps(resources), flush=True)
            times, profiles = [], []
            warmup = None
            verified = 0
            for batch in range(args.rounds + 1):  # one warmup
                first = batch * args.burst
                data = b"".join(frame(payload(n, args.bytes)) for n in range(first, first + args.burst))
                for p in pipes:
                    p.send(first)
                if args.profile:
                    before = snapshot(edges, isolated)
                start = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
                pub.sendall(data)
                received = collect(pipes, 30)
                duration = (time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW) - start) / 1e6
                if received != args.clients * args.burst:
                    raise RuntimeError("incomplete round")
                if args.profile:
                    after = snapshot(edges, isolated)
                    values = sample_round(pipes, edges, root, start, duration)
                    values.update(cpu_delta(before, after))
                    print("profile", json.dumps({k: round(v, 3) for k, v in values.items()}), flush=True)
                    if batch:
                        profiles.append(values)
                    else:
                        warmup = {k: round(v, 4) for k, v in values.items()}
                if batch:
                    times.append(duration)
                    verified += received
                print(f"batch {batch} verified {received} deliveries in {duration:.2f} ms", flush=True)
            resources["final"] = resident(snapshot(edges, isolated))
            if args.heartbeat_seconds:
                print("Measuring CPU with 30s Ping/Pong after 32s warmup", flush=True)
                resources["heartbeat"] = heartbeat_idle(pipes, edges, isolated, args.heartbeat_seconds)
            kernel["final"] = kernel_snapshot()
            if profiles:
                resources["mean_cpu_ms"] = round(statistics.mean(r["cpu_ms"] for r in profiles), 4)
            reports = [get(e.port) for e in edges]
            expected = (args.rounds + 1) * args.burst
            root_report = get(root.port)
            if root_report["deliveries"] != expected * args.edges:
                raise RuntimeError("root delivery count mismatch")
            if sum(r["subscribers"] for r in reports) != connected:
                raise RuntimeError("lost subscribers")
            if sum(r["deliveries"] for r in reports) != expected * args.clients:
                raise RuntimeError("edge delivery count mismatch")
            if sum(r["upstream_disconnects"] for r in reports) != initial_disconnects:
                raise RuntimeError("unexpected parent disconnection")
            if any(r["slow_disconnects"] or r["pending_bytes"] or r["input_overloads"] or r["input_bytes"]
                   or r["overloads"] or r["fanout_bytes"] or r["protocol_errors"] or r["timeouts"]
                   or r["rejected"] or r["poll_errors"] or r["accept_backoffs"] for r in [root_report, *reports]):
                raise RuntimeError("relay errors or pending bytes after run")
            peak_ms = max(r["peak_fanout_ns"] for r in reports) / 1e6
            print(json.dumps(dict(vars(args), verified=verified, setup_s=round(elapsed, 3),
                  edge_resources=resources, linux_kernel=kernel if kernel["empty"] else {},
                  warmup=warmup,
                  profile_median={k: round(statistics.median(r[k] for r in profiles), 4)
                                  for k in profiles[0]} if profiles else {},
                  peak_edge_fanout_ms=round(peak_ms, 2),
                  server_rss_mib=rss, median_ms=round(statistics.median(times), 2),
                  p95_ms=round(sorted(times)[math.ceil(.95 * len(times)) - 1], 2),
                  deliveries_per_second=round(1000 * verified / sum(times))), indent=2))
        finally:
            for p in pipes:
                try:
                    p.send(None)
                except (BrokenPipeError, EOFError):
                    pass
                p.close()
            failed = []
            for worker in workers:
                worker.join(30)
                if worker.is_alive():
                    worker.terminate()
                    worker.join()
                if worker.exitcode:
                    failed.append(worker.pid)
            if failed and sys.exc_info()[0] is None:
                raise RuntimeError(f"reader processes failed: {failed}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name, default in [("rate", 0), ("ports", 1), ("clients", 1000), ("edges", 2), ("bytes", 64), ("rounds", 5), ("burst", 1)]:
        parser.add_argument("--" + name, type=int, default=default)
    parser.add_argument("--writers", type=int, default=2, help="edge writer count")
    parser.add_argument("--heartbeat-seconds", type=float, default=0,
                        help="after a short run, measure idle CPU with 30s Ping/Pong")
    parser.add_argument("--idle", type=float, default=0, help="sample idle CPU over this many seconds")
    parser.add_argument("--profile", action="store_true", help="time individual verified reads and edge stages")
    parser.add_argument("--ready", action="store_true", help="drain readers in readiness order")
    args = parser.parse_args()
    if args.writers < 1 or args.writers > 32 or args.idle < 0 or args.heartbeat_seconds < 0:
        parser.error("expected 1..32 writers and nonnegative durations")
    if not (args.ports > 0 and args.edges > 0 and args.rate >= 0
            and args.edges * args.ports <= args.clients and args.rounds >= 1 and args.burst >= 1
            and 8 <= args.bytes <= 65536):
        parser.error("expected clients >= ports * edges, positive rounds and burst, and 8..65536 bytes")
    run(args)
