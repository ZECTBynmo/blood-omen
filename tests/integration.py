"""Black-box tests of a release binary using independent HTTP and frame parsing."""
from contextlib import ExitStack
import resource
import socket
import struct
import unittest

from wire import LOCAL, client, frame, get, receive, request, server, until, upgrade


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

    def start(self, *args, **options):
        return self.stack.enter_context(server(*args, **options)).port

    def connect(self, port, path="/sub/red", **options):
        return self.stack.enter_context(client(port, path, **options))

    def publisher(self, port):
        return self.connect(port, "/pub/red", token="test")

    def test_routes(self):
        port = self.start("--origin", "https://example.test", token="test")
        for path, code, extra in [
            ("/sub/red/extra", 400, b""),
            ("/sub/red?query", 400, b""),
            ("/sub/", 400, b""),
            ("/sub/red", 400, b"sec-websocket-key: duplicate\r\n"),
            ("/sub/red", 400, b"Sec-WebSocket-Version: 13\r\n"),
            ("/sub/red", 400, b"Content-Length: 1\r\n"),
            ("/sub/red", 403, b"Origin: https://wrong.test\r\n"),
            ("/pub/red", 403, b"Authorization: Bearer wrong\r\n"),
            ("/pub/red", 403, b""),
            ("/pub/red", 400, b"Authorization: Bearer test\r\nAuthorization: bad\r\n"),
            ("/other", 404, b""),
        ]:
            with self.subTest(path=path, code=code, extra=extra):
                self.connect(port, path, status=code, extra=extra)
        self.connect(port, extra=b"Origin: https://example.test\r\n")
        self.connect(self.start(), "/pub/red", token="test", status=403)
        self.assertEqual(get(port)["subscribers"], 1)

    def test_split_handshake_coalesced_frames_and_opcode_order(self):
        port = self.start(token="test")
        target = self.connect(port)
        other = self.connect(port, "/sub/blue")
        pub = self.stack.enter_context(socket.create_connection((LOCAL, port), timeout=3))
        head, accept = request(port, "/pub/red", token="test")
        pub.sendall(head[:17])
        pub.sendall(head[17:-1])
        pub.sendall(head[-1:] + frame(b"first", 1) + frame(b"second"))
        self.assertIn(accept, pub.recv(4096))
        self.assertEqual(receive(target), (1, b"first"))
        self.assertEqual(receive(target), (2, b"second"))
        # The other topic's first frame must be its own Pong.
        other.sendall(frame(b"barrier", 9))
        self.assertEqual(receive(other), (10, b"barrier"))
        for size in (0, 125, 126, 65535, 65536):
            body = b"x" * size
            data = frame(body)
            pub.sendall(data[:1])
            pub.sendall(data[1:5])
            pub.sendall(data[5:])
            self.assertEqual(receive(target), (2, body))
        pub.sendall(frame(b"last", 1) + frame(b"\x03\xe8bye", 8))
        self.assertEqual(receive(pub), (8, b"\x03\xe8bye"))
        self.assertEqual(receive(target), (1, b"last"))

    def test_fragments_and_control(self):
        port = self.start(token="test")
        target = self.connect(port)
        pub = self.publisher(port)
        pub.sendall(frame(b"a\xf0\x9f", 1, False) + frame(b"hi", 9) +
                    frame(b"\x8c", 0, False) + frame(b"\x8d", 0))
        self.assertEqual(receive(pub), (10, b"hi"))
        self.assertEqual(receive(target), (1, "a🌍".encode()))
        target.sendall(frame(b"", 8))
        self.assertEqual(receive(target), (8, b""))
        self.assertEqual(target.recv(1), b"")
        until(lambda: get(port)["topics"] == 0)

    def test_protocol_rejections(self):
        port = self.start("--max-message", "128", token="test")
        cases = [
            (frame(b"no mask", masked=False), 1002),
            (frame(b"bad", 9, False), 1002),
            (frame(b"x", 0), 1002),
            (frame(b"start", 1, False) + frame(b"oops"), 1002),
            (frame(b"\xff", 1), 1007),
            (frame(b"x" * 126 + b"\xff", 1), 1007),
            (frame(b"\xc0", 1, False) + frame(b"\x80", 0), 1007),
            (frame(b"\x03\xe8\xff", 8), 1007),
            (frame(b"\x03\xedbad", 8), 1002),
            (b"\x81\xfe\x00\x01", 1002),
            (b"\x81\xff" + (65535).to_bytes(8, "big"), 1002),
            (frame(b"x" * 100, 2, False) + frame(b"x" * 30, 0), 1009),
            (frame(b"x" * 129), 1009),
            (b"\x82\xfe\x00\x01", 1002),
        ]
        for data, code in cases:
            with self.subTest(code=code):
                sock = self.publisher(port)
                sock.sendall(data)
                self.assertEqual(receive(sock), (8, struct.pack(">H", code)))
        target = self.connect(port)
        target.sendall(frame(b"no writes"))
        self.assertEqual(receive(target), (8, struct.pack(">H", 1008)))
        self.assertEqual(get(port)["messages"], 0)

    def test_declared_limits_before_body_and_independent_controls(self):
        port = self.start("--max-message", "4", token="test")
        reader = self.connect(port)
        pub = self.publisher(port)
        pub.sendall(frame(b"ping!" * 25, 9))
        self.assertEqual(receive(pub), (10, b"ping!" * 25))
        pub.sendall(frame(b"ok") + frame(b"12345")[:2])
        self.assertEqual(receive(reader), (2, b"ok"))
        self.assertEqual(receive(pub), (8, struct.pack(">H", 1009)))
        pub = self.publisher(port)
        pub.sendall(frame(b"abc", 2, False) + frame(b"de", 0)[:2])
        self.assertEqual(receive(pub), (8, struct.pack(">H", 1009)))
        self.assertEqual(get(port)["input_bytes"], 0)

    def test_retained_input_budget_and_cleanup(self):
        port = self.start("--max-total-input", "32", token="test")
        reader = self.connect(port)
        pub = self.publisher(port)
        other = self.publisher(port)
        pub.sendall(frame(b"a" * 16, 2, False))
        until(lambda: get(port)["input_bytes"] == 16)
        tail = frame(b"b" * 16, 0)
        pub.sendall(tail[:16])
        until(lambda: get(port)["input_bytes"] == 32)
        other.sendall(frame(b"x", 2, False))
        self.assertEqual(receive(other), (8, struct.pack(">H", 1013)))
        self.assertEqual(get(port)["input_bytes"], 32)
        pub.sendall(tail[16:])
        self.assertEqual(receive(reader), (2, b"a" * 16 + b"b" * 16))
        self.assertEqual(get(port)["input_bytes"], 0)
        pub.sendall(frame(b"a" * 24, 2, False) + tail[:4])
        until(lambda: get(port)["input_bytes"] == 28)
        pub.close()
        until(lambda: get(port)["input_bytes"] == 0)
        partial = self.stack.enter_context(socket.create_connection((LOCAL, port), timeout=3))
        partial.sendall(b"GET /sub/red HTTP/1.1\r\nHost: localhost\r\n")
        self.assertIn(b" 503 ", partial.recv(512))
        stats = get(port)
        self.assertEqual(stats["input_bytes"], 0)
        self.assertEqual(stats["input_overloads"], 2)
        self.assertEqual(stats["protocol_errors"], 0)

    def test_publisher_limit_recovers_on_disconnect(self):
        port = self.start("--max-publishers", "1", token="test")
        pub = self.publisher(port)
        self.connect(port, "/pub/red", token="test", status=503)
        pub.close()
        until(lambda: get(port)["publishers"] == 0)
        self.publisher(port)
        self.assertEqual(get(port)["publishers"], 1)

    def test_chain_and_reconnect(self):
        root = server(token="test")
        with root as proc:
            port = proc.port
            edge = self.start("--upstream", f"{LOCAL}:{port}/red", "--upstream", f"{LOCAL}:{port}/blue")
            leaf = self.start("--upstream", f"{LOCAL}:{edge}/red")
            until(lambda: get(leaf, "/health") and get(edge, "/health"))
            self.connect(edge, "/sub/unknown", status=404)
            self.connect(leaf, "/pub/red", token="test", status=403)
            readers = [self.connect(leaf) for _ in range(12)]
            pub = self.publisher(port)
            pub.sendall(frame(b"hello", 1) + frame(b"\xff"))
            for sub in readers:
                self.assertEqual(receive(sub), (1, b"hello"))
                self.assertEqual(receive(sub), (2, b"\xff"))
            self.assertEqual(get(port)["subscribers"], 2)
            self.assertEqual(get(port)["deliveries"], 2)
            self.assertEqual(get(leaf)["deliveries"], 24)
        until(lambda: not get(edge, "/health"))
        self.connect(edge, status=503)
        self.start(port=port, token="test")
        until(lambda: get(edge, "/health"))
        self.publisher(port).sendall(frame(b"resumed"))
        for sub in readers:
            self.assertEqual(receive(sub), (2, b"resumed"))

    def test_slow_consumer_does_not_skip_neighbors(self):
        port = self.start("--max-pending", "32768", token="test")
        slow = self.stack.enter_context(socket.socket())
        slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
        slow.settimeout(3)
        slow.connect((LOCAL, port))
        upgrade(slow, port, "/sub/red")
        fast = self.connect(port)
        pub = self.publisher(port)
        for n in range(500):
            data = n.to_bytes(4, "big") + b"x" * 16380
            pub.sendall(frame(data))
            self.assertEqual(receive(fast), (2, data))
            if n % 8 == 0 and get(port)["slow_disconnects"]:
                break
        stats = get(port)
        self.assertEqual(stats["slow_disconnects"], 1)
        self.assertEqual(stats["pending_bytes"], 0)
        self.assertEqual(stats["subscribers"], 1)
        pub.sendall(frame(b"still live"))
        self.assertEqual(receive(fast), (2, b"still live"))

    @unittest.skipIf(0 < resource.getrlimit(resource.RLIMIT_NOFILE)[0] < 384, "needs 384 file descriptors")
    def test_parallel_writers_with_membership_churn(self):
        port = self.start("--writers", "2", token="test")
        pub = self.publisher(port)
        readers = [self.connect(port) for _ in range(301)]
        for seq in range(3):
            data = [bytes((seq, n)) for n in range(4)]
            pub.sendall(b"".join(frame(body) for body in data))
            for reader in readers:
                self.assertEqual([receive(reader) for _ in data], [(2, body) for body in data])
            if seq != 2:
                for index in range(0, len(readers), 6):
                    readers[index].close()
                until(lambda: get(port)["subscribers"] == 250)
                for index in range(0, len(readers), 6):
                    readers[index] = self.connect(port)
        stats = get(port)
        self.assertEqual(stats["deliveries"], 301 * 12)
        self.assertEqual(stats["subscribers"], 301)
        self.assertEqual(stats["pending_bytes"], 0)
        self.assertEqual(stats["last_chunks"], 1)
        self.assertEqual(stats["last_fanout_ns"], sum(stats[f"last_{name}_ns"]
                                                     for name in ("prepare", "dispatch", "wait")))

    def test_publisher_state_is_scoped_to_connection(self):
        port = self.start(token="test")
        sub = self.connect(port)
        first = self.publisher(port)
        other = self.publisher(port)
        first.sendall(frame(b"before", 2, False) + frame(b"barrier", 9))
        self.assertEqual(receive(first), (10, b"barrier"))
        other.sendall(frame(b"middle"))
        self.assertEqual(receive(sub), (2, b"middle"))
        first.sendall(frame(b"after", 0))
        self.assertEqual(receive(sub), (2, b"beforeafter"))
        first.sendall(frame(b"unfinished", 2, False) + frame(b"partial")[:3])
        first.close()
        until(lambda: get(port)["publishers"] == 1)
        new = self.publisher(port)
        new.sendall(frame(b"fresh"))
        self.assertEqual(receive(sub), (2, b"fresh"))

    def test_shared_listeners_and_broadcast_budget(self):
        relay = self.stack.enter_context(server("--max-fanout", "12", listeners=2, token="test"))
        target = self.connect(relay.ports[1])
        pub = self.publisher(relay.port)
        pub.sendall(frame(b"ok"))
        self.assertEqual(receive(target), (2, b"ok"))
        pub.sendall(frame(b"too big"))
        self.assertEqual(pub.recv(1), b"")
        stats = get(relay.port)
        self.assertEqual(stats["overloads"], 1)
        self.assertEqual(stats["deliveries"], 1)
        self.assertEqual(stats["subscribers"], 1)

    def test_heartbeat_and_handshake_deadline(self):
        port = self.start("--heartbeat-ms", "200", "--handshake-ms", "200")
        idle = self.stack.enter_context(socket.create_connection((LOCAL, port), timeout=4))
        idle.sendall(b"GET /")
        reader = self.connect(port)
        self.assertEqual(receive(reader), (9, b""))
        reader.sendall(frame(b"", 10))
        self.assertEqual(receive(reader), (9, b""))
        self.assertEqual(idle.recv(1), b"")
        self.assertEqual(reader.recv(1), b"")
        self.assertGreaterEqual(get(port)["timeouts"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
