"""Remote end of the interactive client rendezvous and shared control channel."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import threading
import time

from .paste_paths import KEY_RE, paste_root, private_directory, server_socket, tmux_base

_SERVER = '#{pid}\t#{start_time}\t#{socket_path}\t#{session_id}'
_CLIENT = '#{client_pid}\t#{client_tty}\t' + _SERVER + '\t#{window_id}\t#{pane_id}\t#{session_name}'
_ERRORS = (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError)


def _root() -> Path:
    return private_directory(Path(f'/tmp/letee-warm-{os.getuid()}'))


def _tmux(base: list[str], *args: str) -> str:
    return subprocess.run([*base, *args], stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, check=True, timeout=1).stdout.removesuffix('\n')


def _atomic(path: Path, data: dict) -> None:
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as out:
            json.dump(data, out)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def _early_paste(base: list[str], session: str, attachment: str) -> tuple[str, str]:
    # A new session has no ID yet. Its first shell needs the directory via
    # new-session -e; bind that random key to the live ID after verification.
    key, identity = attachment, ''
    try:
        row = _tmux(base, 'display-message', '-p', '-t', '=' + session + ':',
                    _SERVER + '\t#{@letee_paste_key}\t#{session_name}')
    except subprocess.CalledProcessError:
        row = ''
    if row:
        pid, started, path, sid, saved, name = row.split('\t', 5)
        if sid and name == session:
            identity = _digest('\t'.join((pid, started, path, sid)))
            stamp, _, value = saved.partition(':')
            key = value if stamp == identity and KEY_RE.fullmatch(value) else identity
            directory = private_directory(paste_root() / key)
            _tmux(base, 'set-environment', '-t', sid, 'PI_PASTE_DIR', str(directory))
    return key, identity


def attach(attachment: str, session: str, base_json: str, command: str, paste: str) -> int:
    if not KEY_RE.fullmatch(attachment) or paste not in ('0', '1'):
        raise ValueError('Invalid warm attachment')
    base = tmux_base(base_json)
    env = os.environ.copy()
    for name in ('PI_PASTE_TOKEN', 'PI_PASTE_SOCKET', 'PI_PASTE_DIR'):
        env.pop(name, None)
    key = stamp = ''
    if paste == '1':
        try:
            key, stamp = _early_paste(base, session, attachment)
            if not stamp:
                # Shell-local, not exported into a newly started server's global environment.
                directory = private_directory(paste_root() / key)
                command = f'PI_PASTE_DIR={directory}; ' + command
        except _ERRORS:
            key = ''
    try:
        root = _root()
        # A rejected helper channel has no consumer to remove its rendezvous.
        for path in root.iterdir():
            if KEY_RE.fullmatch(path.name):
                try:
                    if path.lstat().st_mtime < time.time() - 60:
                        path.unlink(missing_ok=True)
                except FileNotFoundError:
                    pass
        _atomic(root / attachment, dict(base=base, pid=str(os.getpid()), tty=os.ttyname(0),
                                         session=session, key=key, stamp=stamp))
    except (OSError, ValueError):
        # Without a rendezvous the relay cannot authorize paste or parking.
        pass
    shell = env.get('SHELL') or '/bin/sh'
    os.execvpe(shell, [shell, '-c', command], env)
    return 1


@dataclass
class _Client:
    base: list[str]
    pid: str
    tty: str
    session: str
    key: str
    stamp: str
    identity: tuple[str, ...] = ()

    def current(self) -> tuple[str, str] | None:
        rows = _tmux(self.base, 'list-clients', '-F', _CLIENT).splitlines()
        matches = [r.split('\t', 8) for r in rows if r.startswith(f'{self.pid}\t{self.tty}\t')]
        if not matches:
            return None
        (row,) = matches
        _, _, pid, started, path, sid, window, pane, name = row
        if (not pid.isdecimal() or not started.isdecimal() or not re.fullmatch(r'\$\d+', sid)
                or name != self.session or Path(path).resolve() != server_socket(self.base)):
            raise ValueError('Wrong client destination')
        identity = (pid, started, path, sid)
        if self.identity and identity != self.identity:
            raise ValueError('Client identity changed')
        if self.stamp and self.stamp != _digest('\t'.join(identity)):
            raise ValueError('Session changed during attachment')
        self.identity = identity
        return window, pane

    def select(self, msg: dict, current: tuple[str, str], term: _Terminal, visit: _Visit) -> bool:
        _, _, path, sid = self.identity
        window, pane = msg.get('window_id') or '', msg.get('pane_id') or ''
        if ((msg.get('session_id') and msg['session_id'] != sid)
                or (msg.get('socket_path') and msg['socket_path'] != path)):
            return False
        if not window:
            return not pane
        if current[0] == window and (not pane or current[1] == pane):
            return True
        rows = _tmux(self.base, 'list-panes', '-s', '-t', sid, '-F', '#{session_id}\t#{window_id}\t#{pane_id}')
        expected = [sid, window, pane] if pane else [sid, window]
        if not any(row.split('\t')[:len(expected)] == expected for row in rows.splitlines()):
            return False
        target = f'{sid}:{window}'
        args = ['select-window', '-t', target]
        if pane:
            args += [';', 'select-pane', '-t', f'{target}.{pane}']
        if term.visit is not visit:
            return False
        _tmux(self.base, *args)
        active = self.current()
        return bool(active and active[0] == window and (not pane or active[1] == pane))


@dataclass
class _Visit:
    launch: str
    verified: bool = False
    directory: Path | None = None
    owner: int | None = None
    socket: Path | None = None
    token: str = ''
    publication: threading.Lock = field(default_factory=threading.Lock)

    def release(self) -> None:
        with self.publication:
            if self.socket is None:
                return
            from . import clipboard
            try:
                _check_directory(self.directory)
                if self.owner is not None:
                    clipboard.cleanup(self.directory, self.socket, self.token)
                else:
                    # Registration may have succeeded even if publication failed.
                    info = self.socket.lstat()
                    if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid():
                        self.socket.unlink()
            except _ERRORS:
                pass
            finally:
                if self.owner is not None:
                    os.close(self.owner)
                self.owner = self.socket = None


@dataclass
class _Terminal:
    visit: _Visit | None = None
    client: _Client | None = None
    verifying: threading.Lock = field(default_factory=threading.Lock)


_terminals: dict[str, _Terminal] = {}
_lock = threading.Lock()
# A release can reach a worker before its verification starts.
_cancelled: deque[tuple[str, str]] = deque(maxlen=512)


def _verify(msg: dict, term: _Terminal, visit: _Visit) -> bool:
    path = _root() / msg['attachment']
    deadline = time.monotonic() + 4
    with term.verifying:
        try:
            while term.visit is visit and time.monotonic() < deadline:
                try:
                    if term.client is None:
                        term.client = _Client(**json.loads(path.read_bytes()))
                        path.unlink(missing_ok=True)
                    client = term.client
                    if msg['session'] != client.session:
                        return False
                    active = client.current()
                    if active:
                        return term.visit is visit and client.select(msg, active, term, visit)
                    if client.identity:
                        return False
                except (FileNotFoundError, subprocess.CalledProcessError):
                    if term.client and term.client.identity:
                        return False
                time.sleep(.025)
            return False
        finally:
            path.unlink(missing_ok=True)


def _owner(client: _Client) -> int:
    path = paste_root() / ('owner-' + _digest(str(server_socket(client.base))) + '.lock')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('Invalid owner lock')
        # Activation retries publish until its setup deadline, leaving workers free for verify.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _check_directory(directory: Path) -> None:
    if directory.parent != paste_root() or not KEY_RE.fullmatch(directory.name):
        raise ValueError('Invalid paste directory')
    private_directory(directory)


def _publish(msg: dict, term: _Terminal, visit: _Visit, client: _Client) -> bool:
    from . import clipboard
    directory = visit.directory
    socket, token = Path(msg['socket']), msg['token']
    if (not directory or socket != visit.socket or socket.parent != directory or not clipboard.SOCKET_RE.fullmatch(socket.name)
            or not re.fullmatch('[a-f0-9]{64}', token)):
        return False
    fd = _owner(client)
    try:
        _check_directory(directory)
        info = socket.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or not client.current():
            return False
        metadata = directory / 'connection.json'
        try:
            clipboard._metadata(metadata)
        except FileNotFoundError:
            pass
        with visit.publication:
            if term.visit is not visit:
                return False
            _atomic(metadata, {'socketPath': str(socket), 'token': token})
            visit.owner, visit.socket, visit.token = fd, socket, token
            return term.visit is visit
    finally:
        if visit.owner != fd:
            os.close(fd)


def _handle(msg: dict) -> dict:
    attachment, launch, op = msg['attachment'], msg['launch'], msg['op']
    if not KEY_RE.fullmatch(attachment) or not KEY_RE.fullmatch(launch):
        return {'ok': False}
    with _lock:
        term = _terminals.get(attachment)
        old = term.visit if term else None
        if op in ('drop', 'release'):
            _cancelled.append((attachment, '' if op == 'drop' else launch))
            if op == 'drop':
                _terminals.pop(attachment, None)
            elif not old or old.launch != launch:
                return {'ok': True}
            if term:
                term.visit = None
        elif op == 'verify':
            if (attachment, '') in _cancelled or (attachment, launch) in _cancelled:
                return {'ok': False}
            if not term:
                term = _terminals[attachment] = _Terminal()
            if old and old.launch != launch:
                _cancelled.append((attachment, old.launch))
            term.visit = visit = _Visit(launch)
        elif not old or old.launch != launch or not old.verified:
            return {'ok': False}
        else:
            visit = old
            old = None
    if old:
        old.release()
    if op == 'drop':
        (_root() / attachment).unlink(missing_ok=True)
    if op in ('release', 'drop'):
        return {'ok': True}
    if op == 'verify':
        verified = _verify(msg, term, visit)
        with _lock:
            visit.verified = verified and term.visit is visit
            return {'ok': visit.verified}
    client = term.client
    if not client.key:
        return {'ok': False}
    if op == 'prepare' and client.current():
        from .clipboard import SOCKET_RE
        directory = private_directory(paste_root() / client.key)
        if not SOCKET_RE.fullmatch(msg['socket_name']):
            return {'ok': False}
        socket = directory / msg['socket_name']
        if os.path.lexists(socket):
            return {'ok': False}
        stamp = _digest('\t'.join(client.identity))
        sid = client.identity[-1]
        if term.visit is not visit:
            return {'ok': False}
        _tmux(client.base, 'set-option', '-t', sid, '@letee_paste_key', f'{stamp}:{client.key}',
              ';', 'set-environment', '-t', sid, 'PI_PASTE_DIR', str(directory))
        with _lock:
            if term.visit is visit and visit.socket in (None, socket):
                visit.directory = directory
                visit.socket = socket
                return {'ok': True, 'directory': str(directory)}
    if op == 'publish':
        return {'ok': _publish(msg, term, visit, client)}
    return {'ok': False}


def handle(message: dict) -> dict:
    try:
        return _handle(message)
    except _ERRORS:
        return {'ok': False}


def close() -> None:
    """Release leases after the protocol workers have drained."""
    for term in _terminals.values():
        if term.visit:
            term.visit.release()
    _terminals.clear()
    _cancelled.clear()
