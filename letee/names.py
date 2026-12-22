from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Literal

from . import diagnostics

NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
SESSION_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
SESSION_ID_RE = re.compile(r"^\$\d+$")
WINDOW_ID_RE = re.compile(r"^@\d+$")
PANE_ID_RE = re.compile(r"^%\d+$")
DEFAULT_SERVER = "default"
INNER_SERVER_SOCKET = "letee.inner"
SOCKET_GENERATION = "v1"
SOCKET_GENERATION_SEPARATOR = "@"


def validate_name(value: str, label: str = "name") -> str:
    if not NAME_RE.fullmatch(value):
        diagnostics.error(handling="exit", reason="invalid_name")
        raise SystemExit(f"Invalid {label}: {value!r}. Must match [A-Za-z0-9_.-]{{1,64}}")
    return value


def validate_session_name(value: str) -> str:
    """Validate mutation destinations without restricting legacy target parsing."""
    if not SESSION_NAME_RE.fullmatch(value):
        diagnostics.error(handling="exit", reason="invalid_session_name")
        raise SystemExit(f"Invalid session: {value!r}. Must match [A-Za-z0-9_-]{{1,64}}")
    return value


def validate_host(value: str) -> str:
    """Accept an SSH alias or user@host; each part must be a safe name."""
    parts = value.split("@")
    if len(value) > 64 or len(parts) > 2 or not all(NAME_RE.fullmatch(part) for part in parts):
        diagnostics.error(handling="exit", reason="invalid_name")
        raise SystemExit(
            f"Invalid host: {value!r}. Must be [user@]host, each matching [A-Za-z0-9_.-], 64 chars max"
        )
    if any(part.startswith("-") for part in parts):
        diagnostics.error(handling="exit", reason="host_option_prefix")
        raise SystemExit(f"Invalid host: {value!r}. Parts must not start with '-'")
    return value


def validate_server(value: str) -> str:
    validate_name(value, "server")
    if value.startswith("-"):
        diagnostics.error(handling="exit", reason="server_option_prefix")
        raise SystemExit(f"Invalid server: {value!r}. Must not start with '-'")
    return value


def normalize_server(value: str | None) -> str:
    return DEFAULT_SERVER if value is None else validate_server(value)


def server_socket(value: str | None) -> str:
    server = normalize_server(value)
    prefix = f"letee{SOCKET_GENERATION_SEPARATOR}{SOCKET_GENERATION}"
    return prefix if server == DEFAULT_SERVER else f"{prefix}-{server}"


def legacy_server_socket(value: str | None) -> str:
    server = normalize_server(value)
    return "letee" if server == DEFAULT_SERVER else f"letee-{server}"


@dataclass(frozen=True)
class Target:
    kind: Literal["local", "ssh"]
    session: str
    host: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in ("local", "ssh"):
            diagnostics.error(handling="exit", reason="invalid_target_kind")
            raise SystemExit(f"Invalid target kind: {self.kind!r}")
        validate_name(self.session, "session")
        if self.kind == "local":
            if self.host is not None:
                diagnostics.error(handling="exit", reason="local_target_host")
                raise SystemExit("Local target must not have host")
        elif self.host is None:
            diagnostics.error(handling="exit", reason="missing_target_host")
            raise SystemExit("Invalid host: None")
        else:
            validate_host(self.host)

    def format(self) -> str:
        if self.kind == "local":
            return f"local:{self.session}"
        return f"ssh:{self.host}:{self.session}"


@dataclass(frozen=True)
class PaneTarget:
    target: Target
    window_id: str
    pane_id: str
    socket_path: str
    window_name: str = field(default="", compare=False, hash=False)
    session_id: str = field(default="", compare=False, hash=False)
    window_index: int = field(default=0, compare=False, hash=False)
    pane_index: int = field(default=0, compare=False, hash=False)
    window_active: bool = field(default=False, compare=False, hash=False)
    pane_active: bool = field(default=False, compare=False, hash=False)

    def __post_init__(self) -> None:
        if not isinstance(self.target, Target):
            diagnostics.error(handling="exit", reason="invalid_pane_target")
            raise SystemExit(f"Invalid target: {self.target!r}")
        if not WINDOW_ID_RE.fullmatch(self.window_id):
            diagnostics.error(handling="exit", reason="invalid_window_id")
            raise SystemExit(f"Invalid window ID: {self.window_id!r}")
        if not PANE_ID_RE.fullmatch(self.pane_id):
            diagnostics.error(handling="exit", reason="invalid_pane_id")
            raise SystemExit(f"Invalid pane ID: {self.pane_id!r}")
        if not self.socket_path:
            diagnostics.error(handling="exit", reason="empty_socket_path")
            raise SystemExit("Invalid socket path: must not be empty")


@dataclass(frozen=True)
class WindowTarget:
    target: Target
    session_id: str
    window_id: str
    socket_path: str

    def __post_init__(self) -> None:
        if not isinstance(self.target, Target):
            raise SystemExit(f"Invalid target: {self.target!r}")
        if not SESSION_ID_RE.fullmatch(self.session_id):
            raise SystemExit(f"Invalid session ID: {self.session_id!r}")
        if not WINDOW_ID_RE.fullmatch(self.window_id):
            raise SystemExit(f"Invalid window ID: {self.window_id!r}")
        if not self.socket_path:
            raise SystemExit("Invalid socket path: must not be empty")


def parse_target(text: str) -> Target:
    parts = text.split(":")
    if len(parts) == 2 and parts[0] == "local":
        return Target("local", validate_name(parts[1], "session"))
    if len(parts) == 3 and parts[0] == "ssh":
        return Target("ssh", validate_name(parts[2], "session"), validate_host(parts[1]))
    diagnostics.error(handling="exit", reason="invalid_target_format")
    raise SystemExit("Invalid target. Use local:<session> or ssh:<host>:<session>")
