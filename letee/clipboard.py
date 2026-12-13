"""SSH transport for the profile's image-paste daemon."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import stat
import subprocess
import tempfile
import time

from . import config, diagnostics
from .names import Target

KEY_RE = re.compile(r"[a-f0-9]{32}")
SOCKET_RE = re.compile(r"b-[a-f0-9]{16}\.sock")
SETUP_TIMEOUT = 5
STOP_TIMEOUT = 1


def private_directory(path: Path) -> Path:
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Image paste requires an owned, non-symlink private 0700 directory")
    return path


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


def tmux_base(value: str) -> list[str]:
    base = json.loads(value)
    if not isinstance(base, list) or not base or not all(isinstance(arg, str) and arg and "\0" not in arg for arg in base):
        raise ValueError("Invalid image paste tmux command")
    selectors = [index for index, arg in enumerate(base[1:], 1) if arg in ("-S", "-L")]
    if len(selectors) != 1 or selectors[0] + 1 >= len(base):
        raise ValueError("Image paste requires one explicit tmux server")
    return base


def server_socket(base: list[str]) -> Path:
    index = next(index for index, arg in enumerate(base[1:], 1) if arg in ("-S", "-L"))
    value = base[index + 1]
    if base[index] == "-S":
        return Path(value).resolve()
    if value in (".", "..") or "/" in value:
        raise ValueError("Invalid image paste tmux server name")
    return (Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}" / value).resolve()


def paste_root() -> Path:
    return private_directory(Path(f"/tmp/letee-paste-{os.getuid()}"))


def prepare(key: str, tmux_base_json: str) -> Path:
    if not KEY_RE.fullmatch(key):
        raise ValueError("Invalid image paste key, expected 32 lowercase hexadecimal characters")
    server = server_socket(tmux_base(tmux_base_json))
    identity = hashlib.sha256((key + str(server)).encode()).hexdigest()[:32]
    return private_directory(paste_root() / identity)


def validate_remote_directory(value: str) -> Path:
    path = Path(value)
    if str(path) != value or path.parent != Path(f"/tmp/letee-paste-{os.getuid()}") or not KEY_RE.fullmatch(path.name):
        raise ValueError("Invalid image paste directory")
    private_directory(path.parent)
    return private_directory(path)


def daemon_path() -> Path:
    return Path.home() / ".pi/agent/packages/ssh-paste-image/daemon-cli.js"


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
        try:
            daemon = daemon_path()
            if not daemon.is_file():
                reason = "daemon_missing"
                raise ValueError
            scratch = resources.enter_context(tempfile.TemporaryDirectory(prefix="lp-", dir="/tmp"))
            local_socket = Path(scratch) / "s.sock"
            token = secrets.token_hex(32)
            with _defer_cancellation():
                child = subprocess.Popen(
                    ["node", str(daemon), str(local_socket)],
                    env={**os.environ, "PI_PASTE_TOKEN": token},
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    close_fds=True,
                )
                resources.callback(_stop, child)
            deadline = time.monotonic() + SETUP_TIMEOUT
            while True:
                if child.poll() is not None:
                    reason = "daemon_exited"
                    raise ValueError
                try:
                    ready = stat.S_ISSOCK(local_socket.lstat().st_mode)
                except FileNotFoundError:
                    ready = False
                if ready:
                    break
                if time.monotonic() >= deadline:
                    reason = "timeout"
                    raise ValueError
                time.sleep(0.02)
            stage = "identity"
            key = connection_key(target)
            stage = "remote_prepare"
            prepared = subprocess.run(
                sessions.ssh_command("-o", "BatchMode=yes", argv[-2], sessions.remote_letee_command("paste-bridge", "prepare", key, base_json)),
                capture_output=True, text=True, timeout=SETUP_TIMEOUT, check=False,
            )
            directory = prepared.stdout.removesuffix("\n")
            if prepared.returncode or not re.fullmatch(r"/tmp/letee-paste-[0-9]+/[a-f0-9]{32}", directory):
                reason = "prepare_failed" if prepared.returncode else "invalid_directory"
                raise ValueError
            remote_socket = f"{directory}/b-{secrets.token_hex(8)}.sock"
            env = shlex.join(["env", f"PI_PASTE_DIR={directory}", f"PI_PASTE_TOKEN={token}", f"PI_PASTE_SOCKET={remote_socket}"])
            command = sessions.remote_letee_command("paste-bridge", "attach", target.session, base_json, envelope[3])
            attachment_argv = [argv[0], "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no",
                               "-o", "ExitOnForwardFailure=yes", "-R", f"{remote_socket}:{local_socket}",
                               *argv[1:-1], f"{env} {command}"]
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            if isinstance(exc, subprocess.TimeoutExpired):
                reason = "timeout"
            elif isinstance(exc, BlockingIOError):
                reason = "identity_busy"
            resources.close()
            diagnostics.log("clipboard_fallback", target=target.format(), stage=stage, reason=reason)
            attachment_argv = plain_argv
        # Caller failures and cancellation must never trigger another attachment.
        yield attachment_argv


def _metadata(path: Path) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("Image paste metadata must be an owned private 0600 file")
        data = json.loads(source.read(4096))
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
        pass
    else:
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("Image paste forwarding path must be an owned Unix socket")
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
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Image paste is already attached for this tmux server") from None
            child = None
            temporary = None
            try:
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
                child_env = {key: value for key, value in os.environ.items() if key not in ("PI_PASTE_TOKEN", "PI_PASTE_SOCKET")}
                with _defer_cancellation():
                    child = subprocess.Popen([os.environ.get("SHELL") or "/bin/sh", "-c", command], env=child_env, close_fds=True)
                return child.wait()
            finally:
                if child is not None:
                    _stop(child)
                if temporary is not None:
                    Path(temporary).unlink(missing_ok=True)
                cleanup(directory, socket, token)
    finally:
        # A rejected owner never touches another connection's metadata.
        socket.unlink(missing_ok=True)
