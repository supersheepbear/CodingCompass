"""Mini WebSocket and CDP client for browser_check."""

import base64
import json
import os
import socket
import struct
import time
from typing import Any
import urllib.parse


class MiniWS:
    def __init__(self, ws_url: str, timeout: float = 10.0):
        p = urllib.parse.urlparse(ws_url)
        self.host = p.hostname or "127.0.0.1"
        self.port = p.port or 80
        path = p.path + (f"?{p.query}" if p.query else "")
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
            f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        res = b""
        while b"\r\n\r\n" not in res:
            c = self.sock.recv(4096)
            if not c:
                raise ConnectionError("WebSocket handshake failed")
            res += c

    def send_json(self, obj: dict[str, Any]):
        payload = json.dumps(obj).encode("utf-8")
        mask = os.urandom(4)
        length = len(payload)
        head = bytearray([0x81])
        if length < 126:
            head.append(0x80 | length)
        elif length <= 0xFFFF:
            head.append(0x80 | 126)
            head.extend(struct.pack(">H", length))
        else:
            head.append(0x80 | 127)
            head.extend(struct.pack(">Q", length))
        head.extend(mask)
        self.sock.sendall(head + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("WebSocket closed")
            buf.extend(chunk)
        return bytes(buf)

    def recv_message(self, timeout: float | None = None) -> str | None:
        if timeout is not None:
            self.sock.settimeout(timeout)
        try:
            parts = []
            while True:
                b1, b2 = self.recv_exact(2)
                fin, opcode = bool(b1 & 0x80), b1 & 0x0F
                is_masked, length = bool(b2 & 0x80), b2 & 0x7F
                if length == 126:
                    length = struct.unpack(">H", self.recv_exact(2))[0]
                elif length == 127:
                    length = struct.unpack(">Q", self.recv_exact(8))[0]
                mask = self.recv_exact(4) if is_masked else None
                data = self.recv_exact(length)
                if mask:
                    data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
                if opcode == 0x8:
                    return None
                if opcode == 0x9:
                    self.sock.sendall(bytearray([0x8A, 0x80 | len(data)]) + (mask or os.urandom(4)) + data)
                    continue
                if opcode in (0x1, 0x0):
                    parts.append(data)
                    if fin:
                        return b"".join(parts).decode("utf-8", errors="replace")
        except socket.timeout:
            return None

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


class CDPClient:
    def __init__(self, ws: MiniWS):
        self.ws = ws
        self.next_id = 1
        self.console_errors: list[str] = []
        self.page_errors: list[str] = []
        self.external_requests: list[str] = []

    def handle_event(self, method: str, params: dict[str, Any]):
        if method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            parts = [str(a.get("value", a.get("description", ""))) for a in params.get("args", [])]
            self.console_errors.append(" ".join(parts) or "console.error")
        elif method == "Log.entryAdded" and params.get("entry", {}).get("level") == "error":
            self.console_errors.append(params["entry"].get("text", "log.error"))
        elif method == "Runtime.exceptionThrown":
            dt = params.get("exceptionDetails", {})
            desc = dt.get("exception", {}).get("description") or dt.get("text") or "Uncaught exception"
            self.page_errors.append(desc)
        elif method == "Network.requestWillBeSent":
            url = params.get("request", {}).get("url", "")
            p = urllib.parse.urlparse(url)
            if p.scheme in ("http", "https", "ws", "wss"):
                host = (p.hostname or "").lower()
                if host not in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
                    if url not in self.external_requests:
                        self.external_requests.append(url)

    def send_cmd(self, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        msg_id = self.next_id
        self.next_id += 1
        self.ws.send_json({"id": msg_id, "method": method, "params": params or {}})
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = self.ws.recv_message(timeout=max(0.1, deadline - time.time()))
            if not raw:
                continue
            msg = json.loads(raw)
            if "method" in msg:
                self.handle_event(msg["method"], msg.get("params", {}))
            elif msg.get("id") == msg_id:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", "CDP error"))
                return msg.get("result", {})
        raise TimeoutError(f"Timeout waiting for CDP response: {method}")

    def drain_events(self, duration: float = 0.1):
        deadline = time.time() + duration
        while time.time() < deadline:
            raw = self.ws.recv_message(timeout=max(0.05, deadline - time.time()))
            if raw:
                try:
                    msg = json.loads(raw)
                    if "method" in msg:
                        self.handle_event(msg["method"], msg.get("params", {}))
                except Exception:
                    pass

    def evaluate(self, expr: str, timeout: float = 10.0) -> Any:
        res = self.send_cmd(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        if res.get("exceptionDetails"):
            dt = res["exceptionDetails"]
            raise RuntimeError(dt.get("exception", {}).get("description") or dt.get("text") or "Eval exception")
        return res.get("result", {}).get("value")
