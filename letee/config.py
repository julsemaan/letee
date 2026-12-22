from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
import json
from functools import lru_cache
import math
import os
import re
from pathlib import Path
import tomllib

import tomlkit
from tomlkit.exceptions import ParseError

from . import diagnostics
from .names import DEFAULT_SERVER, Target, normalize_server, parse_target, validate_host

DEFAULT_PREFIX = "C-s"
DEFAULT_SIDEBAR_WIDTH = 40
COMPACT_SIDEBAR_WIDTH = 5
DEFAULT_SIDEBAR_COLLAPSE_MODE = "compact"
DEFAULT_STATUS_TIMEOUT = 5
DEFAULT_AGENT_PANEL_RESIZE_STEP = 5
DEFAULT_PERSISTENT_SSH = True
DEFAULT_REMOTE_SESSION_CACHE_SIZE = 20
DEFAULT_REMOTE_SESSION_CACHE_SIZE_PER_HOST = 6
DEFAULT_SSH_IMAGE_PASTE = True
DEFAULT_TMUX_CONFIG_OVERLAY = True
DEFAULT_SESSION_RESTORE = True
DEFAULT_EXPERIMENTAL_NATIVE_CODEX = True
CONFIG_TEXT = f'''hosts = []
prefix = "{DEFAULT_PREFIX}"
sidebar_width = {DEFAULT_SIDEBAR_WIDTH}
sidebar_collapse_mode = "{DEFAULT_SIDEBAR_COLLAPSE_MODE}"
status_timeout = {DEFAULT_STATUS_TIMEOUT}
agent_panel_resize_step = {DEFAULT_AGENT_PANEL_RESIZE_STEP}
persistent_ssh = true
remote_session_cache_size = {DEFAULT_REMOTE_SESSION_CACHE_SIZE}
remote_session_cache_size_per_host = {DEFAULT_REMOTE_SESSION_CACHE_SIZE_PER_HOST}
ssh_image_paste = {str(DEFAULT_SSH_IMAGE_PASTE).lower()}
tmux_config_overlay = true
session_restore = true
experimental_native_codex = {str(DEFAULT_EXPERIMENTAL_NATIVE_CODEX).lower()}
'''


@dataclass(frozen=True)
class Timing:
    ssh_connect_timeout: int = 2
    remote_command_timeout: float = 3
    remote_command_max_timeout: float = 10
    local_command_timeout: float = 2
    ssh_auth_timeout: float = 60
    ssh_master_check_timeout: float = 0.5
    ssh_keepalive_interval: int = 5
    ssh_keepalive_count_max: int = 3
    retry_initial_delay: float = 1
    retry_max_delay: float = 5
    session_save_interval: float = 60
    session_restore_timeout: float = 30


CONFIG_TEXT += "\n[timing]\n" + "".join(f"{key} = {value}\n" for key, value in asdict(Timing()).items())

DEFAULT_KEYBINDINGS: dict[str, str] = {
    "focus_agents": "prefix+a",
    "focus_sessions": "prefix+s",
    "find_work": "prefix+f",
    "add_session": "prefix++",
    "remove_active": "prefix+r",
    "kill_active": "prefix+x",
    "jump_alert": "prefix+j",
    "previous_agent": "prefix+Left",
    "next_agent": "prefix+Right",
    "previous_session": "prefix+Up",
    "next_session": "prefix+Down",
    "focus_right": "prefix+w",
    "toggle_sidebar": "prefix+h",
    "quit": "prefix+q",
    "help": "prefix+?",
    "detach": "prefix+d",
}
DEFAULT_SIDEBAR_KEYBINDINGS: dict[str, str] = {
    "navigate_down": "j",
    "navigate_up": "k",
    "rename": "e",
    "remove": "r",
    "kill": "x",
    "move_up": "K",
    "move_down": "J",
    "resize_inc": "[",
    "resize_dec": "]",
}
# ponytail: simple regex covers common tmux tokens; extend only if real configs need Space/Enter etc.
_TMUX_TOKEN_RE = re.compile(r"^(?:(?:C|M|S)-)*(?:[A-Za-z0-9]|[!@#$%^&*()_+\-=\[\]{};':\",./<>?`~|\\]|F[0-9]{1,2}|Left|Right|Up|Down)$")
_RESERVED_SLOTS = {str(n) for n in range(1, 10)}
_KEYBINDING_ALIASES = {
    "agents": "focus_agents",
    "sessions": "focus_sessions",
    "add": "add_session",
    "remove": "remove_active",
    "kill": "kill_active",
    "alert": "jump_alert",
    "right": "focus_right",
    "toggle": "toggle_sidebar",
    "hide": "toggle_sidebar",
    "hide_sidebar": "toggle_sidebar",
}
_SIDEBAR_ALIASES = {
    "down": "navigate_down",
    "up": "navigate_up",
    "reorder_up": "move_up",
    "reorder_down": "move_down",
    "increase": "resize_inc",
    "decrease": "resize_dec",
    "resize_increase": "resize_inc",
    "resize_decrease": "resize_dec",
}
WRAPPER_TEXT = """unbind C-b
set -g status off
set -g mouse on
"""
_CURRENT_SERVER = DEFAULT_SERVER


