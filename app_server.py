"""Small JSON-RPC client for the running Codex app-server control socket."""

import base64
from collections import deque
import hashlib
import json
import os
import queue
import struct
import subprocess
import threading
import time


class RpcError(Exception):
    """The server explicitly rejected an RPC; transport errors are separate."""

    def __init__(self, code, message):
        self.code = code
        self.message = message
        super().__init__(f"RPC {code}: {message}")


class CodexRpc:
    """Connect via a proxy process, without starting or stopping the server.

    Construction connects and initializes. Request/notification consumption must
    happen on one caller thread. A timeout does not establish that a mutation
    failed: callers must not blindly retry non-idempotent requests.
    """

    def __init__(self, codex_command, socket_path=None, timeout=15):
        self.timeout = timeout
        self._queue = queue.Queue()
        self._notifications = deque()
        self._responses = {}
        self._write_lock = threading.Lock()
        self._ready = threading.Event()
        self._closed = False
        self._error = None
        self._id = 0
        self._key = base64.b64encode(os.urandom(16)).decode("ascii")
        command = [*codex_command, "app-server", "proxy"]
        if socket_path:
            command += ["--sock", socket_path]
        self._process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        try:
            handshake = (
                "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {self._key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            self._write(handshake.encode("ascii"))
            if not self._ready.wait(timeout):
                raise TimeoutError("Codex control socket handshake timed out")
            if self._error:
                raise self._error
            self.request("initialize", {
                "clientInfo": {"name": "codex-turn-guard", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            })
            self.notify("initialized", {})
        except Exception:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _write(self, data):
        with self._write_lock:
            if self._closed:
                raise ConnectionError("Codex proxy is closed")
            try:
                view = memoryview(data)
                while view:
                    written = self._process.stdin.write(view)
                    if not written:
                        raise ConnectionError("Codex proxy closed its input")
                    view = view[written:]
                self._process.stdin.flush()
            except (OSError, ValueError) as exc:
                raise ConnectionError("Could not write to Codex proxy") from exc

    def _send_frame(self, opcode, payload):
        length = len(payload)
        header = bytes([0x80 | opcode])
        if length < 126:
            header += bytes([0x80 | length])
        elif length < 65536:
            header += bytes([0x80 | 126]) + struct.pack("!H", length)
        else:
            header += bytes([0x80 | 127]) + struct.pack("!Q", length)
        mask = os.urandom(4)
        masked = bytes(value ^ mask[i % 4] for i, value in enumerate(payload))
        self._write(header + mask + masked)

    def _send_json(self, message):
        self._send_frame(1, json.dumps(message, ensure_ascii=False).encode("utf-8"))

    def notify(self, method, params):
        self._send_json({"jsonrpc": "2.0", "method": method, "params": params})

    def _receive(self, timeout):
        if self._queue.empty() and self._error:
            raise self._error
        try:
            message = self._queue.get(timeout=max(0, timeout))
        except queue.Empty as exc:
            raise TimeoutError("Timed out waiting for Codex app-server") from exc
        if isinstance(message, Exception):
            raise message
        return message

    def request(self, method, params, timeout=None):
        self._id += 1
        request_id = self._id
        self._send_json({
            "jsonrpc": "2.0", "id": request_id, "method": method, "params": params,
        })
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            message = self._responses.pop(request_id, None)
            if message is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for Codex app-server")
                message = self._receive(remaining)
            if "method" in message:
                self._notifications.append(message)
                continue
            if message.get("id") != request_id:
                self._responses[message.get("id")] = message
                continue
            if "error" in message:
                error = message["error"]
                raise RpcError(error.get("code"), error.get("message", "Unknown error"))
            if "result" not in message:
                raise ConnectionError("Codex returned an invalid RPC response")
            return message["result"]

    def next_notification(self, timeout=None):
        if self._notifications:
            return self._notifications.popleft()
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for Codex app-server notification")
            message = self._receive(remaining)
            if "method" in message:
                return message
            self._responses[message.get("id")] = message

    def _read_exact(self, size):
        result = bytearray()
        while len(result) < size:
            chunk = self._process.stdout.read(size - len(result))
            if not chunk:
                raise ConnectionError("Codex proxy disconnected")
            result.extend(chunk)
        return bytes(result)

    def _read_handshake(self):
        header = bytearray()
        while not header.endswith(b"\r\n\r\n"):
            header.extend(self._read_exact(1))
            if len(header) > 16384:
                raise ConnectionError("Codex WebSocket handshake is too large")
        lines = header.decode("ascii").split("\r\n")
        fields = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                fields[name.lower()] = value.strip()
        accept = base64.b64encode(hashlib.sha1(
            (self._key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
        ).digest()).decode("ascii")
        connection = {token.strip().lower() for token in fields.get("connection", "").split(",")}
        if (lines[0].split()[1:2] != ["101"]
                or fields.get("upgrade", "").lower() != "websocket"
                or "upgrade" not in connection
                or fields.get("sec-websocket-accept") != accept):
            raise ConnectionError("Codex control socket did not accept WebSocket upgrade")

    def _read_frame(self):
        first, second = self._read_exact(2)
        final, opcode = bool(first & 0x80), first & 0x0F
        if first & 0x70 or second & 0x80:
            raise ConnectionError("Unsupported Codex WebSocket frame flags")
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        if length > 32 * 1024 * 1024 or (opcode >= 8 and (not final or length > 125)):
            raise ConnectionError("Invalid Codex WebSocket frame length")
        return final, opcode, self._read_exact(length)

    def _read_loop(self):
        try:
            self._read_handshake()
            self._ready.set()
            fragments = None
            while not self._closed:
                final, opcode, payload = self._read_frame()
                if opcode == 8:
                    raise ConnectionError("Codex closed the WebSocket connection")
                if opcode == 9:
                    self._send_frame(10, payload)
                    continue
                if opcode == 10:
                    continue
                if opcode == 1 and fragments is None:
                    fragments = bytearray(payload)
                elif opcode == 0 and fragments is not None:
                    fragments.extend(payload)
                else:
                    raise ConnectionError("Unexpected Codex WebSocket frame")
                if len(fragments) > 32 * 1024 * 1024:
                    raise ConnectionError("Codex WebSocket message is too large")
                if final:
                    message = json.loads(fragments.decode("utf-8"))
                    if not isinstance(message, dict):
                        raise ConnectionError("Codex returned a non-object RPC message")
                    self._queue.put(message)
                    fragments = None
        except Exception as exc:
            self._error = exc if isinstance(exc, ConnectionError) else ConnectionError(str(exc))
            self._queue.put(self._error)
        finally:
            self._ready.set()

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait(timeout=2)
        self._reader.join(timeout=1)
        self._process.stdin.close()
        self._process.stdout.close()
