from __future__ import annotations

import base64
import hashlib
import json
import os
import select
import shutil
import socket
import ssl
import struct
import sys
import termios
import tty
from urllib.parse import urlparse


WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WebSocketError(RuntimeError):
    pass


class WebSocketConnection:
    def __init__(self, url: str) -> None:
        parsed = urlparse(url)
        if parsed.scheme not in {"ws", "wss"} or not parsed.hostname:
            raise WebSocketError("WebSocket 地址格式错误")
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        raw_socket = socket.create_connection(
            (parsed.hostname, port),
            timeout=20,
        )
        if parsed.scheme == "wss":
            context = ssl.create_default_context()
            self.socket = context.wrap_socket(
                raw_socket,
                server_hostname=parsed.hostname,
            )
        else:
            self.socket = raw_socket
        self._buffer = bytearray()
        self._handshake(parsed)
        self.socket.settimeout(None)

    def _handshake(self, parsed: object) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        default_port = 443 if parsed.scheme == "wss" else 80
        host = parsed.hostname
        if parsed.port and parsed.port != default_port:
            host = f"{host}:{parsed.port}"
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Sec-WebSocket-Protocol: JMS-KOKO\r\n"
            f"Origin: {parsed.scheme}://{host}\r\n"
            "\r\n"
        )
        self.socket.sendall(request.encode())
        response = bytearray()
        while b"\r\n\r\n" not in response:
            chunk = self.socket.recv(4096)
            if not chunk:
                raise WebSocketError("WebSocket 握手时连接被关闭")
            response.extend(chunk)
            if len(response) > 65536:
                raise WebSocketError("WebSocket 握手响应过大")
        header_block, remaining = response.split(b"\r\n\r\n", 1)
        lines = header_block.decode("iso-8859-1").split("\r\n")
        if len(lines) < 1 or " 101 " not in f" {lines[0]} ":
            raise WebSocketError(f"WebSocket 握手失败：{lines[0]}")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(
            hashlib.sha1((key + WEBSOCKET_GUID).encode()).digest()
        ).decode()
        if headers.get("sec-websocket-accept") != expected:
            raise WebSocketError("WebSocket 握手校验失败")
        self._buffer.extend(remaining)

    def _read_exact(self, size: int) -> bytes:
        while len(self._buffer) < size:
            chunk = self.socket.recv(max(4096, size - len(self._buffer)))
            if not chunk:
                raise EOFError
            self._buffer.extend(chunk)
        value = bytes(self._buffer[:size])
        del self._buffer[:size]
        return value

    def receive(self) -> tuple[int, bytes]:
        first, second = self._read_exact(2)
        opcode = first & 0x0F
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        mask = self._read_exact(4) if second & 0x80 else b""
        payload = self._read_exact(length)
        if mask:
            payload = bytes(
                value ^ mask[index % 4]
                for index, value in enumerate(payload)
            )
        return opcode, payload

    def send(self, opcode: int, payload: bytes = b"") -> None:
        first = 0x80 | opcode
        length = len(payload)
        if length < 126:
            header = struct.pack("!BB", first, 0x80 | length)
        elif length <= 65535:
            header = struct.pack("!BBH", first, 0x80 | 126, length)
        else:
            header = struct.pack("!BBQ", first, 0x80 | 127, length)
        mask = os.urandom(4)
        masked = bytes(
            value ^ mask[index % 4]
            for index, value in enumerate(payload)
        )
        self.socket.sendall(header + mask + masked)

    def send_json(self, value: dict[str, object]) -> None:
        self.send(
            0x1,
            json.dumps(value, ensure_ascii=False).encode(),
        )

    def close(self) -> None:
        try:
            self.send(0x8)
        except OSError:
            pass
        self.socket.close()


def run_terminal(url: str, remote_command: str = "") -> int:
    connection = WebSocketConnection(url)
    stdin_fd = sys.stdin.fileno()
    interactive = not remote_command and os.isatty(stdin_fd)
    original_terminal = None
    terminal_id = ""
    command_sent = False
    exit_code = 0

    if interactive:
        original_terminal = termios.tcgetattr(stdin_fd)
        tty.setraw(stdin_fd)

    try:
        while True:
            readers: list[object] = [connection.socket]
            if interactive and terminal_id:
                readers.append(stdin_fd)
            ready, _, _ = select.select(readers, [], [], 1)
            if stdin_fd in ready:
                data = os.read(stdin_fd, 4096)
                if not data:
                    break
                connection.send(0x2, data)
            if connection.socket not in ready:
                continue
            try:
                opcode, payload = connection.receive()
            except EOFError:
                break
            if opcode == 0x8:
                break
            if opcode == 0x9:
                connection.send(0xA, payload)
                continue
            if opcode == 0x2:
                sys.stdout.buffer.write(payload)
                sys.stdout.buffer.flush()
                continue
            if opcode != 0x1:
                continue
            try:
                message = json.loads(payload)
            except json.JSONDecodeError:
                continue
            message_type = message.get("type")
            if message_type == "CONNECT":
                terminal_id = str(message.get("id") or "")
                size = shutil.get_terminal_size((120, 40))
                init_data = json.dumps(
                    {
                        "cols": size.columns,
                        "rows": size.lines,
                        "code": "",
                    }
                )
                connection.send_json(
                    {
                        "id": terminal_id,
                        "type": "TERMINAL_INIT",
                        "data": init_data,
                    }
                )
                if remote_command and not command_sent:
                    connection.send(
                        0x2,
                        f"{remote_command}\r\nexit\r\n".encode(),
                    )
                    command_sent = True
            elif message_type == "CLOSE":
                break
            elif message_type == "TERMINAL_ERROR":
                error = message.get("err") or message.get("data")
                print(f"\nJumpServer：{error}", file=sys.stderr)
                exit_code = 1
                break
    finally:
        if original_terminal is not None:
            termios.tcsetattr(stdin_fd, termios.TCSADRAIN, original_terminal)
        connection.close()
    return exit_code
