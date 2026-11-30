import base64
import hashlib
import json
from pathlib import Path
import socket
import struct
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app_server import CodexRpc, RpcError


def read_exact(stream, size):
    data = bytearray()
    while len(data) < size:
        part = stream.read(size - len(data))
        if not part:
            raise EOFError()
        data.extend(part)
    return bytes(data)


def read_frame(stream):
    first, second = read_exact(stream, 2)
    if not second & 0x80:
        raise AssertionError("Client frames must be masked")
    size = second & 127
    if size == 126:
        size = struct.unpack("!H", read_exact(stream, 2))[0]
    elif size == 127:
        size = struct.unpack("!Q", read_exact(stream, 8))[0]
    mask = read_exact(stream, 4)
    data = read_exact(stream, size)
    return first & 15, bytes(value ^ mask[i % 4] for i, value in enumerate(data))


def frame(data, opcode=1, final=True):
    if isinstance(data, dict):
        data = json.dumps(data).encode()
    first = bytes([(128 if final else 0) | opcode])
    if len(data) < 126:
        return first + bytes([len(data)]) + data
    if len(data) < 65536:
        return first + bytes([126]) + struct.pack("!H", len(data)) + data
    return first + bytes([127]) + struct.pack("!Q", len(data)) + data


class FakeProxy:
    def __init__(self, handler, invalid_handshake=False):
        self.client, self.server = socket.socketpair()
        self.stdin = self.client.makefile("wb", buffering=0)
        self.stdout = self.client.makefile("rb", buffering=0)
        self.stopped = False
        self.errors = []
        self.handler = handler
        self.invalid_handshake = invalid_handshake
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        stream = self.server.makefile("rb", buffering=0)
        try:
            header = bytearray()
            while not header.endswith(b"\r\n\r\n"):
                header.extend(read_exact(stream, 1))
            fields = dict(line.split(":", 1) for line in header.decode().split("\r\n") if ":" in line)
            key = fields["Sec-WebSocket-Key"].strip()
            accept = base64.b64encode(hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
            ).digest()).decode()
            if self.invalid_handshake:
                accept = "wrong"
            self.server.sendall((
                "HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\n"
                f"Upgrade: websocket\r\nSec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode())
            if self.invalid_handshake:
                return
            opcode, payload = read_frame(stream)
            initialize = json.loads(payload)
            assert opcode == 1 and initialize["method"] == "initialize"
            self.server.sendall(frame({"id": initialize["id"], "result": {"ok": True}}))
            _, payload = read_frame(stream)
            assert json.loads(payload)["method"] == "initialized"
            self.handler(self.server, stream)
        except (EOFError, OSError):
            pass
        except Exception as exc:
            self.errors.append(exc)
        finally:
            stream.close()

    def poll(self):
        return 0 if self.stopped else None

    def terminate(self):
        self.stopped = True
        try:
            self.client.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.client.close()
        self.server.close()

    kill = terminate

    def wait(self, timeout=None):
        self.thread.join(timeout)
        return 0


class AppServerTests(unittest.TestCase):
    def connect(self, handler, **kwargs):
        proxy = FakeProxy(handler, kwargs.pop("invalid_handshake", False))
        patcher = patch("app_server.subprocess.Popen", return_value=proxy)
        mock_popen = patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(proxy.terminate)
        rpc = CodexRpc(["test-codex"], timeout=1, **kwargs)
        self.addCleanup(rpc.close)
        return rpc, proxy, mock_popen

    def test_rpc_notifications_fragmentation_and_ping(self):
        def handle(sock, stream):
            _, payload = read_frame(stream)
            request = json.loads(payload)
            sock.sendall(frame({"method": "item/completed", "params": {"threadId": "abc"}}))
            sock.sendall(frame(b"alive", opcode=9))
            opcode, pong = read_frame(stream)
            self.assertEqual((opcode, pong), (10, b"alive"))
            response = json.dumps({"id": request["id"], "result": {"value": "\u4e2d\u6587"}}).encode()
            sock.sendall(frame(response[:17], final=False) + frame(response[17:], opcode=0))
            read_frame(stream)
        rpc, proxy, popen = self.connect(handle, socket_path="test.sock")
        self.assertEqual(rpc.request("thread/read", {}), {"value": "中文"})
        self.assertEqual(rpc.next_notification()["method"], "item/completed")
        self.assertEqual(popen.call_args.args[0], ["test-codex", "app-server", "proxy", "--sock", "test.sock"])
        rpc.close()
        self.assertTrue(proxy.stopped)
        self.assertFalse(proxy.errors)

    def test_extended_frame_lengths_in_both_directions(self):
        def handle(sock, stream):
            for size in (300, 70000):
                _, payload = read_frame(stream)
                request = json.loads(payload)
                self.assertEqual(len(request["params"]["text"]), size)
                sock.sendall(frame({"id": request["id"], "result": "x" * size}))
            read_frame(stream)
        rpc, proxy, _ = self.connect(handle)
        for size in (300, 70000):
            self.assertEqual(len(rpc.request("test", {"text": "x" * size})), size)
        rpc.close()
        self.assertFalse(proxy.errors)

    def test_explicit_rpc_error_keeps_code_and_message(self):
        def handle(sock, stream):
            _, payload = read_frame(stream)
            request = json.loads(payload)
            sock.sendall(frame({"id": request["id"], "error": {"code": -32602, "message": "bad thread"}}))
            read_frame(stream)
        rpc, _, _ = self.connect(handle)
        with self.assertRaises(RpcError) as result:
            rpc.request("thread/read", {})
        self.assertEqual(result.exception.code, -32602)
        self.assertEqual(result.exception.message, "bad thread")

    def test_timeout_does_not_turn_into_explicit_rpc_failure(self):
        waiting = threading.Event()
        def handle(sock, stream):
            read_frame(stream)
            waiting.wait(1)
        rpc, _, _ = self.connect(handle)
        with self.assertRaises(TimeoutError):
            rpc.request("thread/start", {}, timeout=0.02)
        waiting.set()

    def test_request_deadline_survives_continuous_notifications(self):
        rpc, _, _ = self.connect(lambda _sock, stream: read_frame(stream))
        with patch.object(rpc, "_receive", return_value={"method": "busy", "params": {}}):
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                rpc.request("thread/read", {}, timeout=0.02)
            self.assertLess(time.monotonic() - started, 0.5)

    def test_notification_deadline_survives_continuous_other_responses(self):
        rpc, _, _ = self.connect(lambda _sock, stream: read_frame(stream))
        with patch.object(rpc, "_receive", return_value={"id": 99, "result": {}}):
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                rpc.next_notification(timeout=0.02)
            self.assertLess(time.monotonic() - started, 0.5)

    def test_close_frame_reports_disconnect(self):
        def handle(sock, stream):
            read_frame(stream)
            sock.sendall(frame(b"", opcode=8))
        rpc, _, _ = self.connect(handle)
        with self.assertRaises(ConnectionError):
            rpc.request("thread/read", {})

    def test_invalid_handshake_is_rejected(self):
        proxy = FakeProxy(lambda *_: None, invalid_handshake=True)
        self.addCleanup(proxy.terminate)
        with patch("app_server.subprocess.Popen", return_value=proxy):
            with self.assertRaises(ConnectionError):
                CodexRpc(["test-codex"], timeout=1)
        self.assertTrue(proxy.stopped)


if __name__ == "__main__":
    unittest.main()
