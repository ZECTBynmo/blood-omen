"""Independent loopback WebSocket client for tests and the load harness."""
import base64
from contextlib import contextmanager
import hashlib
import http.client
import json
import os
import socket
import struct
import subprocess
import time

LOCAL = "127.0.0.1"
BINARY = os.environ.get("OMEN_BIN", "bin/omen")
GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


@contextmanager
def server(*flags, token="", port=0, listeners=1):
    command = [BINARY, "--listen", f"{LOCAL}:{port}", *flags]
    command += ["--listen", f"{LOCAL}:0"] * (listeners - 1)
    env = dict(os.environ, OMEN_PUBLISH_TOKEN=token)
    proc = subprocess.Popen(command, env=env, stderr=subprocess.PIPE, text=True)
    try:
        proc.ports = []
        for _ in range(listeners):
            log = proc.stderr.readline()
            if not log.startswith("omen listening on "):
                raise RuntimeError(f"{command} failed to start: {log}")
            proc.ports.append(int(log.rsplit(":", 1)[1]))
        proc.port = proc.ports[0]
        yield proc
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            _, log = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
        if proc.returncode:
            raise RuntimeError(f"relay exited with {proc.returncode}: {log}")


def get(port, path="/metrics"):
    conn = http.client.HTTPConnection(LOCAL, port, timeout=3)
    try:
        conn.request("GET", path)
        return json.loads(conn.getresponse().read())
    finally:
        conn.close()


def until(predicate, timeout=6):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise TimeoutError("timed out waiting for relay state")
        time.sleep(0.025)


def request(port, path, token="", extra=b""):
    key = base64.b64encode(os.urandom(16))
    accept = base64.b64encode(hashlib.sha1(key + GUID).digest())
    auth = f"Authorization: Bearer {token}\r\n".encode() if token else b""
    head = (
        f"GET {path} HTTP/1.1\r\nHost: {LOCAL}:{port}\r\n".encode()
        + b"Connection: keep-alive, Upgrade\r\nUpgrade: websocket\r\n"
        + b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: " + key + b"\r\n"
        + auth + extra + b"\r\n"
    )
    return head, accept


def upgrade(sock, port, path, token="", status=101, extra=b""):
    head, accept = request(port, path, token, extra)
    sock.sendall(head)
    reply = b""
    while b"\r\n\r\n" not in reply:
        chunk = sock.recv(4096)
        if not chunk or len(reply) > 8192:
            raise RuntimeError(f"incomplete handshake: {reply!r}")
        reply += chunk
    if int(reply.split()[1]) != status:
        raise RuntimeError(f"unexpected handshake: {reply!r}")
    if status == 101 and b"Sec-WebSocket-Accept: " + accept + b"\r\n" not in reply:
        raise RuntimeError("invalid server handshake key")
    return sock


def client(port, path, **options):
    sock = socket.create_connection((LOCAL, port), timeout=5)
    try:
        return upgrade(sock, port, path, **options)
    except Exception:
        sock.close()
        raise


def exact(sock, n):
    data = sock.recv(n)
    while len(data) < n:
        more = sock.recv(n - len(data))
        if not more:
            raise EOFError(f"peer closed after {len(data)} of {n} bytes")
        data += more
    return data


def frame(payload, opcode=2, fin=True, masked=True):
    size = len(payload)
    flag = 128 if masked else 0
    header = bytes([(128 if fin else 0) | opcode])
    if size < 126:
        header += bytes([flag | size])
    elif size < 65536:
        header += struct.pack(">BH", flag | 126, size)
    else:
        header += struct.pack(">BQ", flag | 127, size)
    if not masked:
        return header + payload
    key = os.urandom(4)
    return header + key + bytes(x ^ key[i % 4] for i, x in enumerate(payload))


def receive(sock):
    first, size = exact(sock, 2)
    if not first & 128 or size & 128:
        raise ValueError("expected a final, unmasked server frame")
    if size == 126:
        size = int.from_bytes(exact(sock, 2), "big")
    elif size == 127:
        size = int.from_bytes(exact(sock, 8), "big")
    return first & 15, exact(sock, size) if size else b""
