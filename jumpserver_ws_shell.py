from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import re
import secrets
import select
import shutil
import socket
import ssl
import struct
import sys
import termios
import threading
import time
from collections.abc import Callable
from urllib.parse import urlparse


WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
KEEPALIVE_INTERVAL_SECONDS = 25.0
ANSI_SEQUENCE = re.compile(
    rb"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[()][0-9A-Za-z])"
)
SHELL_PROMPT_ENDINGS = (
    b"$",
    b"#",
    b"%",
    b">",
    "➜".encode(),
    "❯".encode(),
)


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
        self.socket = raw_socket
        try:
            if parsed.scheme == "wss":
                context = ssl.create_default_context()
                self.socket = context.wrap_socket(
                    raw_socket,
                    server_hostname=parsed.hostname,
                )
            self._buffer = bytearray()
            self._handshake(parsed)
            self.socket.settimeout(None)
        except BaseException:
            self.socket.close()
            raise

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

    def has_buffered_frame(self) -> bool:
        """Return whether the local receive buffer contains a full frame."""
        if len(self._buffer) < 2:
            return False
        second = self._buffer[1]
        length = second & 0x7F
        header_size = 2
        if length == 126:
            if len(self._buffer) < 4:
                return False
            length = struct.unpack("!H", self._buffer[2:4])[0]
            header_size = 4
        elif length == 127:
            if len(self._buffer) < 10:
                return False
            length = struct.unpack("!Q", self._buffer[2:10])[0]
            header_size = 10
        if second & 0x80:
            header_size += 4
        return len(self._buffer) >= header_size + length

    def has_pending_input(self) -> bool:
        """Return whether WebSocket input is buffered locally."""
        if self.has_buffered_frame():
            return True
        pending = getattr(self.socket, "pending", None)
        return bool(pending and pending())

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
        try:
            self.socket.close()
        except OSError:
            pass


def _set_raw_input(stdin_fd: int, original: list[object]) -> None:
    """Enable raw keyboard input without disabling terminal output newlines."""
    mode = list(original)
    mode[6] = list(original[6])
    mode[0] &= ~(
        termios.BRKINT
        | termios.ICRNL
        | termios.INPCK
        | termios.ISTRIP
        | termios.IXON
    )
    mode[2] &= ~(termios.CSIZE | termios.PARENB)
    mode[2] |= termios.CS8
    mode[3] &= ~(
        termios.ECHO
        | termios.ICANON
        | termios.IEXTEN
        | termios.ISIG
    )
    mode[6][termios.VMIN] = 1
    mode[6][termios.VTIME] = 0
    termios.tcsetattr(stdin_fd, termios.TCSAFLUSH, mode)


def _terminal_size(stdin_fd: int) -> os.terminal_size:
    try:
        return os.get_terminal_size(stdin_fd)
    except OSError:
        return shutil.get_terminal_size((120, 40))


def _cancel_key_pressed(data: bytes) -> bool:
    return b"\x1b" in data or b"q" in data.lower() or b"\x03" in data


def _shell_prompt_visible(output: bytes) -> bool:
    clean = ANSI_SEQUENCE.sub(b"", output).replace(b"\r", b"\n")
    last_line = clean.rsplit(b"\n", 1)[-1].rstrip()
    return bool(last_line) and len(last_line) <= 512 and last_line.endswith(
        SHELL_PROMPT_ENDINGS
    )


def build_wrapped_command(remote_command: str, token: str) -> str:
    """Wrap remote_command in base64 + single-line sentinel execution so PTY echo never leaks into output."""
    encoded = base64.b64encode(remote_command.encode("utf-8")).decode("ascii")
    if len(encoded) <= 2400:
        return (
            f"stty -echo 2>/dev/null; "
            f"printf '\\n%s%s\\n' '__JMS_BEGIN_' '{token}__'; "
            f"\"${{SHELL:-/bin/sh}}\" -c -- \"$(printf '%s' '{encoded}' | base64 -d)\"; "
            f"__jms_rc=$?; "
            f"printf '\\n%s%s:%d\\n' '__JMS_END_' '{token}__' \"$__jms_rc\"; "
            f"sleep 0.2 2>/dev/null; exit 0\n"
        )
    chunks = [encoded[i : i + 1500] for i in range(0, len(encoded), 1500)]
    lines = ["stty -echo 2>/dev/null", "__jms_b64=''"]
    for chunk in chunks:
        lines.append(f"__jms_b64=\"${{__jms_b64}}{chunk}\"")
    lines.append(
        f"printf '\\n%s%s\\n' '__JMS_BEGIN_' '{token}__'; "
        f"\"${{SHELL:-/bin/sh}}\" -c -- \"$(printf '%s' \"$__jms_b64\" | base64 -d)\"; "
        f"__jms_rc=$?; "
        f"printf '\\n%s%s:%d\\n' '__JMS_END_' '{token}__' \"$__jms_rc\"; "
        f"sleep 0.2 2>/dev/null; exit 0"
    )
    return "\n".join(lines) + "\n"


