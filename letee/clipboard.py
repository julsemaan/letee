"""SSH transport for the profile's image-paste daemon."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import copy_context
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time

from . import config, diagnostics
from .names import Target
from .paste_paths import KEY_RE, paste_root, private_directory, server_socket, tmux_base
from .paste_paths import prepare as prepare

DIRECTORY_RE = re.compile(r"/tmp/letee-paste-[0-9]+/[a-f0-9]{32}")
SOCKET_RE = re.compile(r"b-[a-f0-9]{16}\.sock")
SETUP_TIMEOUT = 5
STOP_TIMEOUT = 1
ATTACHED_POLL = 1
PASTE_MAX_BYTES = 20 * 1024 * 1024
PASTE_TIMEOUT = 10
PASTE_IMAGE_DIR = Path(f"/tmp/letee-paste-images-{os.getuid()}")
PASTE_IMAGE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}


def connection_key(target: Target) -> str:
    config.config_dir().mkdir(parents=True, exist_ok=True)
    directory = private_directory(config.config_dir() / "paste")
    path = directory / "client-id"
    # Keep creation and reading together so simultaneous first connections agree.
    with config.file_lock(directory / "client-id.lock", blocking=False) as acquired:
        if not acquired:
            raise BlockingIOError("Image paste client ID is busy")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w") as output:
                output.write(secrets.token_hex(32))
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError("Image paste client ID must be an owned private 0600 file")
            client = source.read(65)
        if not re.fullmatch(r"[a-f0-9]{64}", client):
            raise ValueError("Invalid image paste client ID")
    return hashlib.sha256((client + target.format()).encode()).hexdigest()[:32]


def validate_remote_directory(value: str) -> Path:
    path = Path(value)
    if str(path) != value or path.parent != Path(f"/tmp/letee-paste-{os.getuid()}") or not KEY_RE.fullmatch(path.name):
        raise ValueError("Invalid image paste directory")
    private_directory(path.parent)
    return private_directory(path)


def daemon_path() -> Path:
    return Path.home() / ".pi/agent/packages/ssh-paste-image/daemon-cli.js"


def paste_image() -> int:
    """Save one clipboard image and print its path.

    Remote panes use the forwarded bridge. Local panes without a bridge start
    the laptop daemon for a single request.
    """
    directory = _bridge_directory()
    if directory is not None:
        data, extension = _request_paste_image(directory)
    elif os.environ.get("SSH_CONNECTION"):
        if os.environ.get("TMUX") and os.environ.get("TMUX_PANE"):
            raise ValueError("No clipboard bridge in this tmux session. Reattach through Letee")
        raise ValueError("No clipboard bridge. Run this command in a remote Letee pane")
    else:
        data, extension = _local_paste_image()
    print(_save_pasted_image(data, extension))
    return 0


def _bridge_directory() -> Path | None:
    """The pane's bridge directory; the tmux session wins over a stale shell value."""
    from . import tmux
    if os.environ.get("TMUX") and os.environ.get("TMUX_PANE"):
        result = subprocess.run(
            [tmux.tmux_executable(), "-S", os.environ["TMUX"].rsplit(",", 2)[0],
             "show-environment", "-t", os.environ["TMUX_PANE"], "PI_PASTE_DIR"],
            check=False, capture_output=True, text=True, timeout=config.load_timing().local_command_timeout,
        )
        if result.returncode or not result.stdout.startswith("PI_PASTE_DIR="):
            return None
        value = result.stdout.removeprefix("PI_PASTE_DIR=").strip()
    else:
        value = os.environ.get("PI_PASTE_DIR", "")
    return Path(value) if value else None


def _local_paste_image() -> tuple[bytes, str]:
    daemon = daemon_path()
    if not daemon.is_file():
        raise ValueError("Local image paste needs the ssh-paste-image package")
    with tempfile.TemporaryDirectory(prefix="lp-", dir="/tmp") as scratch:
        local_socket = Path(scratch) / "s.sock"
        token = secrets.token_hex(32)
        child = _daemon(daemon, local_socket, token)
        try:
            try:
                _wait_daemon(child, local_socket, time.monotonic() + SETUP_TIMEOUT)
            except (ValueError, TimeoutError):
                raise ValueError("Local clipboard daemon failed to start") from None
            return _query_daemon(str(local_socket), token)
        finally:
            _stop(child)


