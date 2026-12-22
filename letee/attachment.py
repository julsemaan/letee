"""PTY relay for interactive remote attachments, with a delayed waiting screen."""
from __future__ import annotations

import errno
import json
import locale
import os
from pathlib import Path
import pty
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import termios
import time
import tty

from . import clipboard, diagnostics
from .names import Target, parse_target

FRAME_INTERVAL = 0.1
CLEAR = "\033[H\033[2J"


def animation_data(target: Target, title: str) -> tuple[str, list[tuple[int, str, str]]]:
    reset, cyan, dim = "\033[0m", "\033[38;5;81m", "\033[2m"
    ascii_mode = os.environ.get("LETEE_ASCII") == "1" or "utf" not in locale.getpreferredencoding(False).lower()
    if ascii_mode:
        banner = f"+-- {title} --+"
        underline = f"+{'-' * (len(banner) - 2)}+"
    else:
        banner = f"╭─ {title} ─╮"
        underline = f"╰{'─' * (len(banner) - 2)}╯"
    indent = "    "
    text = f"\n{indent}{cyan}{banner}\n{indent}{underline}{reset}\n\n{indent}{dim}Session{reset}  {target.session}\n{indent}{dim}Host{reset}     {target.host or 'local'}\n\n"
    frames = ("|", "/", "-", "\\") if ascii_mode else ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
    dots = (".  ", ".. ", "...") if ascii_mode else ("·  ", "·· ", "···", " ··", "  ·")
    colors = (45, 51, 87, 123, 159, 123, 87, 51)
    return text, [(color, frame, dots[index % len(dots)])
                  for index, (color, frame) in enumerate(zip(colors, frames))]


def command(target: Target, child_command: str) -> tuple[str, Path]:
    """Stage private SSH argv outside tmux's command-size limit; caller owns cleanup until launch."""
    argv = shlex.split(child_command)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix="letee-attachment-", delete=False) as file:
        path = Path(file.name)
        try:
            json.dump(argv, file)
            file.flush()
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    return shlex.join((sys.executable, "-m", "letee.attachment", target.format(), "--argv-file", str(path))), path


def _write(fd: int, data: bytes) -> None:
    while data:
        data = data[os.write(fd, data):]