def _utf8_head(data: bytes, limit: int) -> str:
    if limit <= 0 or not data:
        return ""
    return data[:limit].decode("utf-8", errors="ignore")


def _utf8_tail(data: bytes, limit: int) -> str:
    if limit <= 0 or not data:
        return ""
    chunk = data[-limit:]
    start = 0
    while start < len(chunk) and (chunk[start] & 0xC0) == 0x80:
        start += 1
    return chunk[start:].decode("utf-8", errors="ignore")


def extract_sentinel_output(
    raw: bytes,
    token: str,
    *,
    max_bytes: int = 32768,
) -> tuple[str, int | None, bool]:
    """Strip ANSI codes/PTY noise, slice sentinel markers, extract rc, and cap size."""
    cleaned = (
        ANSI_SEQUENCE.sub(b"", raw)
        .decode("utf-8", errors="replace")
        .replace("\r\n", "\n")
        .replace("\r", "")
    )
    begin_marker = f"__JMS_BEGIN_{token}__"
    end_pattern = re.compile(
        rf"^__JMS_END_{re.escape(token)}__:(-?\d+)\s*$",
        re.MULTILINE,
    )
    begin_idx = cleaned.find(begin_marker)
    if begin_idx != -1:
        after_begin = cleaned[begin_idx + len(begin_marker) :]
        if after_begin.startswith("\n"):
            after_begin = after_begin[1:]
        end_match = end_pattern.search(after_begin)
        if end_match is not None:
            body = after_begin[: end_match.start()]
            exit_code: int | None = int(end_match.group(1))
        else:
            body = after_begin
            exit_code = None
    else:
        end_match = end_pattern.search(cleaned)
        if end_match is not None:
            body = cleaned[: end_match.start()]
            exit_code = int(end_match.group(1))
        else:
            body = cleaned
            exit_code = None

    if body.endswith("\n"):
        body = body[:-1]

    truncated = False
    if max_bytes > 0:
        encoded = body.encode("utf-8")
        if len(encoded) > max_bytes:
            head_budget = max(1, (max_bytes * 55) // 100)
            tail_budget = max(1, (max_bytes * 35) // 100)
            head = _utf8_head(encoded, head_budget)
            tail = _utf8_tail(encoded, tail_budget)
            omitted = max(
                0,
                len(encoded) - len(head.encode("utf-8")) - len(tail.encode("utf-8")),
            )
            body = (
                f"{head}\n"
                f"... [truncated {omitted} bytes; pass --max-bytes 0 or --raw for full output] ...\n"
                f"{tail}"
            )
            truncated = True
    return body, exit_code, truncated


def _connect_cancellable(
    url: str | Callable[[], str],
    stdin_fd: int | None,
) -> WebSocketConnection | None:
    if stdin_fd is None:
        resolved_url = url() if callable(url) else url
        return WebSocketConnection(resolved_url)

    result: queue.Queue[
        tuple[WebSocketConnection | None, BaseException | None]
    ] = queue.Queue(maxsize=1)
    cancelled = threading.Event()
    result_lock = threading.Lock()

    def connect() -> None:
        connection: WebSocketConnection | None = None
        error: BaseException | None = None
        try:
            resolved_url = url() if callable(url) else url
            connection = WebSocketConnection(resolved_url)
        except BaseException as exc:
            error = exc
        with result_lock:
            if cancelled.is_set():
                if connection is not None:
                    connection.close()
                return
            result.put((connection, error))

    threading.Thread(
        target=connect,
        name="jumpserver-connect",
        daemon=True,
    ).start()

    while True:
        try:
            connection, error = result.get_nowait()
        except queue.Empty:
            ready, _, _ = select.select([stdin_fd], [], [], 0.1)
            if stdin_fd not in ready:
                continue
            data = os.read(stdin_fd, 4096)
            if data and not _cancel_key_pressed(data):
                continue
            with result_lock:
                cancelled.set()
                try:
                    pending, _ = result.get_nowait()
                except queue.Empty:
                    pending = None
                if pending is not None:
                    pending.close()
            return None
        if error is not None:
            raise error
        if connection is None:
            raise WebSocketError("WebSocket 连接未建立")
        return connection


def _send_terminal_size(
    connection: WebSocketConnection,
    terminal_id: str,
    stdin_fd: int,
    *,
    initialize: bool,
) -> os.terminal_size:
    size = _terminal_size(stdin_fd)
    data: dict[str, object] = {
        "cols": size.columns,
        "rows": size.lines,
    }
    if initialize:
        data["code"] = ""
    connection.send_json(
        {
            "id": terminal_id,
            "type": "TERMINAL_INIT" if initialize else "TERMINAL_RESIZE",
            "data": json.dumps(data),
        }
    )
    return size


def run_terminal(
    url: str | Callable[[], str],
    remote_command: str = "",
    *,
    clean_exec: bool | None = None,
    exec_timeout: float = 45.0,
    max_bytes: int = 32768,
) -> int:
    stdin_fd = sys.stdin.fileno()
    interactive = not remote_command and os.isatty(stdin_fd)
    if clean_exec is None:
        clean_exec = bool(remote_command)
    original_terminal = None
    connection: WebSocketConnection | None = None
    terminal_id = ""
    terminal_size: os.terminal_size | None = None
    terminal_started = False
    remote_shell_ready = False
    remote_output = b""
    captured_output = bytearray()
    sentinel_token = secrets.token_hex(6) if (remote_command and clean_exec) else ""
    end_marker_re = (
        re.compile(rf"__JMS_END_{re.escape(sentinel_token)}__:-?\d+\r?\n".encode())
        if sentinel_token
        else None
    )
    command_sent = False
    connected_at: float | None = None
    exec_deadline: float | None = None
    exit_code = 0
    end_message = ""
    next_keepalive_at: float | None = None

    def maybe_send_remote_command() -> None:
        nonlocal command_sent
        if (
            command_sent
            or not remote_command
            or not terminal_id
            or connection is None
        ):
            return
        payload_text = (
            build_wrapped_command(remote_command, sentinel_token)
            if clean_exec
            else f"{remote_command}\r\nexit\r\n"
        )
        connection.send(0x2, payload_text.encode())
        command_sent = True

    if interactive:
        original_terminal = termios.tcgetattr(stdin_fd)

    try:
        if original_terminal is not None:
            _set_raw_input(stdin_fd, original_terminal)
            sys.stdout.write("\r正在连接 JumpServer（q/Esc 可取消）...")
            sys.stdout.flush()
        connection = _connect_cancellable(
            url,
            stdin_fd if interactive else None,
        )
        if connection is None:
            exit_code = 130
            end_message = "已取消连接"
        elif remote_command and exec_timeout > 0:
            exec_deadline = time.monotonic() + exec_timeout

        while connection is not None:
            now = time.monotonic()
            if exec_deadline is not None and now >= exec_deadline:
                exit_code = 124
                end_message = f"remote command timed out after {exec_timeout:g}s"
                break
            if (
                terminal_id
                and remote_command
                and not command_sent
                and connected_at is not None
            ):
                prompt_wait_limit = (
                    min(10.0, exec_timeout / 2) if exec_timeout > 0 else 10.0
                )
                if remote_shell_ready or now >= connected_at + prompt_wait_limit:
                    maybe_send_remote_command()
            if (
                terminal_id
                and next_keepalive_at is not None
                and now >= next_keepalive_at
            ):
                connection.send_json(
                    {
                        "id": terminal_id,
                        "type": "PING",
                        "data": "",
                    }
                )
                next_keepalive_at = now + KEEPALIVE_INTERVAL_SECONDS
            readers: list[object] = [connection.socket]
            if interactive:
                readers.append(stdin_fd)
            if interactive and terminal_id:
                current_size = _terminal_size(stdin_fd)
                if current_size != terminal_size:
                    terminal_size = _send_terminal_size(
                        connection,
                        terminal_id,
                        stdin_fd,
                        initialize=False,
                    )
            if connection.has_pending_input():
                ready = [connection.socket]
            else:
                wait_timeout = 0.2
                if exec_deadline is not None:
                    wait_timeout = min(wait_timeout, max(0.05, exec_deadline - now))
                ready, _, _ = select.select(readers, [], [], wait_timeout)
            if stdin_fd in ready:
                data = os.read(stdin_fd, 4096)
                if not data:
                    break
                if not terminal_id or not remote_shell_ready:
                    if _cancel_key_pressed(data):
                        exit_code = 130
                        end_message = "已取消连接"
                        break
                    if not terminal_id:
                        continue
                connection.send(0x2, data)
            if connection.socket not in ready:
                continue
            try:
                opcode, payload = connection.receive()
            except EOFError:
                exit_code = 1
                end_message = "JumpServer 连接已断开"
                break
            if opcode == 0x8:
                end_message = "JumpServer 会话已结束"
                break
            if opcode == 0x9:
                connection.send(0xA, payload)
                continue
            if opcode == 0x2:
                if not remote_shell_ready:
                    remote_output = (remote_output + payload)[-8192:]
                    remote_shell_ready = _shell_prompt_visible(remote_output)
                    if remote_command and remote_shell_ready and terminal_id:
                        maybe_send_remote_command()
                if clean_exec:
                    captured_output.extend(payload)
                    if (
                        command_sent
                        and end_marker_re is not None
                        and end_marker_re.search(
                            ANSI_SEQUENCE.sub(b"", bytes(captured_output[-512:]))
                        )
                    ):
                        break
                else:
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
                if not terminal_id:
                    exit_code = 1
                    end_message = "JumpServer 未返回终端会话 ID"
                    break
                connected_at = time.monotonic()
                if exec_timeout > 0 and remote_command:
                    exec_deadline = connected_at + exec_timeout
                if interactive:
                    sys.stdout.write(
                        "\r\x1b[2K连接目标服务器中（q/Esc 可取消）...\r\n"
                    )
                    sys.stdout.flush()
                    terminal_started = True
                    terminal_size = _send_terminal_size(
                        connection,
                        terminal_id,
                        stdin_fd,
                        initialize=True,
                    )
                else:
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
                if remote_command and remote_shell_ready:
                    maybe_send_remote_command()
                next_keepalive_at = (
                    time.monotonic() + KEEPALIVE_INTERVAL_SECONDS
                )
            elif message_type == "CLOSE":
                end_message = "JumpServer 会话已结束"
                break
            elif message_type == "TERMINAL_ERROR":
                error = message.get("err") or message.get("data")
                end_message = f"JumpServer：{error}"
                exit_code = 1
                break
    except OSError as exc:
        exit_code = 1
        end_message = f"JumpServer 连接已断开：{exc}"
    finally:
        if original_terminal is not None:
            termios.tcsetattr(stdin_fd, termios.TCSADRAIN, original_terminal)
        if connection is not None:
            connection.close()
        if interactive and not terminal_started:
            sys.stdout.write("\r\x1b[2K")
            sys.stdout.flush()
    if clean_exec and remote_command:
        cleaned_text, parsed_rc, _ = extract_sentinel_output(
            bytes(captured_output),
            sentinel_token,
            max_bytes=max_bytes,
        )
        if cleaned_text:
            output_text = cleaned_text if cleaned_text.endswith("\n") else f"{cleaned_text}\n"
            sys.stdout.write(output_text)
            sys.stdout.flush()
        if exit_code == 124:
            sys.stderr.write(f"[jms] {end_message}\n")
            sys.stderr.flush()
        elif parsed_rc is not None:
            exit_code = parsed_rc
        elif exit_code == 0:
            exit_code = 1
        return exit_code
    if not interactive and exit_code == 124 and end_message:
        sys.stderr.write(f"[jms] {end_message}\n")
        sys.stderr.flush()
    if interactive and end_message:
        sys.stdout.write(f"\r\n{end_message}。\r\n")
        sys.stdout.flush()
    return exit_code
