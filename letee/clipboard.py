"""SSH transport for the profile's image-paste daemon."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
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
import time

from . import config, diagnostics
from .names import Target

KEY_RE = re.compile(r"[a-f0-9]{32}")
SOCKET_RE = re.compile(r"b-[a-f0-9]{16}\.sock")
SETUP_TIMEOUT = 5
STOP_TIMEOUT = 1
PASTE_MAX_BYTES = 20 * 1024 * 1024
PASTE_TIMEOUT = 10
PASTE_IMAGE_DIR = Path(f"/tmp/letee-paste-images-{os.getuid()}")
PASTE_IMAGE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}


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


def paste_image() -> int:
    """Save one clipboard image without Node, Pi, or profile helper files."""
    from . import tmux
    env = os.environ.copy()
    if env.get("TMUX") and env.get("TMUX_PANE"):
        result = subprocess.run(
            [tmux.tmux_executable(), "-S", env["TMUX"].split(",", 1)[0],
             "show-environment", "-t", env["TMUX_PANE"], "PI_PASTE_DIR"],
            check=False, capture_output=True, text=True, timeout=config.load_timing().local_command_timeout,
        )
        if result.returncode or not result.stdout.startswith("PI_PASTE_DIR="):
            raise ValueError("No clipboard bridge in this tmux session. Reattach through Letee")
        env["PI_PASTE_DIR"] = result.stdout.removeprefix("PI_PASTE_DIR=").strip()
    if not env.get("PI_PASTE_DIR"):
        raise ValueError("No clipboard bridge. Run this command in a remote Letee pane")
    data, extension = _request_paste_image(Path(env["PI_PASTE_DIR"]))
    print(_save_pasted_image(data, extension))
    return 0


def _request_paste_image(directory: Path) -> tuple[bytes, str]:
    if not directory.is_absolute() or os.path.realpath(directory, strict=True) != str(directory):
        raise ValueError("Paste directory must be absolute and non-symlink")
    private_directory(directory)
    connection = _metadata(directory / "connection.json")
    address = connection.get("socketPath")
    if not isinstance(address, str) or "\0" in address or str(Path(address)) != address or Path(address).parent != directory:
        raise ValueError("Paste socket must remain inside the private bridge directory")
    info = Path(address).lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("Paste socket must be an owned non-symlink Unix socket")
    request = json.dumps({"version": 1, "method": "paste.get", "token": connection["token"], "maxBytes": PASTE_MAX_BYTES}).encode() + b"\n"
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
        message = error.replace(connection["token"], "[redacted]")[:512] if isinstance(error, str) else "Clipboard daemon returned an error"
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
    with _defer_cancellation():
        try:
            subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=STOP_TIMEOUT, check=True)
        except (OSError, subprocess.SubprocessError):
            diagnostics.log("clipboard_forward_cleanup_failed")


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
            persistent = config.load_persistent_ssh()
            prepared = subprocess.run(
                sessions.ssh_command("-o", "BatchMode=yes", argv[-2], sessions.remote_letee_command("paste-bridge", "prepare", key, base_json),
                                     persistent_ssh=persistent),
                capture_output=True, text=True, timeout=SETUP_TIMEOUT, check=False,
            )
            directory = prepared.stdout.removesuffix("\n")
            if prepared.returncode or not re.fullmatch(r"/tmp/letee-paste-[0-9]+/[a-f0-9]{32}", directory):
                reason = "prepare_failed" if prepared.returncode else "invalid_directory"
                raise ValueError
            remote_socket = f"{directory}/b-{secrets.token_hex(8)}.sock"
            env = shlex.join(["env", f"PI_PASTE_DIR={directory}", f"PI_PASTE_TOKEN={token}", f"PI_PASTE_SOCKET={remote_socket}"])
            command = sessions.remote_letee_command("paste-bridge", "attach", target.session, base_json, envelope[3])
            forwarding = f"{remote_socket}:{local_socket}"
            if persistent:
                stage = "forwarding"
                reason = "forward_failed"
                settings = subprocess.run(
                    sessions.ssh_command("-G", argv[-2], persistent_ssh=True),
                    capture_output=True, text=True, timeout=SETUP_TIMEOUT, check=True,
                )
                control_path = next((line.removeprefix("controlpath ") for line in settings.stdout.splitlines()
                                     if line.startswith("controlpath ")), "")
                if not Path(control_path).is_absolute():
                    raise ValueError
                # -O also processes configured forwards. Use only the resolved master
                # socket so cancel cannot remove unrelated SSH-config forwardings.
                control = [argv[0], "-F", "/dev/null", "-S", control_path]
                with _defer_cancellation():
                    # Register first: timeout or cancellation may hide a successful request.
                    resources.callback(_cancel_forward, [*control, "-O", "cancel", "-R", forwarding, argv[-2]])
                    subprocess.run([*control, "-O", "forward", "-R", forwarding, argv[-2]],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=SETUP_TIMEOUT, check=True)
                attachment_argv = [*argv[:-1], f"{env} {command}"]
            else:
                attachment_argv = [argv[0], "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no",
                                   "-o", "ExitOnForwardFailure=yes", "-R", forwarding,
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
