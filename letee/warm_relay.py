"""Private pane control. Only the PTY loop changes the input gate or its buffer."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import copy_context
import fcntl
import hashlib
import json
import os
from pathlib import Path
import queue
import socket
import subprocess
import termios
import threading
import time
import uuid

from . import clipboard, config, diagnostics
from .names import Target
from .paste_paths import KEY_RE, private_directory

IDLE_SECONDS = 600
DESTINATION = {'session_id', 'socket_path', 'window_id', 'pane_id'}


def _root() -> Path:
    return private_directory(Path(f'/tmp/letee-relay-{os.getuid()}'))


@contextmanager
def _slot(master: str):
    # Named cockpits and aliases share the same SSH channel budget.
    prefix = _root() / hashlib.sha256(master.encode()).hexdigest()
    for number in range(config.load_remote_session_cache_size_per_host()):
        fd = os.open(f'{prefix}.{number}', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            yield
            return
        finally:
            os.close(fd)
    raise BlockingIOError('No free remote session slots')


def _address(attachment: str) -> str:
    if not KEY_RE.fullmatch(attachment):
        raise ValueError('Invalid attachment identity')
    return str(_root() / attachment)


def control(attachment: str, op: str, **fields) -> bool:
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(1)
            address = _address(attachment)
            # tmux can detach just after respawn, before the relay has bound.
            deadline = time.monotonic() + .5
            while True:
                try:
                    client.connect(address)
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    if op not in ('attach', 'detach') or time.monotonic() >= deadline:
                        return False
                    time.sleep(.01)
            client.sendall(json.dumps(dict(fields, op=op)).encode() + b'\n')
            return client.recv(1) == b'1'
    except (OSError, TypeError, ValueError):
        return False


def _attached() -> bool:
    # An automatic reconnect can launch after the last client has detached.
    if not os.environ.get('TMUX_PANE'):
        return True
    from .tmux import tmux_executable
    result = subprocess.run(
        [tmux_executable(), '-S', os.environ['TMUX'].rsplit(',', 2)[0],
         'display-message', '-p', '-t', os.environ['TMUX_PANE'], '#{session_attached}'],
        capture_output=True, text=True, timeout=1,
    )
    return result.returncode == 0 and result.stdout.strip().isdecimal() and int(result.stdout) > 0


class Relay:
    def __init__(self, target: Target):
        self.target = target
        self.attachment = os.environ['LETEE_ATTACHMENT_ID']
        self.launch = os.environ['LETEE_LAUNCH_ID']
        self.transport = (os.environ['LETEE_SCOPE'], target.host, os.environ['LETEE_MASTER'])
        self.state = 'cold'  # Cold login may need interactive authentication.
        self.verified = False
        self.available = True
        self.disabled = False
        self.expires = None
        self.paste = None
        self.lease = None
        self.output_tail = b''
        self.output_hidden = False
        self.destination = {}
        self.requests = queue.SimpleQueue()
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(_address(self.attachment))
        self.listener.listen(4)
        self.results, self.writer = socket.socketpair(type=socket.SOCK_DGRAM)
        self.thread = threading.Thread(target=copy_context().run, args=(self._worker,), daemon=True)
        self.thread.start()
        self._verify({})

    @property
    def reading(self):
        return self.state in ('cold', 'active', 'armed', 'checking')

    @property
    def writing(self):
        return self.state in ('cold', 'active')

    def output(self, data: bytes) -> bytes:
        # A hidden window still processes OSC 52. Give background clipboard
        # sequences an unknown OSC number, preserving the rest of the screen.
        prefix, hidden = b'\x1b]52;', b'\x1b]9999;'
        data, tail = self.output_tail + data, self.output_tail
        self.output_tail = b''
        if b'\x1b' not in data:
            return data
        # A prefix split while hidden stays hidden after promotion.
        if tail and self.output_hidden and data.startswith(prefix):
            data = hidden + data[len(prefix):]
        for n in range(1, len(prefix)):
            if data.endswith(prefix[:n]):
                self.output_tail, self.output_hidden = data[-n:], not self.writing
                data = data[:-n]
                break
        return data if self.writing else data.replace(prefix, hidden)

    def _request(self, launch, op, **fields):
        from . import broker
        return broker.request(*self.transport, dict(fields, op=op, attachment=self.attachment, launch=launch), timeout=5)

    def _worker(self):
        from . import broker
        try:
            with _slot(self.transport[2]), broker.lease(*self.transport, self.attachment) as lease:
                self.lease = lease
                while (job := self.requests.get()) is not None:
                    launch, fields = job
                    if launch != self.launch:
                        continue
                    try:
                        reply = self._request(launch, 'verify', session=self.target.session, **fields)
                        ok = reply.get('ok') is True
                    except (OSError, ValueError):
                        ok = False
                    self.writer.send(json.dumps([launch, ok]).encode())
        except (OSError, ValueError):
            diagnostics.log('attachment_helper_unavailable')
        finally:
            try:
                self.writer.send(b'null')
            except OSError:
                pass  # Relay already closed.
            self.writer.close()

    def _verify(self, fields):
        diagnostics.log('attachment_verify_start', launch_id=self.launch)
        self.expires = time.monotonic() + 6
        self.destination = fields
        self.requests.put((self.launch, fields))

    def _result(self):
        result = json.loads(self.results.recv(256))
        if result is None:
            self.verified = False
            self.available = False
            if self.state == 'detach':
                return
        elif result[0] != self.launch or self.state not in ('cold', 'checking'):
            return
        self.expires = None
        if not result or not result[1]:
            diagnostics.log('attachment_verify_failed', launch_id=self.launch)
            if self.state == 'cold':
                self.state = 'active'  # One-shot: never eligible for parking.
            else:
                self._gate('failed')
            return
        self.verified = True
        self.destination = {}
        if self.state == 'cold' and not _attached():
            self._gate('detach')
            return
        self.state = 'active'
        diagnostics.log('attachment_input_ready', launch_id=self.launch)
        if not self.disabled and config.load_ssh_image_paste():
            self.paste = clipboard.Activation(self._request, self.launch, *self.transport[1:])
            self.paste.start()

    def _cancel_check(self, launch):
        try:
            self._request(launch, 'release')
        except (OSError, ValueError):
            diagnostics.log('attachment_cancel_failed', attachment_id=self.attachment, launch_id=launch)

    def _gate(self, state):
        if self.state in ('cold', 'checking') and state in ('armed', 'park', 'detach', 'checking'):
            threading.Thread(target=self._cancel_check, args=(self.launch,), daemon=True).start()
        self.state = state
        self.expires = None
        if self.paste:
            self.paste.revoke()
            self.paste = None

    def _apply(self, message):
        if not isinstance(message, dict) or not all(isinstance(v, str) for v in message.values()):
            return False
        op = message.pop('op', '')
        launch = message.pop('launch', '')
        if op in ('detach', 'attach') and self.state == 'active' and not self.verified:
            return False  # One-shot fallback: client hooks never gate it.
        if op == 'disable':
            self.disabled = True
            if self.paste:
                self.paste.revoke()
                self.paste = None
        elif op in ('shutdown', 'detach', 'park'):
            if launch and launch != self.launch:
                return False
            if op == 'park' and (not self.verified or self.disabled):
                return False
            if op == 'detach' and self.state == 'park':
                return False
            if op == 'detach' and self.state == 'armed':
                self.destination = message
            self._gate(op)
            if op == 'park':
                self.expires = time.monotonic() + IDLE_SECONDS
        elif op == 'arm':
            if not self.verified or self.state not in ('park', 'active', 'checking', 'detach'):
                return False
            if not KEY_RE.fullmatch(launch) or launch == self.launch:
                return False
            self._gate('armed')
            termios.tcflush(0, termios.TCIFLUSH)
            self.launch = launch
            self.expires = time.monotonic() + 6
        elif op in ('resume', 'attach', 'restore'):
            if message.keys() - DESTINATION:
                return False
            if op != 'resume':
                allowed = ('park',) if op == 'restore' else ('detach', 'active', 'cold', 'checking')
                if self.state not in allowed:
                    return False
                if launch and (not KEY_RE.fullmatch(launch) or launch == self.launch):
                    return False
                self._gate('checking')
                if not self.available:
                    self._gate('failed')
                    return False
                termios.tcflush(0, termios.TCIFLUSH)
                self.launch = launch or uuid.uuid4().hex
            elif launch != self.launch or self.state not in ('armed', 'detach'):
                return False
            elif self.state == 'detach' or not _attached():
                # The last client left after promotion; verify on attach.
                self.destination = message
                self._gate('detach')
                diagnostics.log('attachment_control', operation=op, launch_id=self.launch)
                return True
            self.state = 'checking'
            self._verify(self.destination if op != 'resume' else message)
        else:
            return False
        diagnostics.log('attachment_control', operation=op, launch_id=self.launch)
        return True

    def update(self, ready):
        # Control takes priority over both a stale verification and writable PTY.
        if self.lease in ready:
            diagnostics.log('attachment_helper_disconnected', launch_id=self.launch)
            self.verified = self.available = False
            self.lease = None
            if self.state == 'cold':
                self.state = 'active'
                self.expires = None
            else:
                self._gate('failed')
            return
        if self.listener in ready:
            with self.listener.accept()[0] as client:
                client.settimeout(.2)
                accepted = False
                try:
                    with client.makefile('rb') as stream:
                        line = stream.readline(4097)
                    accepted = len(line) <= 4096 and line.endswith(b'\n') and self._apply(json.loads(line))
                    client.sendall(b'1' if accepted else b'0')
                except (OSError, ValueError, RecursionError):
                    if accepted:
                        self._gate('failed')
                    diagnostics.log('attachment_control_failed', launch_id=self.launch)
            # A flush may have invalidated select's stdin readiness.
            ready[:] = [fd for fd in ready if fd != 0]
        if self.expires is not None and time.monotonic() >= self.expires:
            diagnostics.log('attachment_timeout', state=self.state, launch_id=self.launch)
            if self.state == 'park':
                diagnostics.log('cache_evicted', reason='idle', launch_id=self.launch)
            if self.state == 'cold':
                self.state = 'active'
                self.expires = None
            else:
                self._gate('failed')
        if self.results in ready and self.state not in ('failed', 'shutdown'):
            self._result()

    def close(self):
        self._gate('shutdown')
        self.requests.put(None)
        Path(self.listener.getsockname()).unlink(missing_ok=True)
        self.listener.close()
        self.results.close()
        self.thread.join(.2)
