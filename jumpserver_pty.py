from __future__ import annotations

import errno
import fcntl
import os
import pty
import select
import signal
import struct
import sys
import termios
import tty
from collections.abc import Sequence


class PtyProcessError(RuntimeError):
    pass


def _resize_child(master_fd: int) -> None:
    try:
        size = fcntl.ioctl(
            sys.stdin.fileno(),
            termios.TIOCGWINSZ,
            struct.pack("HHHH", 0, 0, 0, 0),
        )
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, size)
    except OSError:
        pass


def run_with_secret(
    command: Sequence[str],
    secret: str,
    *,
    prompts: Sequence[bytes] = (b"password:",),
) -> int:
    """Run a terminal client and answer its first password prompt in memory."""
    if not command:
        raise PtyProcessError("没有可执行的客户端命令")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise PtyProcessError("客户端模式需要在真实终端中运行")

    stdin_fd = sys.stdin.fileno()
    original_terminal = termios.tcgetattr(stdin_fd)
    child_pid, master_fd = pty.fork()
    if child_pid == 0:
        try:
            os.execvp(command[0], list(command))
        except OSError as exc:
            print(f"无法启动 {command[0]}：{exc}", file=sys.stderr)
            os._exit(127)

    normalized_prompts = tuple(item.lower() for item in prompts)
    prompt_window = b""
    secret_sent = False
    previous_resize_handler = signal.getsignal(signal.SIGWINCH)

    def handle_resize(_signum: int, _frame: object) -> None:
        _resize_child(master_fd)

    try:
        tty.setraw(stdin_fd)
        _resize_child(master_fd)
        signal.signal(signal.SIGWINCH, handle_resize)
        while True:
            ready, _, _ = select.select([master_fd, stdin_fd], [], [])
            if stdin_fd in ready:
                user_input = os.read(stdin_fd, 4096)
                if not user_input:
                    break
                os.write(master_fd, user_input)
            if master_fd not in ready:
                continue
            try:
                output = os.read(master_fd, 4096)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                raise
            if not output:
                break
            sys.stdout.buffer.write(output)
            sys.stdout.buffer.flush()
            if secret_sent:
                continue
            prompt_window = (prompt_window + output.lower())[-1024:]
            if any(prompt in prompt_window for prompt in normalized_prompts):
                os.write(master_fd, secret.encode() + b"\r")
                secret_sent = True
                prompt_window = b""
    except BaseException:
        try:
            os.kill(child_pid, signal.SIGHUP)
        except ProcessLookupError:
            pass
        os.waitpid(child_pid, 0)
        raise
    finally:
        signal.signal(signal.SIGWINCH, previous_resize_handler)
        termios.tcsetattr(stdin_fd, termios.TCSADRAIN, original_terminal)
        try:
            os.close(master_fd)
        except OSError:
            pass

    _, status = os.waitpid(child_pid, 0)
    return os.waitstatus_to_exitcode(status)