def set_server(server: str | None) -> str:
    global _CURRENT_SERVER
    _CURRENT_SERVER = normalize_server(server)
    return _CURRENT_SERVER


def current_server() -> str:
    return _CURRENT_SERVER


def config_dir() -> Path:
    override = os.environ.get("LETEE_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "letee"


def paths() -> tuple[Path, Path]:
    base = config_dir()
    return base / "config.toml", base / "wrapper.tmux.conf"


def ensure_config() -> tuple[Path, Path]:
    cfg, wrapper = paths()
    try:
        cfg.parent.mkdir(parents=True, exist_ok=True)
        if not cfg.exists():
            cfg.write_text(CONFIG_TEXT)
        if not wrapper.exists():
            wrapper.write_text(WRAPPER_TEXT)
    except OSError as exc:
        diagnostics.error(exc, handling="raise", reason="config_creation_failed")
        raise
    return cfg, wrapper


def remote_tmux_cache_path() -> Path:
    """Per-host remote tmux paths, shared by every named cockpit."""
    return config_dir() / "remote-tmux.json"


def sessions_path(server: str | None = None) -> Path:
    name = normalize_server(_CURRENT_SERVER if server is None else server)
    if name == DEFAULT_SERVER:
        return config_dir() / "sessions"
    return config_dir() / "servers" / name / "sessions"


def sessions_lock(*, blocking: bool = True):
    """Serialize CLI mutations and sidebar restoration for this server."""
    return file_lock(sessions_path().with_suffix(".lock"), blocking=blocking)


@contextmanager
def file_lock(path: Path, *, blocking: bool = True):
    """Hold an exclusive flock on path; yield False if non-blocking and held."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def load_operations() -> dict:
    try:
        return json.loads(sessions_path().with_suffix(".operations").read_text())
    except FileNotFoundError:
        return {"launch": "", "invalidated": []}


def save_operations(state: dict) -> None:
    """Atomic publication; caller owns sessions_lock."""
    path = sessions_path().with_suffix(".operations")
    temporary = path.with_suffix(".operations.tmp")
    temporary.write_text(json.dumps(state))
    os.replace(temporary, path)


def sessions_revision() -> tuple[int, int] | None:
    try:
        stat = sessions_path().stat()
        return stat.st_mtime_ns, stat.st_ctime_ns
    except FileNotFoundError:
        return None


def _load_config() -> tuple[Path, dict]:
    cfg, _ = ensure_config()
    try:
        return cfg, tomllib.loads(cfg.read_text())
    except tomllib.TOMLDecodeError as e:
        diagnostics.error(e, handling="exit", reason="invalid_config_toml")
        raise SystemExit(f"Invalid config TOML {cfg}: {e}") from e
    except (OSError, UnicodeError) as exc:
        diagnostics.error(exc, handling="raise", reason="config_read_failed")
        raise


@lru_cache(maxsize=1)
def load_timing() -> Timing:
    cfg, data = _load_config()
    raw = data.get("timing", {})
    if not isinstance(raw, dict):
        diagnostics.error(handling="exit", reason="invalid_timing_table")
        raise SystemExit(f"Invalid config {cfg}: [timing] must be a table")
    defaults = asdict(Timing())
    integer_keys = {"ssh_connect_timeout", "ssh_keepalive_interval", "ssh_keepalive_count_max"}
    for key, value in raw.items():
        if key not in defaults:
            diagnostics.error(handling="exit", reason="unknown_timing_key")
            raise SystemExit(f"Invalid config {cfg}: unknown timing key {key!r}")
        integer = key in integer_keys
        try:
            invalid = (
                isinstance(value, bool)
                or not isinstance(value, int if integer else (int, float))
                or value <= 0
                or not math.isfinite(value)
            )
        except OverflowError as exc:
            diagnostics.error(exc, handling="fallback", reason="timing_value_overflow")
            invalid = True
        if invalid:
            diagnostics.error(handling="exit", reason="invalid_timing_value")
            requirement = "a positive integer" if integer else "a positive finite duration"
            raise SystemExit(f"Invalid config {cfg}: timing.{key} must be {requirement}")
    timing = Timing(**{**defaults, **raw})
    if timing.retry_initial_delay > timing.retry_max_delay:
        diagnostics.error(handling="exit", reason="invalid_retry_delay_range")
        raise SystemExit(f"Invalid config {cfg}: timing.retry_initial_delay must not exceed timing.retry_max_delay")
    if timing.remote_command_max_timeout < timing.remote_command_timeout:
        diagnostics.error(handling="exit", reason="invalid_remote_command_timeout_range")
        raise SystemExit(f"Invalid config {cfg}: timing.remote_command_max_timeout must not be less than timing.remote_command_timeout")
    return timing


def _validate_tmux_token(token: str) -> bool:
    return bool(token and token.isprintable() and not any(c.isspace() for c in token) and _TMUX_TOKEN_RE.match(token))


def _split_prefix(value: str) -> tuple[bool, str]:
    if len(value) >= 7 and value[:7].lower() == "prefix+":
        return True, value[7:]
    return False, value


def _effective_token(value: str, *, sidebar: bool) -> str:
    if sidebar:
        return value
    _, eff = _split_prefix(value)
    return eff


def _load_keybindings_block(data: dict, cfg: Path, prefix: str, block_name: str, defaults: dict[str, str], *, sidebar: bool) -> dict[str, str]:
    raw = data.get(block_name, {})
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        diagnostics.error(handling="exit", reason="invalid_keybindings_table")
        raise SystemExit(f"Invalid config {cfg}: [{block_name}] must be a table")
    aliases = _SIDEBAR_ALIASES if sidebar else _KEYBINDING_ALIASES
    normalized: dict[str, str] = {}
    for key, value in raw.items():
        canon = aliases.get(key, key)
        if canon not in defaults:
            diagnostics.error(handling="exit", reason="unknown_keybinding_action")
            raise SystemExit(f"Invalid config {cfg}: unknown {block_name} action {key!r}")
        if canon in normalized:
            diagnostics.error(handling="exit", reason="duplicate_keybinding_action")
            raise SystemExit(f"Invalid config {cfg}: duplicate {block_name} action {canon!r} via alias {key!r}")
        normalized[canon] = value
    raw = normalized
    merged: dict[str, str] = {**defaults}
    for action, value in raw.items():
        if not isinstance(value, str):
            diagnostics.error(handling="exit", reason="invalid_keybinding_type")
            kind = "single-character key" if sidebar else "tmux key token"
            raise SystemExit(f"Invalid config {cfg}: {block_name}.{action} must be a {kind}")
        if sidebar:
            if len(value) != 1 or not value.isprintable() or value.isspace() or not value.isascii():
                diagnostics.error(handling="exit", reason="invalid_sidebar_key")
                raise SystemExit(f"Invalid config {cfg}: {block_name}.{action} must be a single-character ASCII key")
            eff = _effective_token(value, sidebar=True)
            if eff in _RESERVED_SLOTS:
                diagnostics.error(handling="exit", reason="reserved_sidebar_key")
                raise SystemExit(f"Invalid config {cfg}: {block_name}.{action} {value!r} is reserved (session slots 1 through 9)")
        else:
            has_pref, eff = _split_prefix(value)
            # Plain tokens bind globally via `bind-key -n`; only `prefix+...` values use tmux's prefix table.
            # Validation uses the effective token after removing the optional `prefix+`.
            if not eff:
                diagnostics.error(handling="exit", reason="empty_keybinding_token")
                raise SystemExit(f"Invalid config {cfg}: {block_name}.{action} {value!r} is not a valid tmux key token")
            if not _validate_tmux_token(eff):
                diagnostics.error(handling="exit", reason="invalid_keybinding_token")
                raise SystemExit(f"Invalid config {cfg}: {block_name}.{action} {value!r} is not a valid tmux key token")
            if eff in _RESERVED_SLOTS:
                diagnostics.error(handling="exit", reason="reserved_tmux_key")
                raise SystemExit(f"Invalid config {cfg}: {block_name}.{action} {value!r} is reserved (session slots 1 through 9)")
            if eff == prefix:
                diagnostics.error(handling="exit", reason="keybinding_prefix_conflict")
                raise SystemExit(f"Invalid config {cfg}: {block_name}.{action} {value!r} conflicts with prefix {prefix!r}")
        merged[action] = value
    # duplicate bindings: normalized, table-sensitive (prefix+ lowercased; `a` vs `prefix+a` remain distinct)
    seen: dict[tuple[bool, str], str] = {}
    for action, token in merged.items():
        has_pref, eff = _split_prefix(token) if not sidebar else (False, token)
        identity = (has_pref, eff)
        if identity in seen:
            diagnostics.error(handling="exit", reason="duplicate_keybinding")
            raise SystemExit(f"Invalid config {cfg}: duplicate binding {token!r} for {seen[identity]!r} and {action!r} in [{block_name}]")
        seen[identity] = action
    # prefix conflicts for defaults that equal prefix even if not overridden
    if not sidebar:
        for action, token in merged.items():
            _, eff = _split_prefix(token)
            if eff == prefix and action not in raw:
                diagnostics.error(handling="exit", reason="default_keybinding_prefix_conflict")
                raise SystemExit(f"Invalid config {cfg}: {block_name}.{action} {token!r} conflicts with prefix {prefix!r}")
    return merged


def load_keybindings() -> dict[str, str]:
    cfg, data = _load_config()
    prefix = data.get("prefix", DEFAULT_PREFIX)
    if not isinstance(prefix, str) or not prefix or not prefix.isprintable() or any(char.isspace() for char in prefix):
        diagnostics.error(handling="exit", reason="invalid_prefix")
        raise SystemExit(f"Invalid config {cfg}: prefix must be a non-empty, printable, whitespace-free string")
    return _load_keybindings_block(data, cfg, prefix, "keybindings", DEFAULT_KEYBINDINGS, sidebar=False)


def load_sidebar_keybindings() -> dict[str, str]:
    cfg, data = _load_config()
    prefix = data.get("prefix", DEFAULT_PREFIX)
    if not isinstance(prefix, str) or not prefix or not prefix.isprintable() or any(char.isspace() for char in prefix):
        diagnostics.error(handling="exit", reason="invalid_prefix")
        raise SystemExit(f"Invalid config {cfg}: prefix must be a non-empty, printable, whitespace-free string")
    return _load_keybindings_block(data, cfg, prefix, "sidebar_keybindings", DEFAULT_SIDEBAR_KEYBINDINGS, sidebar=True)


def load_prefix() -> str:
    cfg, data = _load_config()
    prefix = data.get("prefix", DEFAULT_PREFIX)
    if not isinstance(prefix, str) or not prefix or not prefix.isprintable() or any(char.isspace() for char in prefix):
        diagnostics.error(handling="exit", reason="invalid_prefix")
        raise SystemExit(f"Invalid config {cfg}: prefix must be a non-empty, printable, whitespace-free string")
    return prefix


def load_sidebar_width() -> int:
    cfg, data = _load_config()
    width = data.get("sidebar_width", DEFAULT_SIDEBAR_WIDTH)
    if isinstance(width, bool) or not isinstance(width, int) or width < 1:
        diagnostics.error(handling="exit", reason="invalid_sidebar_width")
        raise SystemExit(f"Invalid config {cfg}: sidebar_width must be a positive integer")
    mode = data.get("sidebar_collapse_mode", DEFAULT_SIDEBAR_COLLAPSE_MODE)
    if mode == "compact" and width < 8:
        diagnostics.error(handling="exit", reason="compact_sidebar_too_narrow")
        raise SystemExit(f"Invalid config {cfg}: sidebar_width must be at least 8 in compact mode")
    return width


def load_sidebar_collapse_mode() -> str:
    cfg, data = _load_config()
    mode = data.get("sidebar_collapse_mode", DEFAULT_SIDEBAR_COLLAPSE_MODE)
    if mode not in ("compact", "hidden"):
        diagnostics.error(handling="exit", reason="invalid_sidebar_collapse_mode")
        raise SystemExit(f"Invalid config {cfg}: sidebar_collapse_mode must be 'compact' or 'hidden'")
    return mode


def load_status_timeout() -> int:
    cfg, data = _load_config()
    timeout = data.get("status_timeout", DEFAULT_STATUS_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
        diagnostics.error(handling="exit", reason="invalid_status_timeout")
        raise SystemExit(f"Invalid config {cfg}: status_timeout must be a positive integer")
    return timeout


def load_agent_panel_resize_step() -> int:
    cfg, data = _load_config()
    step = data.get("agent_panel_resize_step", DEFAULT_AGENT_PANEL_RESIZE_STEP)
    if isinstance(step, bool) or not isinstance(step, int) or not 1 <= step <= 100:
        diagnostics.error(handling="exit", reason="invalid_agent_panel_resize_step")
        raise SystemExit(
            f"Invalid config {cfg}: agent_panel_resize_step must be an integer from 1 through 100"
        )
    return step


def load_experimental_native_codex() -> bool:
    cfg, data = _load_config()
    enabled = data.get("experimental_native_codex", DEFAULT_EXPERIMENTAL_NATIVE_CODEX)
    if not isinstance(enabled, bool):
        diagnostics.error(handling="exit", reason="invalid_experimental_native_codex")
        raise SystemExit(f"Invalid config {cfg}: experimental_native_codex must be a boolean")
    return enabled


def load_persistent_ssh() -> bool:
    cfg, data = _load_config()
    persistent = data.get("persistent_ssh", DEFAULT_PERSISTENT_SSH)
    if not isinstance(persistent, bool):
        diagnostics.error(handling="exit", reason="invalid_persistent_ssh")
        raise SystemExit(f"Invalid config {cfg}: persistent_ssh must be a boolean")
    return persistent


def _cache_limit(name: str, default: int) -> int:
    cfg, data = _load_config()
    limit = data.get(name, default)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        diagnostics.error(handling="exit", reason=f"invalid_{name}")
        raise SystemExit(f"Invalid config {cfg}: {name} must be a nonnegative integer")
    return limit


def load_remote_session_cache_size() -> int:
    return _cache_limit("remote_session_cache_size", DEFAULT_REMOTE_SESSION_CACHE_SIZE)


def load_remote_session_cache_size_per_host() -> int:
    return _cache_limit("remote_session_cache_size_per_host", DEFAULT_REMOTE_SESSION_CACHE_SIZE_PER_HOST)


def load_ssh_image_paste() -> bool:
    cfg, data = _load_config()
    enabled = data.get("ssh_image_paste", DEFAULT_SSH_IMAGE_PASTE)
    if not isinstance(enabled, bool):
        diagnostics.error(handling="exit", reason="invalid_ssh_image_paste")
        raise SystemExit(f"Invalid config {cfg}: ssh_image_paste must be a boolean")
    return enabled


def load_tmux_config_overlay() -> bool:
    cfg, data = _load_config()
    overlay = data.get("tmux_config_overlay", DEFAULT_TMUX_CONFIG_OVERLAY)
    if not isinstance(overlay, bool):
        diagnostics.error(handling="exit", reason="invalid_tmux_config_overlay")
        raise SystemExit(f"Invalid config {cfg}: tmux_config_overlay must be a boolean")
    return overlay


def load_session_restore() -> bool:
    cfg, data = _load_config()
    restore = data.get("session_restore", DEFAULT_SESSION_RESTORE)
    if not isinstance(restore, bool):
        diagnostics.error(handling="exit", reason="invalid_session_restore")
        raise SystemExit(f"Invalid config {cfg}: session_restore must be a boolean")
    return restore


def load_hosts() -> list[str]:
    cfg, data = _load_config()
    hosts = data.get("hosts", [])
    if not isinstance(hosts, list) or not all(isinstance(h, str) for h in hosts):
        diagnostics.error(handling="exit", reason="invalid_hosts_list")
        raise SystemExit(f"Invalid config {cfg}: hosts must be a list of strings")
    try:
        return [validate_host(host) for host in hosts]
    except SystemExit as error:
        diagnostics.error(error, handling="exit", reason="invalid_config_host")
        raise SystemExit(f"Invalid config {cfg}: {error}") from error


def config_revision() -> tuple[int, ...] | None:
    # The inode catches atomic replaces that land within one coarse timestamp tick.
    try:
        stat = paths()[0].stat()
        return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino, stat.st_size
    except FileNotFoundError:
        return None


@contextmanager
def _edit_hosts():
    """Yield the `hosts` array and write config.toml back atomically, keeping comments and layout."""
    cfg = paths()[0]
    try:
        ensure_config()
        with file_lock(cfg.with_suffix(".lock")):
            try:
                document = tomlkit.parse(cfg.read_text())
            except ParseError as error:
                diagnostics.error(error, handling="exit", reason="invalid_config_toml")
                raise SystemExit(f"Invalid config TOML {cfg}: {error}") from error
            if "hosts" not in document:
                document["hosts"] = tomlkit.array()
            hosts = document["hosts"]
            if not isinstance(hosts, list) or not all(isinstance(host, str) for host in hosts):
                diagnostics.error(handling="exit", reason="invalid_hosts_list")
                raise SystemExit(f"Invalid config {cfg}: hosts must be a list of strings")
            yield hosts
            temporary = cfg.with_suffix(".toml.tmp")
            temporary.write_text(tomlkit.dumps(document))
            os.replace(temporary, cfg)
    except OSError as error:
        diagnostics.error(error, handling="exit", reason="config_write_failed")
        raise SystemExit(f"Could not update config {cfg}: {error}") from error
    diagnostics.log("config.hosts_written", host_count=len(hosts))


def add_host(host: str) -> None:
    host = validate_host(host)
    with _edit_hosts() as hosts:
        if host in hosts:
            raise SystemExit(f"Host already configured: {host}")
        hosts.append(host)


def remove_host(host: str) -> None:
    host = validate_host(host)
    with _edit_hosts() as hosts:
        if host not in hosts:
            raise SystemExit(f"Host not configured: {host}")
        while host in hosts:
            hosts.remove(host)


def load_sessions(server: str | None = None) -> list[Target]:
    path = sessions_path(server)
    try:
        if not path.exists():
            diagnostics.log("config.sessions_missing", handling="fallback")
            return []
        lines = path.read_text().splitlines()
    except (OSError, UnicodeError) as exc:
        diagnostics.error(exc, handling="raise", reason="sessions_read_failed")
        raise
    favorites: list[Target] = []
    seen: set[Target] = set()
    for line_number, line in enumerate(lines, 1):
        if not (text := line.strip()):
            continue
        try:
            target = parse_target(text)
        except SystemExit as e:
            diagnostics.error(e, handling="exit", reason="invalid_favorite", line_number=line_number)
            raise SystemExit(f"Invalid favorite in {path}:{line_number}: {e}") from e
        if target not in seen:
            favorites.append(target)
            seen.add(target)
    return favorites


def save_sessions(favorites: list[Target] | tuple[Target, ...], server: str | None = None) -> None:
    path = sessions_path(server)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"{target.format()}\n" for target in favorites))
    except (OSError, UnicodeError) as exc:
        diagnostics.error(exc, handling="raise", reason="sessions_write_failed")
        raise


def replace_session(old: Target, new: Target, server: str | None = None) -> list[Target]:
    replaced: list[Target] = []
    seen: set[Target] = set()
    for target in load_sessions(server):
        candidate = new if target == old else target
        if candidate not in seen:
            replaced.append(candidate)
            seen.add(candidate)
    save_sessions(replaced, server)
    return replaced