def run(target: Target, argv: list[str]) -> int:
    diagnostics.log("attachment_relay_start", target=target.format())
    attributes = termios.tcgetattr(0)
    size = termios.tcgetwinsize(0)
    text, states = animation_data(target, "Switching session")
    handlers = {}
    pid = None
    master = None
    animated = False
    relay = None

    def child_exit(child, status):
        code = os.waitstatus_to_exitcode(status)
        diagnostics.log('attachment_child_exit', child_pid=child, returncode=code,
                        launch_id=relay.launch if relay else os.environ.get('LETEE_LAUNCH_ID'))
        return code if code >= 0 else 128 - code

    def cancelled(signum, _frame):
        raise SystemExit(128 + signum)

    def resize(_signum, _frame):
        if master is not None:
            termios.tcsetwinsize(master, termios.tcgetwinsize(0))

    try:
        for signum in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT, signal.SIGWINCH):
            handlers[signum] = signal.signal(signum, resize if signum == signal.SIGWINCH else cancelled)
        # Defer cancellation until the parent owns the PID, including inside fork.
        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGHUP, signal.SIGTERM, signal.SIGINT})
        try:
            pid, master = pty.fork()
        finally:
            if pid != 0:
                signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        if pid == 0:
            try:
                for signum in handlers:
                    signal.signal(signum, signal.SIG_DFL)
                signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
                termios.tcsetattr(0, termios.TCSANOW, attributes)
                termios.tcsetwinsize(0, size)
                os.execvp(argv[0], argv)
            except OSError as error:
                print(error, file=sys.stderr, flush=True)
            os._exit(127)
        tty.setraw(0, termios.TCSANOW)
        resize(None, None)
        os.set_blocking(master, False)
        if os.environ.get('LETEE_MASTER'):
            from .warm_relay import Relay
            relay = Relay(target)
        pending = b""
        waiting = True
        frame = 0
        deadline = time.monotonic() + FRAME_INTERVAL
        while True:
            readers = [master]
            if len(pending) < 65536 and (not relay or relay.reading):
                readers.append(0)
            deadlines = [deadline] if waiting else []
            if relay:
                readers.extend((relay.listener, relay.results))
                if relay.lease is not None:
                    readers.append(relay.lease)
                if relay.expires is not None:
                    deadlines.append(relay.expires)
            ready, writable, _ = select.select(
                readers, [master] if pending and (not relay or relay.writing) else [], [],
                max(0, min(deadlines) - time.monotonic()) if deadlines else None,
            )
            if relay:
                previous_launch = relay.launch
                relay.update(ready)
                if relay.state in ('failed', 'shutdown'):
                    return int(relay.state == 'failed')
                if previous_launch != relay.launch or not relay.reading:
                    pending = b''
            # Always consume output before drawing a frame, including at the deadline.
            if master in ready:
                try:
                    data = os.read(master, 65536)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    data = b""
                if not data:
                    break
                if waiting:
                    diagnostics.log("attachment_first_output", target=target.format())
                    waiting = False
                    if animated:
                        _write(1, CLEAR.encode())
                        animated = False
                _write(1, relay.output(data) if relay else data)
            if 0 in ready:
                data = os.read(0, 65536 - len(pending))
                if not data:
                    return 0
                pending += data
            if writable and pending and (not relay or relay.writing):
                try:
                    pending = pending[os.write(master, pending):]
                except BlockingIOError:
                    pass
            if waiting and time.monotonic() >= deadline:
                if not animated:
                    # Raw output needs explicit CRs. Recovery screens run in cooked mode.
                    _write(1, (CLEAR + text.replace("\n", "\r\n") + "\0337").encode())
                    animated = True
                color, glyph, dots = states[frame % len(states)]
                _write(1, f"\0338\033[2K    \033[38;5;{color}m{glyph}\033[0m Preparing{dots}".encode())
                frame += 1
                deadline = time.monotonic() + FRAME_INTERVAL
        child, status = os.waitpid(pid, 0)
        pid = None
        return child_exit(child, status)
    finally:
        if pid:
            # SSH has its own controlling terminal. Kill the group and reap it even
            # if it ignores hangup, rather than leaving a connection after a switch.
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                # Cancellation can arrive before fork's child has called setsid.
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            child_exit(*os.waitpid(pid, 0))
        if relay:
            relay.close()
        if master is not None:
            os.close(master)
        try:
            termios.tcsetattr(0, termios.TCSANOW, attributes)
            if animated:
                _write(1, CLEAR.encode())
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)


def main() -> int:
    target = parse_target(sys.argv[1])
    try:
        if sys.argv[2] == '--argv-file':
            path = Path(sys.argv[3])
            try:
                argv = json.loads(path.read_text(encoding='utf-8'))
            finally:
                path.unlink(missing_ok=True)
            if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
                raise ValueError('invalid attachment argv')
        else:
            argv = sys.argv[3:]
        with diagnostics.get_diagnostics().context(
            target=target.format(), pane=os.environ.get('TMUX_PANE'),
            attachment_id=os.environ.get('LETEE_ATTACHMENT_ID'), launch_id=os.environ.get('LETEE_LAUNCH_ID'),
            input_id=os.environ.get('LETEE_INPUT_ID'), switch_id=os.environ.get('LETEE_SWITCH_ID'),
        ):
            diagnostics.log("attachment_start")
            if os.environ.get('LETEE_MASTER'):
                from . import sessions
                try:
                    argv = sessions.warm_argv(target, argv, os.environ['LETEE_ATTACHMENT_ID'])
                except ValueError:
                    # Unknown older command shape. No child has started yet.
                    diagnostics.log('attachment_helper_unavailable', reason='command')
                    os.environ.pop('LETEE_MASTER', None)
                else:
                    return run(target, argv)
            with clipboard.connection(target, argv) as argv:
                return run(target, argv)
    except (OSError, ValueError, subprocess.SubprocessError):
        # SSH argv contains a per-connection secret. Never print exception arguments.
        print("letee: image paste transport failed. Check the local daemon and remote letee installation.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