def _request_paste_image(directory: Path) -> tuple[bytes, str]:
    # Only letee-paste-<uid>/<key> are letee-owned; the temp root may be an alias (macOS /tmp -> /private/tmp).
    canonical = os.path.join(os.path.realpath(directory.parent.parent), *directory.parts[-2:])
    if not directory.is_absolute() or os.path.realpath(directory, strict=True) != canonical:
        raise ValueError("Paste directory must be absolute and non-symlink")
    private_directory(directory)
    connection = _metadata(directory / "connection.json")
    address = connection.get("socketPath")
    if not isinstance(address, str) or "\0" in address or str(Path(address)) != address or Path(address).parent != directory:
        raise ValueError("Paste socket must remain inside the private bridge directory")
    info = Path(address).lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("Paste socket must be an owned non-symlink Unix socket")
    return _query_daemon(address, connection["token"])


def _query_daemon(address: str, token: str) -> tuple[bytes, str]:
    request = json.dumps({"version": 1, "method": "paste.get", "token": token, "maxBytes": PASTE_MAX_BYTES}).encode() + b"\n"
    # Image-only client: base64 plus bounded JSON metadata, not escaped clipboard text.
    limit = 4 * ((PASTE_MAX_BYTES + 2) // 3) + 4096
    frame = bytearray()
    deadline = time.monotonic() + PASTE_TIMEOUT
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(PASTE_TIMEOUT)
        client.connect(address)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Clipboard daemon timed out")
        client.settimeout(remaining)
        client.sendall(request)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Clipboard daemon timed out")
            client.settimeout(remaining)
            chunk = client.recv(min(65536, limit - len(frame) + 1))
            if not chunk:
                raise ValueError("Clipboard daemon closed before sending a complete response")
            newline = chunk.find(b"\n")
            frame.extend(chunk if newline < 0 else chunk[:newline])
            if len(frame) > limit:
                raise ValueError("Clipboard daemon response is too large")
            if newline >= 0:
                break
    try:
        response = json.loads(frame)
    except (ValueError, RecursionError):
        raise ValueError("Invalid clipboard daemon JSON response") from None
    if not isinstance(response, dict) or type(response.get("version")) is not int or response["version"] != 1 or type(response.get("ok")) is not bool:
        raise ValueError("Invalid clipboard daemon response")
    if not response["ok"]:
        error = response.get("error")
        message = error.replace(token, "[redacted]")[:512] if isinstance(error, str) else "Clipboard daemon returned an error"
        raise ValueError(message)
    payload = response.get("payload")
    if not isinstance(payload, dict) or payload.get("kind") != "image":
        raise ValueError("Clipboard does not contain an image")
    mime = payload.get("mime")
    encoded = payload.get("dataBase64")
    length = payload.get("byteLength")
    if not isinstance(mime, str) or mime not in PASTE_IMAGE_EXTENSIONS:
        raise ValueError("Unsupported clipboard image MIME type")
    if type(length) is not int or not 0 < length <= PASTE_MAX_BYTES or not isinstance(encoded, str) or not 0 < len(encoded) <= 4 * ((PASTE_MAX_BYTES + 2) // 3):
        raise ValueError("Invalid or oversized clipboard image")
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ValueError("Invalid clipboard image base64") from None
    if len(data) != length or base64.b64encode(data).decode("ascii") != encoded:
        raise ValueError("Clipboard image byteLength or base64 mismatch")
    return data, PASTE_IMAGE_EXTENSIONS[mime]


def _save_pasted_image(data: bytes, extension: str) -> Path:
    directory = private_directory(PASTE_IMAGE_DIR)
    fd, name = tempfile.mkstemp(prefix="clipboard-", suffix=f".{extension}", dir=directory)
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def attached() -> bool:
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


def _stop(child: subprocess.Popen) -> None:
    if child.poll() is None:
        child.terminate()
    try:
        child.wait(timeout=STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=STOP_TIMEOUT)


@contextmanager
def _cancellation():
    def cancel(signum, _frame):
        raise SystemExit(128 + signum)
    previous = {}
    try:
        for signum in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            previous[signum] = signal.signal(signum, cancel)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@contextmanager
def _defer_cancellation():
    # Recording instead of masking leaves the exec'd child with unblocked signals.
    pending = []
    previous = {}
    try:
        for signum in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            previous[signum] = signal.signal(signum, lambda received, _frame: pending.append(received))
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        if pending:
            signal.raise_signal(pending[0])


def _cancel_forward(argv: list[str]) -> None:
    defer = _defer_cancellation() if threading.current_thread() is threading.main_thread() else nullcontext()
    with defer, diagnostics.operation("clipboard.forward_cancel") as cleanup:
        try:
            subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=STOP_TIMEOUT, check=True)
        except (OSError, subprocess.SubprocessError):
            cleanup.outcome = "failed"
            diagnostics.log("clipboard_forward_cleanup_failed")


def _follow_attached(resources, current, daemon, local_socket, token):
    # Detach hooks only reach warm relays; stop serving the clipboard while no client is attached.
    done = threading.Event()
    def watch():
        paused = False
        while not done.wait(ATTACHED_POLL):
            try:
                if attached() == paused:
                    if paused:
                        local_socket.unlink(missing_ok=True)
                        current[0] = _daemon(daemon, local_socket, token)
                    else:
                        _stop(current[0])
                    paused = not paused
            except (OSError, subprocess.SubprocessError):
                diagnostics.log('clipboard_attached_watch_failed')
    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    resources.callback(thread.join)
    resources.callback(done.set)


def _daemon(daemon, local_socket, token):
    return subprocess.Popen(
        ['node', str(daemon), str(local_socket)], env={**os.environ, 'PI_PASTE_TOKEN': token},
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
    )


def _wait_daemon(child, local_socket, deadline):
    while child.poll() is None:
        try:
            if stat.S_ISSOCK(local_socket.lstat().st_mode):
                return
        except FileNotFoundError:
            pass
        if time.monotonic() >= deadline:
            raise TimeoutError
        time.sleep(.02)
    raise ValueError('daemon_exited')


def _forward(resources, ssh, master, host, forwarding):
    # Only the resolved master: -O also processes unrelated configured forwards.
    control = [ssh, '-F', '/dev/null', '-S', master, '-O']
    args = ['-R', forwarding, host]
    # A timeout can hide a successful registration.
    resources.callback(_cancel_forward, [*control, 'cancel', *args])
    subprocess.run([*control, 'forward', *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=SETUP_TIMEOUT, check=True)


class Activation(threading.Thread):
    """One foreground paste grant. Only spawn and local revocation share a lock."""

    def __init__(self, request, launch, host, master):
        super().__init__(target=copy_context().run, args=(self._serve,))
        self.request = request
        self.launch = launch
        self.host = host
        self.master = master
        self.lock = threading.Lock()
        self.cancelled = threading.Event()
        self.child = None

    def revoke(self):
        with self.lock:
            self.cancelled.set()
            if self.child is not None:
                # Canceling a forward doesn't close established connections.
                self.child.kill()
                self.child.wait()
                self.child = None

    def _serve(self):
        with ExitStack() as resources:
            try:
                daemon = daemon_path()
                if not daemon.is_file():
                    raise ValueError
                scratch = resources.enter_context(tempfile.TemporaryDirectory(prefix='lp-', dir='/tmp'))
                local = Path(scratch) / 's.sock'
                token = secrets.token_hex(32)
                with self.lock:
                    if self.cancelled.is_set():
                        return
                    self.child = child = _daemon(daemon, local, token)
                deadline = time.monotonic() + SETUP_TIMEOUT
                socket_name = f'b-{secrets.token_hex(8)}.sock'
                reply = self.request(self.launch, 'prepare', socket_name=socket_name)
                directory = reply.get('directory')
                if reply.get('ok') is not True or not isinstance(directory, str) or not DIRECTORY_RE.fullmatch(directory):
                    raise ValueError
                if self.cancelled.is_set():
                    return
                _wait_daemon(child, local, deadline)
                remote = f'{directory}/{socket_name}'
                _forward(resources, 'ssh', self.master, self.host, f'{remote}:{local}')
                while not self.cancelled.is_set():
                    if child.poll() is not None:
                        raise ValueError
                    reply = self.request(self.launch, 'publish', socket=remote, token=token)
                    if self.cancelled.is_set():
                        return
                    if reply.get('ok') is True:
                        diagnostics.log('attachment_paste_ready', launch_id=self.launch)
                        while not self.cancelled.wait(1):
                            if child.poll() is not None:
                                raise ValueError
                        return
                    if time.monotonic() >= deadline:
                        raise TimeoutError
                    self.cancelled.wait(.1)  # Previous owner may still be releasing.
            except (OSError, ValueError, subprocess.SubprocessError):
                if not self.cancelled.is_set():
                    diagnostics.log('attachment_paste_failed', launch_id=self.launch)
            finally:
                self.revoke()
                try:
                    self.request(self.launch, 'release')
                except (OSError, ValueError):
                    diagnostics.log('attachment_paste_release_failed', launch_id=self.launch)


@contextmanager
def connection(target: Target, argv: list[str]):
    if target.kind != "ssh" or not config.load_ssh_image_paste():
        yield argv
        return
    from . import sessions
    envelope = shlex.split(argv[-1])
    if (len(envelope) != 4 or envelope[0] != "env" or not envelope[1].startswith("LETEE_PASTE_TMUX_BASE=")
            or any(not command or "\0" in command for command in envelope[2:])):
        raise ValueError("Invalid image paste attachment metadata")
    base_json = envelope[1].split("=", 1)[1]
    server_socket(tmux_base(base_json))
    plain_argv = [*argv[:-1], envelope[2]]
    stage = "daemon"
    reason = "setup_failed"
    with _cancellation(), ExitStack() as resources:
        with diagnostics.operation("clipboard.setup", target=target.format()) as setup:
            try:
                with diagnostics.operation("clipboard.daemon"):
                    daemon = daemon_path()
                    if not daemon.is_file():
                        reason = "daemon_missing"
                        raise ValueError
                    scratch = resources.enter_context(tempfile.TemporaryDirectory(prefix="lp-", dir="/tmp"))
                    local_socket = Path(scratch) / "s.sock"
                    token = secrets.token_hex(32)
                    with _defer_cancellation():
                        child = _daemon(daemon, local_socket, token)
                        current = [child]
                        resources.callback(lambda: _stop(current[0]))
                    deadline = time.monotonic() + SETUP_TIMEOUT
                stage = "identity"
                with diagnostics.operation("clipboard.identity"):
                    key = connection_key(target)
                stage = "remote_prepare"
                with diagnostics.operation("clipboard.remote_prepare"):
                    persistent = config.load_persistent_ssh()
                    prepared = subprocess.run(
                        sessions.ssh_command("-o", "BatchMode=yes", argv[-2], sessions.remote_letee_command("paste-bridge", "prepare", key, base_json),
                                             persistent_ssh=persistent),
                        capture_output=True, text=True, timeout=SETUP_TIMEOUT, check=False,
                    )
                    directory = prepared.stdout.removesuffix("\n")
                    if prepared.returncode or not DIRECTORY_RE.fullmatch(directory):
                        reason = "prepare_failed" if prepared.returncode else "invalid_directory"
                        raise ValueError
                stage = "daemon"
                with diagnostics.operation("clipboard.daemon_wait"):
                    reason = 'daemon_exited'
                    _wait_daemon(child, local_socket, deadline)
                remote_socket = f"{directory}/b-{secrets.token_hex(8)}.sock"
                env = shlex.join(["env", f"PI_PASTE_DIR={directory}", f"PI_PASTE_TOKEN={token}", f"PI_PASTE_SOCKET={remote_socket}"])
                command = sessions.remote_letee_command("paste-bridge", "attach", target.session, base_json, envelope[3])
                forwarding = f"{remote_socket}:{local_socket}"
                if persistent:
                    stage = "forwarding"
                    reason = "forward_failed"
                    with diagnostics.operation("clipboard.control_path"):
                        settings = subprocess.run(
                            sessions.ssh_command("-G", argv[-2], persistent_ssh=True),
                            capture_output=True, text=True, timeout=SETUP_TIMEOUT, check=True,
                        )
                        control_path = next((line.removeprefix("controlpath ") for line in settings.stdout.splitlines()
                                             if line.startswith("controlpath ")), "")
                        if not Path(control_path).is_absolute():
                            raise ValueError
                    with _defer_cancellation(), diagnostics.operation('clipboard.forward'):
                        _forward(resources, argv[0], control_path, argv[-2], forwarding)
                    attachment_argv = [*argv[:-1], f"{env} {command}"]
                else:
                    attachment_argv = [argv[0], "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no",
                                       "-R", forwarding,
                                       *argv[1:-1], f"{env} {command}"]
                _follow_attached(resources, current, daemon, local_socket, token)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
                    reason = "timeout"
                elif isinstance(exc, BlockingIOError):
                    reason = "identity_busy"
                resources.close()
                diagnostics.log("clipboard_fallback", target=target.format(), stage=stage, reason=reason)
                attachment_argv = plain_argv
                setup.outcome = "fallback"
        # Caller failures and cancellation must never trigger another attachment.
        yield attachment_argv


def _metadata(path: Path) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("Image paste metadata must be an owned private 0600 file")
        raw = source.read(4097)
        if len(raw) > 4096:
            raise ValueError("Image paste metadata exceeds 4096 bytes")
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            raise ValueError("Invalid image paste metadata JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("token"), str) or not re.fullmatch(r"[a-f0-9]{64}", data["token"]):
        raise ValueError("Invalid image paste metadata token")
    return data


def cleanup(directory: Path, socket: Path, token: str) -> None:
    metadata = directory / "connection.json"
    try:
        current = _metadata(metadata)
        if current == {"socketPath": str(socket), "token": token}:
            metadata.unlink()
    except (OSError, ValueError, TypeError):
        pass
    socket.unlink(missing_ok=True)


def attach(session: str, tmux_base_json: str, command: str) -> int:
    directory = validate_remote_directory(os.environ.get("PI_PASTE_DIR", ""))
    socket = Path(os.environ.get("PI_PASTE_SOCKET", ""))
    token = os.environ.get("PI_PASTE_TOKEN", "")
    if socket.parent != directory or not SOCKET_RE.fullmatch(socket.name):
        raise ValueError("Invalid image paste connection environment")
    try:
        info = socket.lstat()
    except FileNotFoundError:
        # sshd binds the forward before starting the session, so a missing socket means it was denied.
        forwarded = False
    else:
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("Image paste forwarding path must be an owned Unix socket")
        forwarded = True
    try:
        if not re.fullmatch(r"[a-f0-9]{64}", token):
            raise ValueError("Invalid image paste connection token")
        base = tmux_base(tmux_base_json)
        # ponytail: one paste owner per server; stable session-ID leases if parallel owners are needed.
        owner = hashlib.sha256(str(server_socket(base)).encode()).hexdigest()[:32]
        fd = os.open(paste_root() / f"owner-{owner}.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "w") as lock, _cancellation():
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError("Image paste owner lock must be an owned private 0600 file")
            # A denied forward or a competing owner leaves this attachment running without paste.
            owned = False
            if forwarded:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    owned = True
                except BlockingIOError:
                    pass
            child = None
            temporary = None
            try:
                if owned:
                    try:
                        _metadata(directory / "connection.json")
                    except FileNotFoundError:
                        pass
                    fd, temporary = tempfile.mkstemp(prefix=".connection-", dir=directory)
                    with os.fdopen(fd, "w") as output:
                        json.dump({"socketPath": str(socket), "token": token}, output)
                    os.replace(temporary, directory / "connection.json")
                    timeout = config.load_timing().local_command_timeout
                    exists = subprocess.run([*base, "has-session", "-t", "=" + session], stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
                    if exists.returncode == 0:
                        result = subprocess.run([*base, "set-environment", "-t", "=" + session, "PI_PASTE_DIR", str(directory)],
                                                stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
                        if result.returncode:
                            raise ValueError("Could not set remote image paste session environment")
                stripped = ("PI_PASTE_TOKEN", "PI_PASTE_SOCKET") if owned else ("PI_PASTE_DIR", "PI_PASTE_TOKEN", "PI_PASTE_SOCKET")
                child_env = {key: value for key, value in os.environ.items() if key not in stripped}
                with _defer_cancellation():
                    child = subprocess.Popen([os.environ.get("SHELL") or "/bin/sh", "-c", command], env=child_env, close_fds=True)
                return child.wait()
            finally:
                if child is not None:
                    _stop(child)
                if temporary is not None:
                    Path(temporary).unlink(missing_ok=True)
                if owned:
                    cleanup(directory, socket, token)
    finally:
        # A rejected owner never touches another connection's metadata.
        socket.unlink(missing_ok=True)
