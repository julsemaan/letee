from __future__ import annotations

import curses
import os
import platform
import shlex
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Literal

from . import __version__, cockpit, config, diagnostics, operations, resurrect, runtime, tui, workspace
from . import sessions as sessions
from .operations import (
    Effect, EffectResult, perform as _perform_effect,
    renamed_target as _renamed_target,
)
from .discovery import DiscoveryPoller, SessionSnapshot, SourceSnapshot
from .config import (
    DEFAULT_SIDEBAR_KEYBINDINGS,
    load_agent_panel_resize_step,
    load_hosts,
    load_sidebar_keybindings,
    load_status_timeout,
    load_timing,
)
from .names import PaneTarget, Target, validate_host, validate_session_name
from .workspace import RETRYING_STATUSES, AgentActivity, visible_agents
from .runtime import _focused_agent_id as _focused_agent_id


UI_POLL_INTERVAL_MS = 50
MAX_INPUT_BURST = 32
DEFAULT_AGENT_PANEL_PERCENTAGE = 40
_ORDER_WORDS = {"priority": "Priority", "session": "Session"}
_ORDER_GAP = "  "
_COLLAPSE = {False: "«", True: "<<"}  # keyed by ASCII mode
NAME_RULE = "Letters, numbers, _ -"  # names.SESSION_NAME_RE
HOST_RULE = "SSH alias or user@host: letters, numbers, _ . - @"  # names.validate_host
# Add views that read typed text and show the cursor.
_TEXT_VIEWS = ("search", "name", "host")
_MORE = {"up": {False: "↑ more", True: "^ more"}, "down": {False: "↓ more", True: "v more"}}  # keyed by ASCII mode
_SEPARATOR = {False: " · ", True: " - "}  # keyed by ASCII mode
MOVE_SCROLL_INTERVAL = 0.2
MOVE_HANDLE_WIDTH = 3
MOUSE_RECOVERY_WINDOW = 1.0
LAYOUT_REPAIR_INTERVAL = 0.5
STATUS_POLL_INTERVAL = runtime.STATUS_POLL_INTERVAL
UNICODE_SPINNER = tui.UNICODE_SPINNER
ASCII_SPINNER = tui.ASCII_SPINNER
_ATTENTION_STATES = tui.ATTENTION_STATES
UNICODE_STATUS_ICONS = tui.UNICODE_STATUS_ICONS
ASCII_STATUS_ICONS = tui.ASCII_STATUS_ICONS
_PREFIX_ACTION_KEYS = {
    "add": curses.KEY_F11,
    "remove": curses.KEY_F8,
    "kill": curses.KEY_F9,
    "alert": curses.KEY_F10,
    "previous_agent": curses.KEY_F12,
    "next_agent": curses.KEY_F5,
    "previous_session": curses.KEY_F3,
    "next_session": curses.KEY_F4,
}
_PREFIX_ACTIONS = {key: action for action, key in _PREFIX_ACTION_KEYS.items()}


@dataclass(frozen=True)
class InputEvent:
    key_code: object
    input_id: str | None = None
    mouse: tuple[object, ...] | None = None
    mouse_error: str | None = None

    @property
    def key(self) -> object:
        return self.key_code


@dataclass
class SidebarState:
    filter_text: str = ""
    add_view: Literal["location", "search", "name", "host"] | None = None
    creation_host: str | None = None
    creation_text: str = ""
    rename_target: Target | None = None
    selected_target: Target | None = None
    selected_index: int = 0
    selected_tracked: bool = False
    pending_selection: Target | None = None
    favorites: list[Target] = field(default_factory=list)
    status: str = ""
    status_region: Literal["sessions", "agents"] = "sessions"
    status_deadline: float | None = None
    rang_bells: set[Target] = field(default_factory=set)
    scroll_offset: int | None = None
    agent_scroll_offset: int | None = None
    focused_region: Literal["sessions", "agents"] = "sessions"
    agent_selected_index: int = 0
    selected_agent_key: tuple[PaneTarget, str] | None = None
    hidden_agents: set[tuple[PaneTarget, str]] = field(default_factory=set)
    agent_states: dict[tuple[PaneTarget, str], str] = field(default_factory=dict)
    agent_transition_at: dict[tuple[PaneTarget, str], float] = field(default_factory=dict)
    agent_alerts: set[tuple[PaneTarget, str]] = field(default_factory=set)
    agent_percentage: int = DEFAULT_AGENT_PANEL_PERCENTAGE
    agent_ordering: Literal["priority", "session"] = "priority"
    add_button_selected: bool = False
    move_source: Target | None = None
    move_target: Target | None = None

    # ponytail: alias for backward compatibility with tests expecting old name
    @property
    def agent_idle_since(self) -> dict[tuple[PaneTarget, str], float]:
        return self.agent_transition_at

    @agent_idle_since.setter
    def agent_idle_since(self, value: dict[tuple[PaneTarget, str], float]) -> None:
        self.agent_transition_at = value


@dataclass(frozen=True)
class Entry:
    label: str
    kind: str  # section | session | agent | order | create | location | add_host | host_unavailable | unavailable
    target: Target | None = None
    host: str | None = None
    unavailable_favorite: bool = False
    tracked: bool = False
    shortcut_slot: int | None = None
    pane_target: PaneTarget | None = None
    agent_id: str | None = None
    status: str | None = None
    runtime_updated_at: datetime | None = None
    task_status_timestamp: datetime | None = None


_EMPTY_AGENTS = [Entry("No active agents", "empty"), Entry("Detected via agent-status plugin", "hint")]


@dataclass(frozen=True)
class StatusResult(runtime.StatusResult):
    startup_deadline: float | None = None
    synchronized: bool = False
    launch_id: str | None = None
    attachment_failed: bool = False


@dataclass(frozen=True)
class StatusPollState(runtime.StatusPollState):
    startup_deadline: float | None
    synchronize: bool = False


def _trace_target(value: Target | PaneTarget | None) -> str | None:
    if isinstance(value, PaneTarget):
        return value.target.format()
    return value.format() if isinstance(value, Target) else None


def _trace_entry(entry: Entry | None, index: int | None = None) -> dict[str, object] | None:
    if entry is None:
        return None
    return {
        "index": index,
        "kind": entry.kind,
        "target": _trace_target(entry.target),
        "pane_id": entry.pane_target.pane_id if entry.pane_target else None,
        "agent_id": entry.agent_id,
    }


def _trace_effect(effect: Effect) -> dict[str, object]:
    fields: dict[str, object] = {
        "effect": effect.kind,
        "target": _trace_target(effect.target),
        "automatic": effect.automatic,
        "source": "automatic" if effect.automatic else "user",
    }
    if isinstance(effect.target, PaneTarget):
        fields.update(
            window_id=effect.target.window_id,
            pane_id=effect.target.pane_id,
        )
    return fields


def _key_name(key: int) -> str:
    if key == getattr(curses, "KEY_MOUSE", -999):
        return "KEY_MOUSE"
    try:
        name = curses.keyname(key)
    except (AttributeError, curses.error, TypeError, ValueError) as error:
        diagnostics.error(error, operation="key_name")
        name = None
    if isinstance(name, bytes):
        name = name.decode(errors="replace")
    if name:
        return str(name)
    if 0 <= key < 32:
        return f"CTRL-{chr(key + 64)}"
    if 32 <= key <= 126:
        return repr(chr(key))
    return str(key)


def _mouse_button_flags(mouse_state: int) -> dict[str, bool]:
    names = {
        "button1_pressed": "BUTTON1_PRESSED",
        "button1_released": "BUTTON1_RELEASED",
        "button1_clicked": "BUTTON1_CLICKED",
        "button3_pressed": "BUTTON3_PRESSED",
        "button4_pressed": "BUTTON4_PRESSED",
        "button5_pressed": "BUTTON5_PRESSED",
        "motion": "REPORT_MOUSE_POSITION",
    }
    return {
        name: bool(mouse_state & (getattr(curses, constant, 0) or 0))
        for name, constant in names.items()
    }


def _tmux_query(*args: str) -> str | None:
    try:
        value = cockpit.tmux.out(*args, check=False)
    except (OSError, SystemExit, subprocess.SubprocessError) as error:
        diagnostics.error(error, operation="tmux_query")
        return None
    return value if isinstance(value, str) and value else None


def _mouse_diagnostics(
    mouse_mask: tuple[int, int | None] | None = None,
) -> dict[str, object]:
    try:
        has_mouse = bool(curses.has_mouse())
    except (AttributeError, curses.error, TypeError, ValueError) as error:
        diagnostics.error(error, operation="mouse_capability")
        has_mouse = None
    capabilities: dict[str, str | None] = {}
    for name in ("kmous", "XM"):
        try:
            value = curses.tigetstr(name)
        except (AttributeError, curses.error, TypeError, ValueError) as error:
            diagnostics.error(error, operation="terminal_capability", capability=name)
            value = None
        if isinstance(value, bytes):
            capabilities[name] = value.hex()
        elif value is None:
            capabilities[name] = None
        else:
            capabilities[name] = str(value)

    def option(name: str) -> str | None:
        value = _tmux_query(
            "show-options", "-qv", "-t", cockpit.tmux.SESSION, name
        )
        return value if value is not None else _tmux_query(
            "show-options", "-qv", "-g", name
        )

    options = {
        name: option(name)
        for name in ("mouse", "focus-follows-mouse", "focus-events")
    }
    bindings = {}
    for field_name, key in (
        ("tmux_mouse_down1_pane_binding", "MouseDown1Pane"),
        ("tmux_mouse_drag1_pane_binding", "MouseDrag1Pane"),
        ("tmux_mouse_drag_end1_pane_binding", "MouseDragEnd1Pane"),
        ("tmux_mouse_up1_pane_binding", "MouseUp1Pane"),
    ):
        binding = _tmux_query("list-keys", "-T", "root", key)
        bindings[field_name] = {
            "present": bool(binding),
            "selects_pane": bool(binding and "select-pane" in binding),
            "forwards_mouse": bool(
                binding and ("send-keys -M" in binding or "send -M" in binding)
            ),
            "sends_f2_marker": bool(binding and "F2" in binding.split()),
        }
    result: dict[str, object] = {
        "curses_has_mouse": has_mouse,
        "terminfo_kmous": capabilities["kmous"],
        "terminfo_xm": capabilities["XM"],
        "mouse_constants": {
            name: getattr(curses, name, None)
            for name in (
                "BUTTON1_PRESSED",
                "BUTTON1_RELEASED",
                "BUTTON1_CLICKED",
                "BUTTON1_DOUBLE_CLICKED",
                "BUTTON1_TRIPLE_CLICKED",
                "REPORT_MOUSE_POSITION",
            )
        },
        "tmux_mouse": options["mouse"],
        "tmux_focus_follows_mouse": options["focus-follows-mouse"],
        "tmux_focus_events": options["focus-events"],
        "tmux_client_termname": _tmux_query(
            "display-message", "-p", "#{client_termname}"
        ),
        **bindings,
    }
    if mouse_mask is not None:
        result["requested_mouse_mask"] = mouse_mask[0]
        result["supported_mouse_mask"] = mouse_mask[1]
    return result


def _visible_entry_trace(
    entries: list[Entry],
    selected: int,
    height: int,
    footer_height: int,
    top: int,
    scroll_offset: int | None,
) -> list[dict[str, object]]:
    content_height = height - footer_height - top + 1
    start, end = _viewport(entries, selected, content_height, scroll_offset)
    return [
        trace
        for index, entry in enumerate(entries[start:end], start)
        if (trace := _trace_entry(entry, index)) is not None
    ]


# Preserve sidebar-local patch points while sharing terminal implementations.
_COLOR = tui._COLOR
_ascii = tui.ascii_mode
_fade = tui.fade


def _icons() -> dict[str, str]:
    return tui.icons(ascii=_ascii())


def _spinner_frame(now: float) -> str:
    return tui.spinner_frame(now, ascii=_ascii())


def _status_icon(status: str, now: float) -> str:
    return tui.status_icon(status, now, ascii=_ascii())


def _init_colors() -> None:
    global _COLOR
    tui.init_colors()
    _COLOR = tui._COLOR


def _color(name: str) -> int:
    return tui.color(name, palette=_COLOR)


def _pane_active() -> bool:
    return cockpit.sidebar_active()


def _target_status(target: Target, snapshot: SessionSnapshot) -> str | None:
    status = workspace.target_status(target, snapshot)
    # Available sources are recreated by SessionReconciler, not a missing overlay.
    return None if status == "missing" else status


def _should_show_unavailable(target: Target, snapshot: SessionSnapshot) -> bool:
    return _target_status(target, snapshot) not in (None, "connecting…")


@dataclass
class RestorationRetry:
    target: Target | None = None
    delay: float = 0
    deadline: float = 0
    overlay: str | None = None
    last_failure: tuple[Target, str] | None = None
    _diagnostic_deferral: tuple[object, ...] | None = field(default=None, compare=False, repr=False)
    _diagnostic_deferred_at: float = field(default=0, compare=False, repr=False)

    def reset(self) -> None:
        if self.target is not None:
            diagnostics.log("restoration_reset", target=_trace_target(self.target),
                            delay=self.delay, deadline=self.deadline, overlay=self.overlay)
        self.target = None
        self.delay = 0
        self.deadline = 0
        # Navigation resets backoff, not consumption of an already sampled exit.
        self._diagnostic_deferral = None
        self._diagnostic_deferred_at = 0

    def deferred(self, reason: str, now: float, **fields: object) -> None:
        if not diagnostics.get_diagnostics().enabled:
            return
        state = (self.target, reason, self.deadline)
        if state != self._diagnostic_deferral or now - self._diagnostic_deferred_at >= 5:
            diagnostics.log("restoration_deferred", reason=reason, target=_trace_target(self.target),
                            delay=self.delay, deadline=self.deadline, overlay=self.overlay, **fields)
            self._diagnostic_deferral = state
            self._diagnostic_deferred_at = now

    def failed(self, target: Target, now: float) -> None:
        timing = load_timing()
        if self.target != target:
            self.reset()
        self.target = target
        self.delay = min(
            self.delay * 2 if self.delay else timing.retry_initial_delay,
            timing.retry_max_delay,
        )
        self.deadline = now + self.delay
        diagnostics.log(
            "restoration_backoff", target=_trace_target(target),
            delay=self.delay, deadline=self.deadline, overlay=self.overlay,
        )


class SessionReconciler:
    def __init__(self) -> None:
        self._pending: dict[Target, tuple[str, SourceSnapshot]] = {}
        self._completed: dict[Target, SourceSnapshot] = {}
        self._awaiting_discovery: dict[Target, tuple[float, float]] = {}
        self._retries: dict[Target, RestorationRetry] = {}
        self._last: Target | None = None
        self._startup_clears: dict[tuple[Target, float, str | None], tuple[threading.Thread, threading.Event]] = {}
        self._shared_launch_id: str | None = None
        self._failed_launch: str | None = None

    def _clear_startup(self, target: Target, deadline: float, launch_id: str | None = None) -> None:
        key = (target, deadline, launch_id)
        if key in self._startup_clears:
            return
        succeeded = threading.Event()

        def clear() -> None:
            if operations.clear_startup(*key):
                succeeded.set()

        worker = threading.Thread(
            target=clear,
            name="letee-startup-cleanup", daemon=True,
        )
        self._startup_clears[key] = (worker, succeeded)
        worker.start()

    def reconcile(
        self,
        favorites: tuple[Target, ...],
        active: Target | None,
        snapshot: SessionSnapshot,
        submit: Callable[[Effect], bool],
        now: float,
        shared_deadline: float | None = None,
        shared_launch_id: str | None = None,
        attachment_failed: bool = False,
        restoration_retry: RestorationRetry | None = None,
    ) -> None:
        if shared_launch_id != self._shared_launch_id:
            if active is not None:
                self._awaiting_discovery.pop(active, None)
            self._shared_launch_id = shared_launch_id
        if attachment_failed and active is not None and self._failed_launch != shared_launch_id:
            self._failed_launch = shared_launch_id
            self._awaiting_discovery.pop(active, None)
            self._retries.setdefault(active, RestorationRetry()).failed(active, now)
            if restoration_retry is not None:
                # A failed launch replaces the screen even without a pane-exit tuple.
                restoration_retry.overlay = None
        # Retain successful clears while their marker is cached, and all pending clears.
        for key, (worker, succeeded) in list(self._startup_clears.items()):
            if not worker.is_alive() and (
                not succeeded.is_set() or key != (active, shared_deadline, shared_launch_id)
            ):
                del self._startup_clears[key]
        targets = list(dict.fromkeys(favorites + ((active,) if active else ())))
        for records in (self._pending, self._completed, self._awaiting_discovery, self._retries):
            for target in list(records):
                if target not in targets:
                    del records[target]
        # Rotate attempts so a failing target cannot monopolize the action runner.
        if self._last in targets:
            index = targets.index(self._last) + 1
            targets = targets[index:] + targets[:index]
        for target in targets:
            source = snapshot.local if target.kind == "local" else snapshot.remotes.get(target.host)
            if source is None or not source.available:
                continue
            startup_wait = self._awaiting_discovery.get(target)
            failed_attachment = target == active and attachment_failed
            if target in source.sessions and not failed_attachment:
                # Cached or already-running discovery cannot confirm a new attachment.
                if startup_wait is not None and source.sampled_at <= startup_wait[0]:
                    continue
                if target == active and shared_deadline is not None:
                    if source.sampled_at <= shared_deadline - cockpit.startup_timeout(target):
                        continue
                self._completed.pop(target, None)
                self._retries.pop(target, None)
                self._awaiting_discovery.pop(target, None)
                if target == active and shared_deadline is not None:
                    self._clear_startup(target, shared_deadline, shared_launch_id)
                continue
            if target == active and shared_deadline is not None:
                if now < shared_deadline and not failed_attachment:
                    continue
                self._clear_startup(target, shared_deadline, shared_launch_id)
            if startup_wait is not None:
                if target == active and now < startup_wait[1]:
                    continue
                del self._awaiting_discovery[target]
            retry = self._retries.get(target)
            # A new per-host sample, not a rewrapped snapshot, permits another attempt.
            if (
                target in self._pending
                or self._completed.get(target) is source
                or (retry is not None and now < retry.deadline)
                # Discovery confirms creation, not successful active attachment.
                or (
                    target == active
                    and restoration_retry is not None
                    and restoration_retry.target == target
                    and now < restoration_retry.deadline
                )
            ):
                continue
            kind = "switch" if target == active else "ensure_created"
            effect = Effect(kind, target, automatic=True)
            if submit(effect):
                self._pending[target] = (effect.request_id, source)
                self._last = target
            return

    def observe(self, result: EffectResult) -> None:
        target = result.effect.target
        if not isinstance(target, Target):
            return
        # Completion owns its queue slot even when it no longer owns the UI.
        pending = self._pending.get(target)
        source = None
        if pending is not None and pending[0] == result.effect.request_id:
            _, source = self._pending.pop(target)
        if not operations.is_current(result):
            return
        succeeded = not result.error and not result.stale_navigation
        overlay = _overlay_status(result.effect) is not None or result.effect.kind == "show_unavailable"
        if result.effect.kind in ("switch", "add_switch", "create") and succeeded and not overlay:
            # respawn-pane confirms launch, not asynchronous session creation.
            timing = load_timing()
            timeout = timing.ssh_auth_timeout if target.kind == "ssh" else timing.local_command_timeout
            completed_at = result.completed_at if result.completed_at is not None else time.monotonic()
            self._awaiting_discovery[target] = (completed_at, completed_at + timeout)
            self._shared_launch_id = result.launch_id
        if overlay and succeeded:
            # Overlays replace the starting attachment, so discovery need not wait for it.
            self._awaiting_discovery.pop(target, None)
        if source is None or not result.effect.automatic or result.effect.kind not in ("switch", "ensure_created"):
            return
        if result.stale_navigation:
            return
        if result.error:
            retry = self._retries.setdefault(target, RestorationRetry())
            retry.failed(target, result.completed_at if result.completed_at is not None else time.monotonic())
        elif result.effect.kind == "ensure_created":
            self._retries.pop(target, None)
            self._completed[target] = source


def _reconcile_attachment_failure(
    interrupted: Target | None,
    target: Target | None,
    failure: tuple[Target, str] | None,
    retry: RestorationRetry,
    now: float,
) -> Target | None:
    if not isinstance(failure, tuple) or failure[0] != target or failure == retry.last_failure:
        return interrupted
    retry.failed(failure[0], now)
    retry.last_failure = failure
    # Every failure path replaces the pane with the unavailable view, never the install hint.
    retry.overlay = None
    return target


def _sync_active_session(
    target: Target | None,
    snapshot: SessionSnapshot,
    interrupted: Target | None,
    submit: Callable[[Effect], bool] | None = None,
    *,
    retry: RestorationRetry | None = None,
    now: float | None = None,
    shared_deadline: float | None = None,
) -> Target | None:
    if retry is not None:
        if retry.target != target:
            retry.reset()
        elif (time.monotonic() if now is None else now) < retry.deadline:
            retry.deferred("backoff", time.monotonic() if now is None else now)
            return interrupted if interrupted == target else None
    if target is None:
        return None
    if sessions.remote_restoring(target):
        return interrupted

    def run(effect: Effect) -> bool:
        diagnostics.log("restoration_requested", **_trace_effect(effect), status=_target_status(target, snapshot))
        if submit is not None:
            accepted = bool(submit(effect))
            if not accepted:
                if retry is not None:
                    retry.deferred("runner_rejected", time.monotonic() if now is None else now,
                                   effect=effect.kind, automatic=effect.automatic)
                else:
                    diagnostics.log("restoration_deferred", reason="runner_rejected", **_trace_effect(effect))
            return accepted
        result = _perform_effect(effect, ())
        if result.error:
            raise SystemExit(result.error)
        return not result.stale_navigation

    def marker_after_submit(next_marker: Target | None) -> Target | None:
        return interrupted if submit is not None else next_marker

    status = _target_status(target, snapshot)
    if (
        status in (*RETRYING_STATUSES, "unavailable")
        and shared_deadline is not None
        and (time.monotonic() if now is None else now) < shared_deadline
    ):
        return interrupted
    if status in RETRYING_STATUSES:
        # Startup moves a host from "connecting…" to "letee missing" under an overlay already on screen.
        stale = retry is not None and (status == sessions.LETEE_MISSING) != (retry.overlay == sessions.LETEE_MISSING)
        if (interrupted != target or stale) and not run(Effect("show_reconnecting", target, automatic=True, message=status)):
            return interrupted
        return marker_after_submit(target)
    if status is None and (interrupted == target or target not in snapshot.sessions):
        if shared_deadline is not None:
            source = snapshot.local if target.kind == "local" else snapshot.remotes.get(target.host)
            if (
                source is not None
                and target in source.sessions
                and source.sampled_at > shared_deadline - cockpit.startup_timeout(target)
            ):
                return None
            if (time.monotonic() if now is None else now) < shared_deadline:
                return interrupted
        return interrupted if not run(Effect("switch", target, automatic=True)) else marker_after_submit(None)
    if status == "unavailable" and interrupted != target:
        return marker_after_submit(target) if run(Effect("show_unavailable", target, automatic=True)) else interrupted
    return interrupted if interrupted == target else None


def _overlay_status(effect: Effect) -> str | None:
    """Status of the reconnecting screen an effect leaves in the right pane, if any."""
    if effect.kind == "show_reconnecting" or operations.installs_letee(effect):
        return effect.message
    return None


def _reconcile_active_session_effect(
    unavailable_target_shown: Target | None,
    result: EffectResult,
    *,
    retry: RestorationRetry | None = None,
    now: float | None = None,
) -> Target | None:
    if result.stale_navigation or not operations.is_current(result):
        diagnostics.log(
            "restoration_result", outcome="stale_navigation", **_trace_effect(result.effect),
            action_id=result.action_id, input_id=result.input_id,
        )
        return unavailable_target_shown
    target = result.effect.target
    if isinstance(target, PaneTarget):
        target = target.target
    navigation = result.effect.kind in ("switch", "add_switch", "switch_pane")
    overlay = _overlay_status(result.effect)
    if result.effect.automatic:
        diagnostics.log(
            "restoration_result", **_trace_effect(result.effect),
            action_id=result.action_id, input_id=result.input_id,
            outcome="failed" if result.error else "attachment_launched" if navigation else "overlay_launched",
        )
    if retry is not None and isinstance(target, Target):
        if result.error and result.effect.automatic and result.effect.kind in (
            "switch", "show_reconnecting", "show_unavailable"
        ):
            completed = result.completed_at if now is None else now
            with diagnostics.get_diagnostics().context(action_id=result.action_id, input_id=result.input_id):
                retry.failed(target, time.monotonic() if completed is None else completed)
        elif not result.effect.automatic and (navigation or overlay is not None):
            retry.reset()
        if not result.error and (navigation or overlay is not None or result.effect.kind == "show_unavailable"):
            # Record which status the screen shows so _sync_active_session can refresh it.
            retry.overlay = overlay
        elif result.error and navigation and not result.effect.automatic:
            # A failed manual switch replaces the screen with the unavailable view.
            retry.overlay = None
    if not result.error and navigation:
        return None
    if (
        result.error
        or (not result.effect.automatic and overlay is None)
    ):
        if (
            result.error
            and not result.stale_navigation
            and result.effect.kind in ("switch", "add_switch", "switch_pane")
        ):
            target = result.effect.target
            if isinstance(target, PaneTarget):
                target = target.target
            if isinstance(target, Target):
                return target
        return unavailable_target_shown
    target = result.effect.target
    if not isinstance(target, Target):
        return unavailable_target_shown
    if overlay is not None or result.effect.kind == "show_unavailable":
        return target
    if result.effect.kind == "switch":
        return None
    return unavailable_target_shown


def _entries(snapshot: SessionSnapshot, favorites: list[Target] | None = None) -> list[Entry]:
    favorites = favorites or []
    slots = {target: slot for slot, target in enumerate(favorites[:9], 1)}
    out: list[Entry] = []
    for target in favorites:
        status = "restoring…" if sessions.remote_restoring(target) else _target_status(target, snapshot)
        out.append(Entry(
            target.session,
            "session",
            target,
            target.host or "localhost",
            unavailable_favorite=status is not None,
            tracked=True,
            shortcut_slot=slots.get(target),
            status=status,
        ))
    return out or [
        Entry("No sessions yet", "empty"),
        Entry(f"Press {'Enter' if _ascii() else '↵'} or click {_icons()['create']} add", "hint"),
    ]


def _addable(source: SourceSnapshot | None) -> bool:
    # Sessions on a host without letee are added now and created after installing letee.
    return source is not None and (source.available or source.status == sessions.LETEE_MISSING)


def _available_locations(snapshot: SessionSnapshot) -> list[tuple[str, str]]:
    locations = [("localhost", "")] if snapshot.local.available else []
    locations.extend((host, host) for host, source in snapshot.remotes.items() if _addable(source))
    return locations


def _valid_session_name(name: str) -> bool:
    try:
        validate_session_name(name)
    except SystemExit as error:
        diagnostics.error(error, handling="validation", operation="validate_session_name")
        return False
    return True


def _name_conflicts(
    name: str,
    host: str,
    existing_sessions: tuple[Target, ...],
    ignore: Target | None = None,
) -> bool:
    kind = "local" if host == "" else "ssh"
    return any(
        target != ignore
        and target.kind == kind
        and target.host == (None if kind == "local" else host)
        and target.session == name
        for target in existing_sessions
    )


def _search_entries(
    host: str,
    filter_text: str,
    snapshot: SessionSnapshot,
    favorites: list[Target],
) -> list[Entry]:
    source = snapshot.local if host == "" else snapshot.remotes.get(host)
    if source is None:
        return [Entry("connecting…", "unavailable", host=host)]
    if not _addable(source):
        label = source.status or (f"reconnecting…: {_unavailable_reason(source)}" if source.error else "reconnecting…")
        return [Entry(label, "unavailable", host=host)]
    needle = filter_text.lower()
    matches = [
        target for target in source.sessions
        if needle in target.session.lower()
    ]
    matches.sort(key=lambda target: target.session != filter_text)
    entries: list[Entry] = []
    if (
        filter_text
        and _valid_session_name(filter_text)
        and not _name_conflicts(filter_text, host, snapshot.sessions)
    ):
        entries.append(Entry(filter_text, "create", host=host))
    entries.extend(Entry(target.session, "session", target, target.host) for target in matches)
    if filter_text and not _valid_session_name(filter_text):
        # Say why typing did not offer a create row.
        return entries + [Entry(NAME_RULE, "hint", host=host)]
    if not entries:
        return [
            Entry("No sessions", "empty", host=host),
            Entry("Type a session name to create", "hint", host=host),
        ]
    return entries


_ERROR_REASONS = (
    ("permission denied", "auth failed"),
    ("could not resolve", "unknown host"),
    ("connection refused", "refused"),
    ("no route to host", "unreachable"),
    ("timed out", "timed out"),
    ("host key verification failed", "host key changed"),
    ("tmux: command not found", "tmux missing"),
    ("tmux: not found", "tmux missing"),
)


def _unavailable_reason(source: SourceSnapshot | None) -> str:
    """A few words on why a host is unavailable; discovery errors are raw ssh/tmux stderr."""
    if source is None:
        return "connecting…"
    if source.status:
        return source.status
    error = (source.error or "").strip()
    lowered = error.lower()
    reason = next((short for needle, short in _ERROR_REASONS if needle in lowered), None)
    return reason or (error.splitlines()[-1] if error else "unavailable")


def _add_entries(
    view: Literal["location", "search"],
    filter_text: str,
    snapshot: SessionSnapshot,
    favorites: list[Target],
    host: str | None = None,
) -> list[Entry]:
    if view == "search":
        return _search_entries(host or "", filter_text, snapshot, favorites)
    entries = [Entry("Select a location", "section")]
    entries.extend(Entry(label, "location", host=entry_host) for label, entry_host in _available_locations(snapshot))
    if not snapshot.local.available:
        entries.append(Entry(f"localhost: {_unavailable_reason(snapshot.local)}", "unavailable", host=""))
    for remote_host, source in snapshot.remotes.items():
        if not _addable(source):
            # Selectable so a broken or mistyped host can be inspected and removed.
            entries.append(Entry(f"{remote_host}: {_unavailable_reason(source)}", "host_unavailable", host=remote_host))
    if not any(entry.kind == "location" for entry in entries):
        entries.append(Entry("No available locations", "hint"))
    entries.append(Entry("add host", "add_host"))
    return entries


def _open_add(state: SidebarState, snapshot: SessionSnapshot) -> None:
    _reset_add(state)
    state.focused_region = "sessions"
    state.selected_index = 0
    state.selected_target = None
    state.add_view = "location"


def _select_location(state: SidebarState, host: str) -> None:
    _clear_status(state)
    state.creation_host = host
    state.creation_text = ""
    state.rename_target = None
    state.add_view = "search"
    state.filter_text = ""
    state.selected_index = 0
    state.selected_target = None


def _start_rename(state: SidebarState, target: Target) -> None:
    _clear_status(state)
    state.add_view = "name"
    state.creation_host = "" if target.kind == "local" else target.host
    state.creation_text = target.session
    state.rename_target = target


def _start_add_host(state: SidebarState) -> None:
    _clear_status(state)
    state.add_view = "host"
    state.creation_host = None
    state.creation_text = ""


def _add_back(state: SidebarState) -> None:
    _clear_status(state)
    state.add_button_selected = False
    if state.rename_target is None and state.add_view in ("search", "host"):
        state.add_view = "location"
        state.filter_text = ""
        state.creation_host = None
        state.creation_text = ""
        state.focused_region = "sessions"
        return
    _reset_add(state)


def _reset_add(state: SidebarState) -> None:
    _clear_status(state)
    state.add_view = None
    state.add_button_selected = False
    state.filter_text = ""
    state.creation_host = None
    state.creation_text = ""
    state.rename_target = None


def _numeric_tmux_id(value: str | None) -> tuple[int, int | str]:
    try:
        return (0, int(value[1:]))
    except (AttributeError, TypeError, ValueError) as error:
        diagnostics.error(error, operation="numeric_tmux_id")
        return (1, value or "")


_STATUS_RANK: dict[str, int] = {
    "input-required": 0, "auth-required": 0,
    "failed": 1, "rejected": 1,
    "completed": 2, "canceled": 2,
    "working": 3, "submitted": 3,
    "idle": 4,
}

_KNOWN_NON_IDLE: set[str] = {
    "working", "submitted", "completed", "canceled", "failed", "rejected", "input-required", "auth-required",
}


def _agent_sort_key(
    entry: Entry,
    favorites: list[Target],
    agent_ordering: Literal["priority", "session"] = "priority",
    agent_alerts: set[tuple[PaneTarget, str]] | None = None,
    transition_at: dict[tuple[PaneTarget, str], float] | None = None,
    idle_since: dict[tuple[PaneTarget, str], float] | None = None,
    **_kwargs,
) -> tuple:
    if transition_at is None:
        transition_at = idle_since
    target = entry.target
    session_index = favorites.index(target) if target and target in favorites else len(favorites)
    pane = entry.pane_target
    window = _numeric_tmux_id(pane.window_id if pane else "")
    pane_id = _numeric_tmux_id(pane.pane_id if pane else "")
    agent_id = entry.agent_id or ""
    if agent_ordering == "session":
        return (session_index, window, pane_id, agent_id)

    is_idle_group = 0 if entry.status in _KNOWN_NON_IDLE else 1
    key = (entry.pane_target, agent_id)
    ts = (transition_at or {}).get(key)
    has_transition = 0 if ts is not None else 1
    recency = -ts if ts is not None else 0
    return (is_idle_group, has_transition, recency, session_index, window, pane_id, agent_id)


def _agent_entries(
    snapshot: SessionSnapshot,
    favorites: list[Target],
    agent_ordering: Literal["priority", "session"] = "priority",
    agent_alerts: set[tuple[PaneTarget, str]] | None = None,
    transition_at: dict[tuple[PaneTarget, str], float] | None = None,
    idle_since: dict[tuple[PaneTarget, str], float] | None = None,
    hidden_agents: set[tuple[PaneTarget, str]] | None = None,
    **_kwargs,
) -> list[Entry]:
    if transition_at is None:
        transition_at = idle_since
    entries = [
        Entry(
            agent.agent_name,
            "agent",
            agent.pane_target.target,
            agent.pane_target.target.host or "localhost",
            pane_target=agent.pane_target,
            agent_id=agent.agent_id,
            status=agent.task_state or "idle",
            runtime_updated_at=agent.runtime_updated_at,
            task_status_timestamp=agent.task_status_timestamp,
        )
        for agent in visible_agents(snapshot, favorites, hidden_agents)
    ]
    entries.sort(
        key=lambda entry: _agent_sort_key(
            entry, favorites, agent_ordering, agent_alerts, transition_at
        )
    )
    return entries


def _update_agent_alerts(
    state: SidebarState,
    snapshot: SessionSnapshot,
    current_target: Target | None,
    now: float | None = None,
    hidden_agents: set[tuple[PaneTarget, str]] | None = None,
) -> bool:
    activity = AgentActivity(state.agent_states, state.agent_transition_at, state.agent_alerts)
    changed = activity.update(snapshot, state.favorites, current_target, now, hidden_agents)
    state.agent_states = activity.states
    state.agent_transition_at = activity.transition_at
    state.agent_alerts = activity.alerts
    return changed


_SELECTABLE_KINDS = ("session", "location", "create", "add_host", "host_unavailable")


def _selectable(entries: list[Entry]) -> list[int]:
    return [i for i, entry in enumerate(entries) if entry.kind in _SELECTABLE_KINDS]


def _selected_index(entries: list[Entry], target: Target | None) -> int:
    if target:
        for i, entry in enumerate(entries):
            if entry.target == target:
                return i
    for i, entry in enumerate(entries):
        if entry.kind == "session":
            return i
    return 0


def _target_index(entries: list[Entry], target: Target, tracked: bool = False) -> int | None:
    matches = [i for i, entry in enumerate(entries) if entry.target == target]
    if not matches:
        return None
    return next((i for i in matches if entries[i].tracked == tracked), matches[0])


def _sync_selection(state: SidebarState, entries: list[Entry]) -> None:
    if state.add_view is None and not _selectable(entries):
        state.add_button_selected = True
    if state.pending_selection is not None:
        index = _target_index(entries, state.pending_selection)
        if index is not None:
            state.selected_index = index
            state.selected_target = state.pending_selection
            state.selected_tracked = entries[index].tracked
            state.pending_selection = None
        return
    if state.selected_target is not None:
        index = _target_index(entries, state.selected_target, state.selected_tracked)
        if index is not None:
            state.selected_index = index
            state.selected_tracked = entries[index].tracked
            return
    choices = _selectable(entries)
    state.selected_index = min(choices, key=lambda index: abs(index - state.selected_index)) if choices else 0
    state.selected_target = entries[state.selected_index].target if choices else None
    state.selected_tracked = entries[state.selected_index].tracked if choices else False


def _reset_selection(
    state: SidebarState,
    entries: list[Entry],
    region: Literal["sessions", "agents"] | None = None,
) -> None:
    if region in (None, "sessions"):
        choices = _selectable(entries)
        state.selected_index = choices[0] if choices else 0
        state.selected_target = entries[state.selected_index].target if choices else None
        state.selected_tracked = entries[state.selected_index].tracked if choices else False
        state.add_button_selected = state.add_view is None and not choices
    if region in (None, "agents"):
        state.agent_selected_index = 0
        state.selected_agent_key = None
        state.agent_scroll_offset = None


def _sync_agent_selection(state: SidebarState, entries: list[Entry]) -> None:
    if state.selected_agent_key:
        for index, entry in enumerate(entries):
            if (entry.pane_target, entry.agent_id) == state.selected_agent_key:
                state.agent_selected_index = index
                return
    if entries:
        state.agent_selected_index = min(state.agent_selected_index, len(entries) - 1)
        entry = entries[state.agent_selected_index]
        state.selected_agent_key = (entry.pane_target, entry.agent_id) if entry.pane_target and entry.agent_id else None
    else:
        state.agent_selected_index = 0
        state.selected_agent_key = None


def _tracked_session_index(entries: list[Entry], target: Target | None) -> int | None:
    if target is None:
        return None
    return next(
        (
            index
            for index, entry in enumerate(entries)
            if entry.kind == "session" and entry.tracked and entry.target == target
        ),
        None,
    )


def _active_agent_index(
    entries: list[Entry], pane_target: PaneTarget | None, agent_id: str | None,
) -> int | None:
    return next(
        (index for index, entry in enumerate(entries)
         if entry.kind == "agent" and entry.pane_target == pane_target and entry.agent_id == agent_id),
        None,
    )


def _alerted_agent_index(
    entries: list[Entry], alerts: set[tuple[PaneTarget, str]]
) -> int | None:
    return next(
        (
            index
            for index, entry in enumerate(entries)
            if entry.kind == "agent"
            and (
                (entry.pane_target, entry.agent_id) in alerts
                or entry.status in _ATTENTION_STATES
            )
        ),
        None,
    )


def _select_session_entry(state: SidebarState, entries: list[Entry], target: Target) -> int | None:
    index = _tracked_session_index(entries, target)
    if index is None:
        return None
    state.focused_region = "sessions"
    state.add_button_selected = False
    state.selected_index = index
    state.selected_target = target
    state.selected_tracked = True
    return index


def _select_alerted_agent(
    state: SidebarState, entries: list[Entry]
) -> Effect | None:
    index = _alerted_agent_index(entries, state.agent_alerts)
    if index is None:
        return None
    entry = entries[index]
    state.focused_region = "agents"
    state.agent_selected_index = index
    state.selected_agent_key = (entry.pane_target, entry.agent_id)
    state.agent_scroll_offset = None
    return Effect("switch_pane", entry.pane_target, message=entry.agent_id or "")


def _transition(
    state: SidebarState,
    action: str,
    target: Target | None = None,
    *,
    unavailable: bool = False,
) -> Effect | None:
    target = target or state.selected_target
    if action in ("switch", "add_switch", "kill"):
        return Effect(action, target=target) if target else None
    if action == "create":
        return Effect("create", target=target) if target else None
    if action == "remove_session" and target in state.favorites:
        previous_favorites = tuple(state.favorites)
        state.favorites.remove(target)
        state.selected_target = None if unavailable else target
        return Effect(
            "save_favorites",
            target=target,
            favorites=tuple(state.favorites),
            message=f"removed {target.format()}",
            previous_favorites=previous_favorites,
        )
    if action in ("move_session_up", "move_session_down"):
        if not target or not state.selected_tracked or target not in state.favorites:
            return None
        index = state.favorites.index(target)
        offset = -1 if action == "move_session_up" else 1
        new_index = index + offset
        if not 0 <= new_index < len(state.favorites):
            edge = "first" if offset < 0 else "last"
            return Effect("status", message=f"already {edge} session")
        previous_favorites = tuple(state.favorites)
        state.favorites[index], state.favorites[new_index] = state.favorites[new_index], state.favorites[index]
        direction = "up" if offset < 0 else "down"
        return Effect(
            "save_favorites", favorites=tuple(state.favorites),
            message=f"moved {target.format()} {direction}",
            favorite_move=(target, state.favorites[index]),
            previous_favorites=previous_favorites,
        )
    return None


def _clear_status(state: SidebarState) -> None:
    state.status = ""
    state.status_deadline = None
    state.status_region = "sessions"


def _set_status(
    state: SidebarState,
    message: str,
    timeout: float,
    region: Literal["sessions", "agents"] = "sessions",
) -> None:
    state.status = message
    state.status_region = region
    state.status_deadline = time.monotonic() + timeout


def _effect_state_trace(state: SidebarState) -> dict[str, object]:
    return {
        "favorites": [target.format() for target in state.favorites],
        "selected_target": _trace_target(state.selected_target),
        "selected_agent": state.selected_agent_key[1] if state.selected_agent_key else None,
        "add_view": state.add_view,
        "status_present": bool(state.status),
        "status_region": state.status_region,
    }


def _log_effect_applied(result: EffectResult, state: SidebarState) -> None:
    state_trace = _effect_state_trace(state)
    diagnostics.log(
        "effect_applied",
        **_trace_effect(result.effect),
        action_id=result.action_id,
        input_id=result.input_id,
        error=bool(result.error),
        stale_navigation=result.stale_navigation,
        **state_trace,
    )


def _apply_effect(
    result: EffectResult,
    state: SidebarState,
    poller: DiscoveryPoller,
    status_timeout: float,
) -> bool:
    effect = result.effect
    if not operations.is_current(result):
        return False
    if effect.automatic and result.stale_navigation:
        _log_effect_applied(result, state)
        return False
    if result.stale_navigation and effect.kind in ("add_switch", "create"):
        # Manual additions only go stale when canceled before anything is saved.
        state.favorites[:] = result.favorites
        _log_effect_applied(result, state)
        return False
    if result.error and not result.partial_success:
        if effect.kind == "save_favorites":
            state.favorites[:] = result.favorites
            if state.selected_target is None and effect.target in state.favorites:
                state.selected_target = effect.target
        if effect.kind == "create" and isinstance(effect.target, Target):
            state.creation_host = "" if effect.target.kind == "local" else effect.target.host
            state.creation_text = effect.target.session
        elif effect.kind == "rename" and isinstance(effect.target, Target):
            state.rename_target = effect.target
            state.creation_host = "" if effect.target.kind == "local" else effect.target.host
            state.creation_text = effect.message
        _set_status(
            state,
            result.error,
            status_timeout,
            "agents" if effect.kind == "kill_agent" else "sessions",
        )
        _log_effect_applied(result, state)
        return False
    if effect.kind in ("switch", "add_switch") and isinstance(effect.target, Target):
        if not result.stale_navigation and not effect.automatic:
            state.filter_text = ""
            state.selected_target = effect.target
        if effect.kind == "add_switch":
            if effect.target not in state.favorites:
                state.favorites.append(effect.target)
            _reset_add(state)
    elif effect.kind == "switch_pane" and isinstance(effect.target, PaneTarget):
        completed_key = (effect.target, effect.message)
        if not result.stale_navigation:
            state.selected_agent_key = completed_key
        else:
            state.agent_alerts.discard(completed_key)
    elif effect.kind == "ensure_created":
        poller.refresh()
    elif effect.kind == "kill_agent" and isinstance(effect.target, PaneTarget):
        agent_key = (effect.target, effect.agent_id)
        if not effect.agent_id and state.selected_agent_key and state.selected_agent_key[0] == effect.target:
            agent_key = state.selected_agent_key
        if agent_key[1]:
            state.hidden_agents.add(agent_key)
            state.agent_alerts.discard(agent_key)
            state.agent_states.pop(agent_key, None)
            state.agent_transition_at.pop(agent_key, None)
        poller.refresh()
        name = effect.message or "agent"
        _set_status(
            state,
            f"killed agent {name} in {effect.target.target.format()}",
            status_timeout,
            "agents",
        )
    elif effect.kind == "create" and isinstance(effect.target, Target):
        if effect.target not in state.favorites:
            state.favorites.append(effect.target)
        _reset_add(state)
        state.pending_selection = effect.target
        poller.refresh()
        _set_status(state, f"added {effect.target.session}", status_timeout)
    elif effect.kind == "rename" and isinstance(effect.target, Target):
        renamed = _renamed_target(effect)
        if renamed is None:
            _log_effect_applied(result, state)
            return False
        state.favorites[:] = list(result.favorites)
        if state.selected_target == effect.target:
            state.selected_target = renamed
        poller.discard(effect.target)
        poller.refresh()
        _reset_add(state)
        _set_status(state, f"renamed {effect.target.session} to {renamed.session}", status_timeout)
    elif effect.kind == "kill" and isinstance(effect.target, Target):
        if effect.target in state.favorites:
            state.favorites.remove(effect.target)
        poller.discard(effect.target)
        poller.refresh()
        state.selected_target = effect.target
        _set_status(state, f"killed {effect.target.format()}", status_timeout)
    elif effect.kind == "save_favorites":
        state.favorites[:] = result.favorites
        _set_status(state, effect.message, status_timeout)
    elif effect.kind == "status":
        _set_status(state, effect.message, status_timeout)
    if result.error:
        _set_status(
            state,
            result.error,
            status_timeout,
            "agents" if effect.kind == "kill_agent" else "sessions",
        )
    _log_effect_applied(result, state)
    return False


def _execute(
    effect: Effect,
    state: SidebarState,
    poller: DiscoveryPoller,
    status_timeout: float,
    input_id: str | None = None,
) -> bool:
    debug = diagnostics.get_diagnostics(server=cockpit.tmux.SERVER)
    action_id = debug.new_action_id()
    debug.emit(
        "effect_requested",
        **_trace_effect(effect),
        action_id=action_id,
        input_id=input_id,
        synchronous=True,
    )
    debug.emit(
        "effect_submitted",
        **_trace_effect(effect),
        action_id=action_id,
        input_id=input_id,
        accepted=True,
        queued=False,
        synchronous=True,
    )
    with debug.context(action_id=action_id, input_id=input_id):
        result = _perform_effect(effect, tuple(state.favorites))
    if action_id is not None:
        result = replace(result, action_id=action_id, input_id=input_id)
    applied = _apply_effect(result, state, poller, status_timeout)
    if not applied:
        poller.observe_effect(result)
    return applied


class EffectRunner:
    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="letee-action")
        self._recovery_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="letee-recovery")
        # Explicit navigation must not queue behind background restores waiting on one host.
        self._navigation_recovery_executor = ThreadPoolExecutor(thread_name_prefix="letee-navigation-recovery")
        self._recoveries: dict[Target, Future[EffectResult]] = {}
        # Replaced recoveries still report back so the reconciler can clear their pending request.
        self._superseded_recoveries: list[Future[EffectResult]] = []
        self._recovery_revisions: dict[Target | PaneTarget, int] = {}
        self._recovery_effects: dict[Target, Effect] = {}
        self._recovery_followups: dict[Target, tuple[Effect, tuple[Target, ...], str | None, int]] = {}
        self._navigation_revision = 0
        self._future: Future[EffectResult] | None = None
        self._effect: Effect | None = None
        self._action_id: str | None = None
        self._input_id: str | None = None
        self._pending_navigation: tuple[
            Effect, tuple[Target, ...], str | None, str | None
        ] | None = None

    def _state_trace(self) -> dict[str, object]:
        pending = self._pending_navigation[0] if self._pending_navigation else None
        return {
            "runner_busy": self._future is not None,
            "runner_active_effect": self._effect.kind if self._effect else None,
            "runner_active_action_id": self._action_id,
            "runner_pending_effect": pending.kind if pending else None,
            "runner_pending_action_id": self._pending_navigation[2] if self._pending_navigation else None,
        }

    def _start(
        self,
        effect: Effect,
        favorites: tuple[Target, ...],
        action_id: str | None,
        input_id: str | None,
    ) -> None:
        with diagnostics.get_diagnostics().context(action_id=action_id, input_id=input_id):
            with diagnostics.operation("effect_submit", **_trace_effect(effect)):
                self._future = self._executor.submit(
                    copy_context().run, self._run_effect, effect, favorites, action_id, input_id
                )

    @staticmethod
    def _run_effect(
        effect: Effect,
        favorites: tuple[Target, ...],
        action_id: str | None,
        input_id: str | None,
    ) -> EffectResult:
        debug = diagnostics.get_diagnostics(server=cockpit.tmux.SERVER)
        started = time.monotonic_ns()
        with debug.context(action_id=action_id, input_id=input_id):
            debug.emit(
                "effect_worker_started",
                **_trace_effect(effect),
                action_id=action_id,
                input_id=input_id,
            )
            try:
                result = _perform_effect(effect, favorites)
            except BaseException as error:
                diagnostics.error(error, handling="reraise", operation="effect_worker", **_trace_effect(effect))
                duration_ms = (time.monotonic_ns() - started) / 1_000_000
                debug.emit(
                    "effect_worker_error",
                    **_trace_effect(effect),
                    action_id=action_id,
                    input_id=input_id,
                    error_type=type(error).__name__,
                )
                debug.emit(
                    "effect_worker_completed",
                    **_trace_effect(effect),
                    action_id=action_id,
                    input_id=input_id,
                    duration_ms=duration_ms,
                    error=True,
                    stale_navigation=False,
                )
                raise
            debug.emit(
                "effect_worker_completed",
                **_trace_effect(effect),
                action_id=action_id,
                input_id=input_id,
                duration_ms=(time.monotonic_ns() - started) / 1_000_000,
                error=bool(result.error),
                stale_navigation=result.stale_navigation,
            )
        return replace(
            result, action_id=action_id, input_id=input_id, completed_at=time.monotonic()
        )

    @property
    def busy(self) -> bool:
        return self._future is not None

    @property
    def blocks_favorite_changes(self) -> bool:
        return self._effect is not None and (
            self._effect.kind in ("add_switch", "create", "kill", "rename", "ensure_created", "save_favorites")
            or (self._effect.automatic and self._effect.kind == "switch")
        )

    def submit(
        self,
        effect: Effect,
        favorites: tuple[Target, ...],
        input_id: str | None = None,
    ) -> bool:
        effect = operations.capture(effect)
        remote_recovery = operations.needs_remote_recovery(effect)
        running = self._recovery_effects.get(effect.target) if remote_recovery else None
        # An explicit request that overlaps background preparation waits for it instead of being dropped.
        follow_up = (
            running is not None and not effect.automatic
            and running.automatic and running.kind == "ensure_created"
        )
        if running is not None and (effect.automatic or (
            self._recovery_revisions[effect.target] == self._navigation_revision
            and (not follow_up or effect.target in self._recovery_followups)
        )):
            return False
        # A request the busy runner rejects must not invalidate the work it already accepted.
        rejected = not remote_recovery and self._future is not None and not (
            self._effect is not None
            and self._effect.kind in ("switch", "switch_pane", "show_reconnecting", "ensure_created")
            and effect.kind in ("switch", "switch_pane", "show_reconnecting")
        )
        if not rejected and not effect.automatic and effect.kind in (
            "switch", "switch_pane", "add_switch", "create", "show_reconnecting"
        ):
            self._navigation_revision += 1
        if remote_recovery or (not effect.automatic and effect.kind in (
            "switch", "switch_pane", "add_switch", "create", "show_reconnecting"
        )):
            revision = self._navigation_revision
            effect = replace(effect, navigation_current=lambda: self._navigation_revision == revision)
        if remote_recovery:
            if not effect.automatic and self._pending_navigation is not None:
                old_effect, _, old_action_id, old_input_id = self._pending_navigation
                self._pending_navigation = None
                diagnostics.get_diagnostics(server=cockpit.tmux.SERVER).emit(
                    "effect_result",
                    **_trace_effect(old_effect),
                    action_id=old_action_id,
                    input_id=old_input_id,
                    status="superseded",
                    stale_navigation=True,
                    **self._state_trace(),
                )
            if follow_up:
                self._recovery_revisions[effect.target] = revision
                self._recovery_followups[effect.target] = (effect, favorites, input_id, revision)
            else:
                self._start_recovery(effect, favorites, input_id, revision)
            return True
        debug = diagnostics.get_diagnostics(server=cockpit.tmux.SERVER)
        action_id = debug.new_action_id()
        debug.emit(
            "effect_requested",
            **_trace_effect(effect),
            action_id=action_id,
            input_id=input_id,
            **self._state_trace(),
        )
        if self._future is not None:
            if not rejected:
                if self._pending_navigation is not None:
                    old_effect, _, old_action_id, old_input_id = self._pending_navigation
                    debug.emit(
                        "effect_result",
                        **_trace_effect(old_effect),
                        action_id=old_action_id,
                        input_id=old_input_id,
                        status="superseded",
                        stale_navigation=True,
                        superseded_by_action_id=action_id,
                        **self._state_trace(),
                    )
                self._pending_navigation = (effect, favorites, action_id, input_id)
                debug.emit(
                    "effect_submitted",
                    **_trace_effect(effect),
                    action_id=action_id,
                    input_id=input_id,
                    accepted=True,
                    queued=True,
                    **self._state_trace(),
                )
                return True
            debug.emit(
                "effect_submitted",
                **_trace_effect(effect),
                action_id=action_id,
                input_id=input_id,
                accepted=False,
                queued=False,
                rejection="runner_busy",
                **self._state_trace(),
            )
            return False
        self._effect = effect
        self._action_id = action_id
        self._input_id = input_id
        debug.emit(
            "effect_submitted",
            **_trace_effect(effect),
            action_id=action_id,
            input_id=input_id,
            accepted=True,
            queued=False,
            **self._state_trace(),
        )
        self._start(effect, favorites, action_id, input_id)
        return True

    def _start_recovery(
        self,
        effect: Effect,
        favorites: tuple[Target, ...],
        input_id: str | None,
        revision: int,
    ) -> None:
        self._recovery_revisions[effect.target] = revision
        self._recovery_effects[effect.target] = effect
        if effect.target in self._recoveries:
            self._superseded_recoveries.append(self._recoveries[effect.target])
        executor = self._recovery_executor if effect.automatic else self._navigation_recovery_executor
        self._recoveries[effect.target] = executor.submit(
            copy_context().run, self._run_effect, effect, favorites, None, input_id)

    def poll(self) -> EffectResult | None:
        for future in self._superseded_recoveries:
            if future.done():
                self._superseded_recoveries.remove(future)
                return future.result()
        for target, future in list(self._recoveries.items()):
            if future.done():
                del self._recoveries[target]
                del self._recovery_revisions[target]
                del self._recovery_effects[target]
                follow_up = self._recovery_followups.pop(target, None)
                if follow_up is not None and follow_up[0].navigation_current():
                    self._start_recovery(*follow_up)
                return future.result()
        if self._future is None or not self._future.done():
            return None
        debug = diagnostics.get_diagnostics(server=cockpit.tmux.SERVER)
        action_id = self._action_id
        input_id = self._input_id
        active_effect = self._effect
        try:
            result = self._future.result()
        except BaseException as error:
            diagnostics.error(error, handling="reraise", operation="effect_collect", action_id=action_id, input_id=input_id)
            debug.emit(
                "effect_result",
                **(_trace_effect(active_effect) if active_effect else {}),
                action_id=action_id,
                input_id=input_id,
                status="error",
                error_type=type(error).__name__,
                **self._state_trace(),
            )
            raise
        if self._pending_navigation is None:
            self._future = None
            self._effect = None
            self._action_id = None
            self._input_id = None
            debug.emit(
                "effect_result",
                **_trace_effect(result.effect),
                action_id=action_id,
                input_id=input_id,
                status="stale" if result.stale_navigation else "ready",
                stale_navigation=result.stale_navigation,
                error=bool(result.error),
                **self._state_trace(),
            )
            if action_id is None:
                return result
            return replace(result, action_id=action_id, input_id=input_id)
        effect, favorites, next_action_id, next_input_id = self._pending_navigation
        self._pending_navigation = None
        debug.emit(
            "effect_result",
            **_trace_effect(result.effect),
            action_id=action_id,
            input_id=input_id,
            status="superseded",
            stale_navigation=True,
            error=bool(result.error),
            superseded_by_action_id=next_action_id,
            **self._state_trace(),
        )
        self._effect = effect
        self._action_id = next_action_id
        self._input_id = next_input_id
        self._start(effect, favorites, next_action_id, next_input_id)
        if result.effect.kind == "ensure_created":
            return result
        stale_result = replace(
            result, stale_navigation=True, action_id=action_id, input_id=input_id,
        )
        return stale_result

    def close(self) -> None:
        with diagnostics.operation("effect_shutdown"):
            self._executor.shutdown(wait=True, cancel_futures=True)
            self._recovery_executor.shutdown(wait=True, cancel_futures=True)
            self._navigation_recovery_executor.shutdown(wait=True, cancel_futures=True)


def _current_target() -> Target | None:
    return cockpit.current_target()


class _HostsWatcher:
    """Track `hosts` in config.toml so edits apply without restarting."""

    def __init__(self) -> None:
        # Read the revision first so an edit racing startup is still picked up.
        self._revision = config.config_revision()
        self.hosts = tuple(load_hosts())

    def changed_hosts(self) -> tuple[str, ...] | None:
        """Return the new host list after an edit to it; raise if config.toml is unreadable or invalid."""
        revision = config.config_revision()
        if revision == self._revision:
            return None
        self._revision = revision
        hosts = tuple(load_hosts())
        if hosts == self.hosts:
            return None
        self.hosts = hosts
        return hosts


class AsyncStatusPoller(runtime.StatusPoller):
    def __init__(self, poller: DiscoveryPoller, current_target: Target | None) -> None:
        super().__init__(poller, current_target)
        self.startup_deadline: float | None = None
        self.launch_id: str | None = operations.launch_identity()
        self.attachment_failed = False
        self._refresh_started_at = 0.0
        self._synchronize_pending = True
        self._sample_revision = config.sessions_revision()
        self._cache_revision = None

    def _poll_state(self) -> StatusPollState:
        return StatusPollState(
            self.snapshot,
            self.current_target,
            self.bell_target,
            self.current_agent,
            self.pane_active,
            self._suppressed_target,
            self.startup_deadline,
            self._synchronize_pending,
        )

    def _sample(
        self,
        commands: tuple[runtime.StatusCommand, ...],
        generation: int,
        state: StatusPollState | None = None,
        synchronize: bool = False,
    ) -> StatusResult:
        launch_id = None
        attachment_failed = False
        attachment_failure = None
        synchronize = synchronize or (state is not None and state.synchronize)
        state = state or self._poll_state()
        snapshot = state.snapshot
        current_target = state.current_target
        bell_target = state.bell_target
        stored_agent = state.current_agent
        pane_active = state.pane_active
        startup_deadline = state.startup_deadline
        suppression_expired = False
        sampled = False
        synchronized = False
        try:
            self._apply_commands(commands)
            revision = config.config_revision()
            if revision != self._cache_revision:
                operations.reconcile_cache()
                self._cache_revision = revision
            launch_id, status, current_target, startup_deadline = operations.sample_target(
                synchronize=synchronize, cached_target=state.current_target,
            )
            if status is None:
                raise SystemExit("invalid cockpit status snapshot")
            sampled = True
            suppressed_target = state.suppressed_target
            suppression_expired = (
                suppressed_target is not None
                and status.current_target != suppressed_target
            )
            if suppression_expired:
                suppressed_target = None
            if synchronize:
                suppressed_target = state.current_target if current_target is None else None
                suppression_expired = False
            if current_target == suppressed_target:
                current_target = None
            active_host = current_target.host if current_target and current_target.kind == "ssh" else None
            self._poller.tick(active_host)
            snapshot = self._poller.snapshot
            if status.parked_bells:
                snapshot = replace(snapshot, parked_bells=status.parked_bells)
            bell_target = status.bell_target
            stored_agent = status.current_agent
            pane_active = status.pane_active
            attachment_failed = status.attachment_failed
            attachment_failure = status.attachment_failure
            synchronized = synchronize
        except (OSError, SystemExit, subprocess.SubprocessError) as error:
            diagnostics.error(error, handling="fallback", operation="status_sample", generation=generation)
        current_agent = _focused_agent_id(snapshot, current_target, stored_agent)
        return StatusResult(
            snapshot,
            current_target,
            bell_target,
            current_agent,
            pane_active,
            generation,
            any(command == "refresh" for command, _ in commands),
            suppression_expired,
            sampled,
            attachment_failure=attachment_failure,
            startup_deadline=startup_deadline,
            synchronized=synchronized,
            launch_id=launch_id,
            attachment_failed=attachment_failed,
        )

    def tick(self, now: float) -> bool:
        debug = diagnostics.get_diagnostics(server=cockpit.tmux.SERVER)
        changed = False
        self.status_sampled = False
        if self._future is not None and self._future.done():
            with debug.context(**self._future_trace):
                try:
                    with diagnostics.operation("status_collect"):
                        result = self._future.result()
                except BaseException:
                    debug.emit("status_result", accepted=False, reason="worker_failed", generation=self._generation)
                    raise
            self._future = None
            if result.refreshed is True:
                self._refresh_pending = any(
                    command == "refresh" for command, _ in self._commands
                )
            reason = (
                "generation_changed" if result.generation != self._generation else
                "launch_changed" if result.launch_id is not None and result.launch_id != operations.launch_identity() else
                "sessions_changed" if self._sample_revision != config.sessions_revision() else
                "current_generation"
            )
            accepted = reason == "current_generation"
            debug.emit(
                "status_result", **self._future_trace, accepted=accepted, reason=reason,
                generation=result.generation, current_generation=self._generation,
                sampled=result.sampled, refreshed=result.refreshed,
                discovery_requests={"local": result.snapshot.local.request_id,
                                    **{host: source.request_id if source else None
                                       for host, source in result.snapshot.remotes.items()}},
            )
            if accepted:
                self.snapshot_trace = dict(self._future_trace)
                changed = (
                    result.snapshot != self.snapshot
                    or result.current_target != self.current_target
                )
                if result.synchronized:
                    self.synchronize_target(result.current_target)
                    self._synchronize_pending = False
                self.status_sampled = result.sampled
                self.snapshot = result.snapshot
                if self._refresh_target is not None:
                    target = self._refresh_target
                    source = self.snapshot.remotes.get(target.host) if target.kind == "ssh" else None
                    if (
                        target in self.snapshot.sessions
                        or (result.refreshed is True and target.kind == "local")
                        or (source is not None and (
                            not source.available or source.sampled_at > self._refresh_started_at
                        ))
                    ):
                        self._refresh_target = None
                if result.suppression_expired:
                    self._suppressed_target = None
                self.current_target = result.current_target
                self.startup_deadline = result.startup_deadline
                self.attachment_failed = result.attachment_failed
                self.attachment_failure = result.attachment_failure
                if result.sampled and not result.synchronized and result.launch_id != self.launch_id:
                    self.request_target_sync()
                self.launch_id = result.launch_id
                self.bell_target = result.bell_target
                if self._pending_agent is None:
                    self.current_agent = result.current_agent
                elif self._pending_agent[0] in result.snapshot.focused_panes:
                    self._pending_agent = None
                    self.current_agent = result.current_agent
                else:
                    self.current_agent = self._pending_agent[1]
                self.pane_active = result.pane_active
        if self._future is None and now >= self._next_poll:
            commands, self._commands = tuple(self._commands), []
            self._sample_revision = config.sessions_revision()
            self._future_trace = {
                "request_id": debug.new_id("request"),
                "sample_id": debug.new_id("sample"),
                "snapshot_id": debug.new_id("snapshot"),
                **debug.context_values(),
            }
            debug.emit(
                "status_requested", **self._future_trace, generation=self._generation,
                commands=[command for command, _ in commands],
            )
            with debug.context(**self._future_trace):
                with diagnostics.operation("status_submit", generation=self._generation):
                    self._future = self._executor.submit(
                        copy_context().run, self._run_sample, commands, self._generation,
                        self._poll_state(), dict(self._future_trace),
                    )
            self._next_poll = now + STATUS_POLL_INTERVAL
        return changed

    def observe_effect(self, result: EffectResult) -> None:
        if result.stale_navigation or not operations.is_current(result):
            return
        if result.launch_id is not None:
            if result.launch_id != self.launch_id:
                self.attachment_failed = False
            self.launch_id = result.launch_id
        if result.error:
            if (
                not result.partial_success
                and result.effect.kind in ("switch", "add_switch", "switch_pane")
            ):
                self._generation += 1
                self.startup_deadline = None
            if not result.partial_success:
                return
        target = result.effect.target
        if result.effect.kind in ("switch", "add_switch", "create") and isinstance(target, Target):
            self._suppressed_target = None
            self.current_target = target
            self.current_agent = None
            self._pending_agent = None
            self._generation += 1
            self.startup_deadline = None
        elif result.effect.kind == "switch_pane" and isinstance(target, PaneTarget):
            self._suppressed_target = None
            self.current_target = target.target
            self.current_agent = result.effect.message or None
            self._pending_agent = (
                (target, result.effect.message) if result.effect.message else None
            )
            self._generation += 1
            self.startup_deadline = None
        elif (
            result.effect.kind == "show_reconnecting"
            and not result.effect.automatic
            and isinstance(target, Target)
        ):
            self._suppressed_target = None
            self.current_target = target
            self.current_agent = None
            self._pending_agent = None
            self._generation += 1
            self.startup_deadline = None
        elif (
            result.effect.kind in ("show_reconnecting", "show_unavailable")
            and result.effect.automatic
            and not result.error
        ):
            self._generation += 1
            self.startup_deadline = None
        elif result.effect.kind == "rename" and isinstance(target, Target):
            renamed = _renamed_target(result.effect)
            if renamed is None:
                return
            if self.current_target == target:
                self.current_target = renamed
                self._refresh_target = renamed
                self._refresh_started_at = time.monotonic()
            if self.bell_target == target:
                self.bell_target = renamed
            self._generation += 1
            self.startup_deadline = None
        elif result.effect.kind == "kill" and isinstance(target, Target):
            if result.reset_matched or self.current_target == target:
                self._suppressed_target = target
                self.current_target = None
                self._generation += 1
                self.startup_deadline = None
        elif result.effect.kind == "save_favorites" and isinstance(target, Target):
            if target not in result.favorites and self.current_target == target:
                self.current_target = None
                self._generation += 1
                self.startup_deadline = None

    def request_target_sync(self) -> None:
        self._synchronize_pending = True
        self._generation += 1
        self._next_poll = 0.0

    def synchronize_target(self, target: Target | None) -> None:
        if target == self.current_target:
            return
        self._suppressed_target = self.current_target if target is None else None
        self.current_target = target
        self.current_agent = None
        self._pending_agent = None
        self._refresh_target = None
        self._generation += 1
        self.startup_deadline = None

    @property
    def refresh_pending(self) -> bool:
        return self._synchronize_pending or self._refresh_pending or self._refresh_target is not None


def _search_key(
    state: SidebarState,
    key: int,
    snapshot: SessionSnapshot,
) -> bool:
    if key in (curses.KEY_BACKSPACE, 8, 127):
        state.filter_text = state.filter_text[:-1]
    elif 32 <= key <= 126:
        if len(state.filter_text) < 64:
            state.filter_text += chr(key)
    else:
        return False
    state.selected_target = None
    state.selected_index = 0
    state.selected_tracked = False
    state.add_button_selected = False
    _clear_status(state)
    text = state.filter_text
    if text and not _valid_session_name(text):
        state.status = "Session names must match [A-Za-z0-9_-]{1,64}"
    return True


def _edit_text(state: SidebarState, key: int) -> None:
    """Shared editing for the rename and add-host fields."""
    if key in (curses.KEY_BACKSPACE, 8, 127):
        state.creation_text = state.creation_text[:-1]
    elif 32 <= key <= 126 and len(state.creation_text) < 64:
        state.creation_text += chr(key)


def _host_key(state: SidebarState, key: int) -> str | None:
    """Edit the add-host field; Enter returns the validated host."""
    if key in (10, 13, curses.KEY_ENTER):
        return validate_host(state.creation_text)
    _edit_text(state, key)
    _clear_status(state)
    return None


def _rename_key(
    state: SidebarState,
    key: int,
    existing_sessions: tuple[Target, ...] = (),
) -> Effect | None:
    if state.rename_target is None:
        return None
    if key in (27, 3):
        _reset_add(state)
        return None
    if key in (10, 13, curses.KEY_ENTER):
        name = validate_session_name(state.creation_text)
        if _name_conflicts(
            name, state.creation_host or "", existing_sessions, state.rename_target
        ):
            raise SystemExit("Session already exists on this host")
        if name == state.rename_target.session:
            _reset_add(state)
            return None
        return Effect("rename", target=state.rename_target, message=name)
    _edit_text(state, key)
    _clear_status(state)
    if _name_conflicts(
        state.creation_text, state.creation_host or "", existing_sessions, state.rename_target
    ):
        state.status = "Session already exists on this host"
    return None


def _agent_layout(
    height: int,
    footer_height: int,
    agent_entries: list[Entry],
    agent_percentage: int,
    name_input: bool,
    session_entries: list[Entry],
) -> tuple[int, int, int, int]:
    footer_top = height - footer_height
    session_top = 3 if name_input else 2
    minimum_agent_rows = 5 if any(entry.kind == "agent" for entry in agent_entries) else 3
    available = footer_top - session_top - 1
    wanted = max(minimum_agent_rows, round(available * agent_percentage / 100))
    # The percentage is the agents' minimum share: rows sessions would leave blank go to agents,
    # keeping one spare row so a move-mode drop prompt does not scroll the list.
    unused = available - sum(_entry_height(entry) for entry in session_entries) - 1
    agent_body = min(max(minimum_agent_rows, wanted, unused), available - 1)
    separator = footer_top - agent_body - 1
    return footer_top, session_top, minimum_agent_rows, separator


def _list_too_short(footer_top: int, session_top: int, minimum_agent_rows: int) -> bool:
    return footer_top - session_top < 2 + minimum_agent_rows


def _agent_prompt_row(
    stdscr: curses.window,
    footer_height: int,
    agent_entries: list[Entry],
    agent_percentage: int,
    name_input: bool,
    session_entries: list[Entry],
) -> int:
    h, _ = stdscr.getmaxyx()
    _, _, _, separator = _agent_layout(h, footer_height, agent_entries, agent_percentage, name_input, session_entries)
    return max(0, min(h - 1, separator + 2))


def _refresh_screen(stdscr: curses.window) -> None:
    with diagnostics.operation("sidebar_refresh"):
        stdscr.refresh()


def _read_key(
    stdscr: curses.window,
    prompt: str,
    name_input: bool = False,
    row: int | None = None,
    input_callback: Callable[[int], object] | None = None,
    input_reader: Callable[[], object] | None = None,
) -> int:
    h, w = stdscr.getmaxyx()
    row = row if row is not None else (2 if name_input else 1)
    row = max(0, min(h - 1, row))
    width = max(1, w)
    attr = (_color("danger") or 0) | curses.A_BOLD
    stdscr.timeout(-1)
    try:
        stdscr.addnstr(row, 0, " " * width, width)
        stdscr.addnstr(row, 0, _truncate_cells(prompt, width), width, attr)
        _refresh_screen(stdscr)
        key = input_reader() if input_reader is not None else stdscr.getch()
        if isinstance(key, InputEvent):
            key = key.key_code
        if input_callback is not None:
            input_callback(key)
        return key
    finally:
        stdscr.addnstr(row, 0, " " * width, width)
        _refresh_screen(stdscr)
        stdscr.timeout(UI_POLL_INTERVAL_MS)


def _bell_targets(
    snapshot: SessionSnapshot,
    cockpit_target: Target | None = None,
    favorites: list[Target] | tuple[Target, ...] | None = None,
) -> set[Target]:
    targets = set(snapshot.bells)
    if cockpit_target:
        targets.add(cockpit_target)
    return targets if favorites is None else targets & set(favorites)


def _entry_height(entry: Entry) -> int:
    # Tracked sessions are one row; a second row explains why one is unavailable.
    # The agent order toggle gets a blank row so it does not crowd the first agent.
    return 2 if (entry.tracked and entry.unavailable_favorite) or entry.kind in ("order", "agent") else 1


def _row_offsets(entries: list[Entry], move_target_entry: int | None = None) -> list[int]:
    """Cumulative row starts; a move target is drawn as its first row plus a drop prompt."""
    offsets = [0]
    for index, entry in enumerate(entries):
        offsets.append(offsets[-1] + (2 if index == move_target_entry else _entry_height(entry)))
    return offsets


def _alerted(
    entry: Entry, bell_targets: set[Target], current_target: Target | None,
    agent_alerts: set[tuple[PaneTarget, str]] | None,
) -> bool:
    """Whether a row should carry the alert mark; the visible session never does."""
    if entry.kind == "session":
        return entry.target in bell_targets and entry.target != current_target
    if entry.kind == "agent":
        return (entry.pane_target, entry.agent_id) in (agent_alerts or set())
    return False


def _agent_row_parts(
    entry: Entry, pointer: str | None, width: int, now: datetime | None,
    agent_alerts: set[tuple[PaneTarget, str]] | None, spinner_frame: str | None,
) -> tuple[str, str]:
    """Independently clipped status and session/window lines for an expanded agent."""
    status = entry.status or "unknown"
    indicator = pointer or (spinner_frame if status == "working" and spinner_frame else _status_icon(status, time.monotonic()))
    timestamp = entry.task_status_timestamp or entry.runtime_updated_at
    duration = ""
    if status == "working" and timestamp:
        duration = " " + _format_duration(((now or datetime.now(timezone.utc)) - timestamp).total_seconds())
    alert = f" {_icons()['alert']}" if _alerted(entry, set(), None, agent_alerts) else ""
    prefix, suffix = f"{indicator} ", f"{_SEPARATOR[_ascii()]}{status}{duration}{alert}"
    window = entry.pane_target.window_name if entry.pane_target else ""
    room = width - _cell_width(prefix + suffix)
    name = _truncate_cells(entry.label, max(0, room))
    location = ""
    if entry.target:
        branch = "`-" if _ascii() else "└─"
        location = f"  {branch} {entry.target.session}"
        if window:
            location += f"{_SEPARATOR[_ascii()]}{window}"
    return _truncate_cells(prefix + name + suffix, width), _truncate_cells(location, width)


def _host_tag(entry: Entry) -> str:
    return f"@{entry.host}" if entry.target is not None and entry.target.kind == "ssh" and entry.host else ""


def _viewport(
    entries: list[Entry], selected: int, height: int, scroll_offset: int | None = None,
    move_target_entry: int | None = None,
) -> tuple[int, int]:
    body = max(0, height - 2)
    if not entries or body <= 0:
        return selected, selected
    if body == 1:
        if scroll_offset is not None:
            start = max(0, min(scroll_offset, len(entries) - 1))
            return start, min(len(entries), start + 1)
        return selected, min(len(entries), selected + 1)

    if scroll_offset is not None:
        start = max(0, min(scroll_offset, len(entries) - 1))
        row_offsets = _row_offsets(entries, move_target_entry)
        end = start + 1
        while end < len(entries):
            rows = row_offsets[end + 1] - row_offsets[start]
            used = rows + int(start > 0) + int(end + 1 < len(entries))
            if used > body:
                break
            end += 1
        return start, end

    best = (selected, min(len(entries), selected + 1))
    best_score = (-1, -1, -1)
    row_offsets = _row_offsets(entries, move_target_entry)
    for start in range(selected + 1):
        for end in range(selected + 1, len(entries) + 1):
            rows = row_offsets[end] - row_offsets[start]
            used = rows + int(start > 0) + int(end < len(entries))
            if used > body:
                break
            score = (rows, end - start, -abs((start + end - 1) - 2 * selected))
            if score > best_score:
                best, best_score = (start, end), score
    return best


def _max_scroll_offset(entries: list[Entry], viewport_height: int) -> int:
    body = max(1, viewport_height - 2)
    row_offsets = _row_offsets(entries)
    total = row_offsets[-1]
    for offset in range(len(entries)):
        if total - row_offsets[offset] + int(offset > 0) <= body:
            return offset
    return max(0, len(entries) - 1)


def _entry_at_row(
    entries: list[Entry], selected: int, row: int, height: int, footer_height: int, top: int = 1,
    scroll_offset: int | None = None, move_target_entry: int | None = None,
) -> int | None:
    content_height = height - footer_height - top + 1
    start, end = _viewport(entries, selected, content_height, scroll_offset, move_target_entry)
    entry_row = row - top - int(start > 0)
    if entry_row < 0 or row >= height - footer_height:
        return None
    # A move target's drop prompt maps to the target, so clicking it places the session there.
    row_offsets = _row_offsets(entries, move_target_entry)
    for index in range(start, end):
        if entry_row < row_offsets[index + 1] - row_offsets[index]:
            if entries[index].kind == "order" and entry_row:
                return None
            return index if entries[index].kind in (*_SELECTABLE_KINDS, "agent", "order") else None
        entry_row -= row_offsets[index + 1] - row_offsets[index]
    return None


def _move_handle_bounds(width: int) -> tuple[int, int]:
    center = max(0, width - 2)
    half_width = MOVE_HANDLE_WIDTH // 2
    return max(0, center - half_width), min(max(0, width), center + half_width + 1)


def _move_handle_hit(mouse_col: object, width: int) -> bool:
    if not isinstance(mouse_col, int):
        return False
    start, end = _move_handle_bounds(width)
    return start <= mouse_col < end


def _mouse_activates(mouse_state: int) -> bool:
    return bool(mouse_state & (
        (getattr(curses, "BUTTON1_PRESSED", 0) or 0)
        | (getattr(curses, "BUTTON1_CLICKED", 0) or 0)
    ))


def _mouse_mask(motion: bool = False) -> tuple[int, int | None]:
    events = [
        getattr(curses, "BUTTON1_CLICKED", 0),
        getattr(curses, "BUTTON1_PRESSED", 0),
        getattr(curses, "BUTTON1_RELEASED", 0),
        getattr(curses, "BUTTON3_PRESSED", 0),
        getattr(curses, "BUTTON4_PRESSED", 0),
        getattr(curses, "BUTTON5_PRESSED", 0),
        getattr(curses, "REPORT_MOUSE_POSITION", 0),
    ]

    def set_motion_mode() -> None:
        try:
            import sys

            os.write(sys.stdout.fileno(), b"\033[?1003h" if motion else b"\033[?1003l")
        except Exception as error:
            diagnostics.error(error, handling="ignore", operation="mouse_motion_mode")

    if not motion:
        set_motion_mode()
    mask = 0
    for event in events:
        if isinstance(event, int):
            mask |= event
    supported: int | None = None
    try:
        result = curses.mousemask(mask)
        if isinstance(result, tuple) and result and isinstance(result[0], int):
            supported = result[0]
        elif isinstance(result, int):
            supported = result
    except curses.error as error:
        diagnostics.error(error, handling="ignore", operation="mouse_mask")
    try:
        # ncurses otherwise holds reports for mouseinterval and drops the older
        # of two clicks that share a batch, and delays every click by ~166ms.
        curses.mouseinterval(0)
    except (AttributeError, curses.error) as error:
        diagnostics.error(error, handling="ignore", operation="mouse_interval")
    if motion:
        set_motion_mode()
    return mask, supported


def _mouse_cleanup() -> None:
    try:
        import sys

        os.write(sys.stdout.fileno(), b"\033[?1003l")
    except Exception as error:
        diagnostics.error(error, handling="ignore", operation="mouse_cleanup")


def _back_label(selected: bool = False) -> str:
    if selected:
        return f"{_icons()['selected']} back"
    return "< back" if _ascii() else "‹ back"


def _button_text(label: str) -> str:
    # One cell of padding each side turns the label into a pill on the title bar.
    return f" {label} "


def _draw_button(
    stdscr: curses.window, col: int, label: str, dimmed: bool,
    selected: bool = False, style: str = "button",
) -> None:
    text = _button_text(label)
    attr = (_color("active") | curses.A_REVERSE) if selected and not dimmed else (_color(style) or curses.A_REVERSE)
    stdscr.addnstr(0, col, text, _cell_width(text), _fade(attr) if dimmed else attr)


def _draw_title_actions(
    stdscr: curses.window, width: int, left: str, attr: int, dimmed: bool, label: str, selected: bool, find: bool,
    clip: Callable[[str, int], str] | None = None,
) -> int | None:
    """Draw the title text with right-aligned buttons; returns the primary button's column."""
    action_col = width - _cell_width(_button_text(label))
    find_bounds = _find_bounds(width, action_col) if find else None
    main_width = find_bounds[0] if find_bounds else max(0, action_col)
    title_attr = _fade(attr) if dimmed else attr
    title = (clip or _truncate_cells)(left, main_width)
    stdscr.addnstr(0, 0, title + " " * max(0, width - _cell_width(title)), width, title_attr)
    if action_col <= 0:
        return None
    if find_bounds:
        _draw_button(stdscr, find_bounds[0], "Find", dimmed, style="button_secondary")
    _draw_button(stdscr, action_col, label, dimmed, selected)
    return action_col


def _draw_back_title(
    stdscr: curses.window,
    width: int,
    left: str,
    attr: int,
    dimmed: bool,
    selected: bool = False,
) -> int | None:
    return _draw_title_actions(stdscr, width, left, attr, dimmed, _back_label(selected), selected, find=False)


def _find_bounds(width: int, add_col: int | None) -> tuple[int, int] | None:
    if add_col is None:
        return None
    end = add_col - 1
    start = end - _cell_width(_button_text("Find"))
    if start < 12 or add_col >= width:
        return None
    return start, end


def _draw_title(
    stdscr: curses.window,
    w: int,
    entries: list[Entry],
    filter_text: str,
    dimmed: bool = False,
    adding: bool = False,
    add_button_selected: bool = False,
    creation_host: str | None = None,
) -> tuple[int, int | None]:
    width = max(1, w)
    brand = " letee"
    if adding:
        section = "Add session"
        if creation_host is not None:
            section += f"{_SEPARATOR[_ascii()]}{'localhost' if creation_host == '' else creation_host}"
        left = f"{brand} / {section}"
    else:
        left = f" {_COLLAPSE[_ascii()]}{brand}"
    attr = _color("title") or (curses.A_BOLD | curses.A_REVERSE)
    if not adding:
        label = f"{_icons()['selected'] if add_button_selected else _icons()['create']} add"
        # Plain slicing keeps the collapse control visible when the brand no longer fits.
        add_col = _draw_title_actions(
            stdscr, width, left, attr, dimmed, label, add_button_selected, find=True,
            clip=lambda text, room: text[:room],
        )
    else:
        add_col = _draw_back_title(stdscr, width, left, attr, dimmed, add_button_selected)
    stdscr.redrawln(0, 1)
    return (min(width - 1, len(left)), add_col)


def _draw_text_field(
    stdscr: curses.window, row: int, w: int, text: str, dimmed: bool, placeholder: str = "", label: str = "Name",
) -> tuple[int, int]:
    """The one input style: a muted label, then the typed text tail-clipped so the cursor stays visible."""
    prefix = f" {label}: "
    room = max(0, w - _cell_width(prefix) - 1)
    visible = text[-room:] if room else ""
    label_attr = _color("hints") or curses.A_DIM
    stdscr.addnstr(row, 0, prefix.ljust(w), w, _fade(label_attr) if dimmed else label_attr)
    column = _cell_width(prefix)
    if visible:
        stdscr.addnstr(row, column, visible, room, _fade(curses.A_BOLD) if dimmed else curses.A_BOLD)
    elif placeholder and room:
        stdscr.addnstr(row, column, _truncate_cells(placeholder, room), room, _fade(label_attr) if dimmed else label_attr)
    return row, min(w - 1, column + _cell_width(visible))


def _draw_name_input(stdscr: curses.window, w: int, filter_text: str, dimmed: bool) -> tuple[int, int]:
    return _draw_text_field(stdscr, 1, w, filter_text, dimmed, placeholder="search or new name")


def _truncate(text: str, width: int) -> str:
    return tui.truncate(text, width, ascii=_ascii())


_cell_width = tui.cell_width
_format_duration = tui.format_duration


def _truncate_cells(text: str, width: int) -> str:
    return tui.truncate_cells(text, width, ascii=_ascii())


def _entry_lines(
    entry: Entry,
    selected: bool,
    bell_targets: set[Target],
    current_target: Target | None,
    width: int,
    now: datetime | None = None,
    agent_alerts: set[tuple[PaneTarget, str]] | None = None,
    spinner_frame: str | None = None,
    agent_ordering: Literal["priority", "session"] = "priority",
) -> list[str]:
    icon = _icons()
    pointer = icon["selected"] if selected else " "
    if entry.kind == "section":
        rule = "-" if _ascii() else "─"
        if len(entry.label) + 1 >= width:
            return [_truncate(entry.label + " ", width)]
        return [entry.label + " " + rule * (width - len(entry.label) - 1)]
    if entry.kind in ("create", "add_host"):
        return [_truncate_cells(f"{pointer} {icon['create']} {entry.label}", width)]
    if entry.kind == "host_unavailable":
        label = entry.label.replace("…", "...") if _ascii() else entry.label
        return [_truncate_cells(f"{pointer} {icon['unavailable']} {label}", width)]
    if entry.kind == "location":
        location_icon = icon["local"] if entry.host == "" else icon["remote"]
        return [_truncate_cells(f"{pointer} {location_icon} {entry.label}", width)]
    if entry.kind == "order":
        pointer = icon["selected"] if selected else (" " if _ascii() else "⇅")
        return [_truncate_cells(f"{pointer}{_ORDER_GAP}{_ORDER_WORDS['priority']}{_ORDER_GAP}{_ORDER_WORDS['session']}", width), ""]
    if entry.kind == "agent":
        return list(_agent_row_parts(entry, pointer if selected else None, width, now, agent_alerts, spinner_frame))
    if entry.kind == "session":
        kind = "unavailable" if entry.unavailable_favorite else ("remote" if entry.target and entry.target.kind == "ssh" else "local")
        bell = f" {icon['alert']}" if _alerted(entry, bell_targets, current_target, agent_alerts) else ""
        if entry.tracked:
            # Rows past slot 9 get a blank gutter so names line up with badged rows.
            prefix = "" if entry.shortcut_slot is not None else f"{pointer}   "
            tag = _host_tag(entry)
            room = width - _cell_width(prefix) - _cell_width(bell)
            # The name wins over the host tag when the sidebar is too narrow for both.
            if tag and room - _cell_width(tag) - 1 < min(6, _cell_width(entry.label)):
                tag = ""
            label = _truncate_cells(entry.label, max(0, room - (_cell_width(tag) + 1 if tag else 0)))
            first = prefix + label + bell
            if tag:
                first += " " * max(1, width - _cell_width(first) - _cell_width(tag)) + tag
            if not entry.unavailable_favorite:
                return [first]
            status = (entry.status or "unavailable").replace("…", "...") if _ascii() else (entry.status or "unavailable")
            branch = "`-" if _ascii() else "└─"
            return [first, _truncate_cells(f"  {branch} {status}", width)]
        prefix = f"{pointer} {icon[kind]} "
        first = prefix + _truncate_cells(entry.label, max(0, width - _cell_width(prefix) - _cell_width(bell))) + bell
        return [first]
    if entry.kind == "hint":
        return [_truncate_cells(f"    {entry.label}", width)]
    if entry.kind == "empty":
        return [_truncate_cells(f"    {entry.label}", width)]
    label = entry.label.replace("…", "...") if _ascii() else entry.label
    return [_truncate(f"  {icon['unavailable']} {label}", width)]


def _status_attr(status: str) -> int:
    return tui.status_attr(status, color_lookup=_color)


def _entry_attr(entry: Entry, active: bool, dimmed: bool = False, *, move_source: bool = False, move_target: bool = False) -> int:
    if move_source:
        return (_color("move") or curses.A_REVERSE) | curses.A_DIM
    if move_target:
        return _color("move") or curses.A_REVERSE
    if active:
        attr = _color("active") or curses.A_REVERSE
    elif entry.kind == "order":
        attr = _color("section") or curses.A_BOLD
    elif entry.kind == "section":
        attr = _color("section") or curses.A_BOLD
    elif entry.kind in ("create", "add_host"):
        attr = (_color("create") or 0) | curses.A_BOLD
    elif entry.unavailable_favorite:
        attr = _color("unavailable") or curses.A_DIM
    elif entry.kind == "session":
        attr = _color("local")
    elif entry.kind == "location":
        attr = _color("local" if entry.host == "" else "remote") or curses.A_BOLD
    elif entry.kind == "agent":
        attr = 0
    elif entry.kind in ("hint", "empty"):
        attr = _color("hints") or curses.A_DIM
    elif entry.kind in ("unavailable", "host_unavailable"):
        attr = _color("unavailable") or curses.A_DIM
    else:
        attr = 0
    return _fade(attr) if dimmed else attr


def _draw_entries(
    stdscr: curses.window,
    entries: list[Entry],
    selected: int,
    h: int,
    w: int,
    bell_targets: set[Target],
    current_target: Target | None,
    dimmed: bool = False,
    top: int = 1,
    scroll_offset: int | None = None,
    active_agent_id: str | None = None,
    now: datetime | None = None,
    agent_alerts: set[tuple[PaneTarget, str]] | None = None,
    spinner_frame: str | None = None,
    agent_ordering: Literal["priority", "session"] = "priority",
    move_source_entry: int | None = None,
    move_target_entry: int | None = None,
    selection_pointer_visible: bool = True,
    pane_active: bool = True,
) -> None:
    start, end = _viewport(entries, selected, h - top + 1, scroll_offset, move_target_entry)
    row = top
    if start:
        attr = _color("hints") or curses.A_DIM
        stdscr.addnstr(row, 0, _MORE["up"][_ascii()], w - 1, _fade(attr) if dimmed else attr)
        row += 1
    for idx in range(start, end):
        if row >= h - 1:
            break
        entry = entries[idx]
        selected_entry = idx == selected
        active_entry = entry.target is not None and entry.target == current_target and entry.kind != "agent"
        active_agent = entry.kind == "agent" and entry.agent_id == active_agent_id
        handle_start, handle_end = _move_handle_bounds(w)
        entry_width = (
            max(0, handle_start - 4 if entry.shortcut_slot is not None else handle_start)
            if entry.tracked else w
        )
        cursor_visible = selected_entry and not dimmed and selection_pointer_visible and pane_active
        lines = _entry_lines(
            entry, cursor_visible, bell_targets, current_target, entry_width,
            now, agent_alerts, spinner_frame, agent_ordering,
        )
        # ponytail: cursor position indicated by pointer char, not color; only active pane agent gets orange
        is_move_source = move_source_entry is not None and idx == move_source_entry
        is_move_target = move_target_entry is not None and idx == move_target_entry
        if is_move_target:
            rule = "-" if _ascii() else "─"
            prompt = "Click to place "
            destination_line = (prompt + rule * max(0, w - len(prompt)))[:w]
            place_after = move_source_entry is not None and move_source_entry < idx
            lines = [lines[0], destination_line] if place_after else [destination_line, lines[0]]
        # The row carrying the entry itself; a drop prompt may be drawn above it.
        entry_line = 1 if is_move_target and not place_after else 0
        if diagnostics.get_diagnostics().enabled:
            diagnostics.log("sidebar_entry_draw", **_trace_entry(entry, idx), status=entry.status,
                            row=row, row_count=len(lines), viewport_top=top, viewport_bottom=h - 1,
                            dimmed=dimmed, compact=False)
        base_attr = _entry_attr(entry, active_entry or active_agent, dimmed, move_source=is_move_source, move_target=is_move_target)
        slot_badge = ""
        slot_width = 0
        ico = _icons()
        pointed = selected_entry and not dimmed and selection_pointer_visible and pane_active
        if entry.tracked and entry.shortcut_slot is not None:
            slot_width = 4
        alerted = _alerted(entry, bell_targets, current_target, agent_alerts)
        for line_number, line in enumerate(lines):
            if row >= h - 1:
                break
            attr = _fade(base_attr) if line_number and not (active_entry or active_agent or is_move_target) else base_attr
            if line_number == entry_line and slot_width:
                slot_badge = f"{ico['selected'] if pointed else ' '}{entry.shortcut_slot} "
                slot_attr = (
                    _color("slot_active") if active_entry
                    else (_color("create") | curses.A_BOLD) if pointed
                    else _color("slot")
                ) or curses.A_BOLD
                stdscr.addnstr(row, 0, slot_badge, w, _fade(slot_attr) if dimmed else slot_attr)
                stdscr.addnstr(row, 3, " " + line, max(0, handle_start - 3), attr)
            else:
                stdscr.addnstr(row, 0, line, w, attr)
                if entry.kind == "agent" and line_number == 0 and entry.status:
                    status_attr = _status_attr(entry.status)
                    semantic_attr = _fade(status_attr) if dimmed else status_attr
                    icon_attr = semantic_attr
                    stdscr.addnstr(row, 0, line[0], min(1, w), icon_attr)
                    # Search after the separator so a window named like a status is not recolored.
                    separator = _SEPARATOR[_ascii()]
                    column = line.find(f"{separator}{entry.status}")
                    if column >= 0:
                        column = _cell_width(line[:column]) + len(separator)
                        stdscr.addnstr(row, column, entry.status, max(0, w - column), semantic_attr)
            if line_number == entry_line:
                # Recolor the trailing host tag and alert mark drawn as part of the row.
                line_col = 4 if slot_width else 0
                # Unavailable rows keep their warning color for the whole row.
                tag = _host_tag(entry) if entry.tracked and not entry.unavailable_favorite else ""
                accents = [(tag, _color("remote") or curses.A_BOLD)]
                if entry.kind == "agent":
                    accents = []
                if alerted:
                    accents.append((f" {ico['alert']}", (_color("danger") or 0) | curses.A_BOLD))
                for text, accent_attr in accents:
                    column = line.rfind(text) if text else -1
                    if column >= 0:
                        stdscr.addnstr(
                            row, line_col + _cell_width(line[:column]), text, max(0, w - line_col - column),
                            _fade(accent_attr) if dimmed else accent_attr,
                        )
            if entry.tracked and move_source_entry is None and line_number == int(is_move_target):
                handle = "=" if _ascii() else "↕"
                handle_col = max(0, w - 2)
                handle_text = (
                    " " * max(0, handle_col - handle_start)
                    + handle
                    + " " * max(0, handle_end - handle_col - 1)
                )
                # Only the selected row gets a solid handle; the rest stay quiet but clickable.
                handle_attr = (
                    (_color("move") or 0) | curses.A_BOLD | curses.A_REVERSE if pointed
                    else _color("hints") or curses.A_DIM
                )
                stdscr.addnstr(
                    row, handle_start, handle_text, handle_end - handle_start,
                    _fade(handle_attr) if dimmed else handle_attr,
                )
            if entry.kind == "order" and line_number == 0:
                active_word = _ORDER_WORDS[agent_ordering]
                active_attr = _color("active") or curses.A_REVERSE
                column = line.find(active_word)
                if column >= 0:
                    stdscr.addnstr(
                        row,
                        column,
                        active_word,
                        max(0, w - column),
                        _fade(active_attr) if dimmed else active_attr,
                    )
            row += 1
    if end < len(entries) and row < h - 1:
        attr = _color("hints") or curses.A_DIM
        stdscr.addnstr(h - 2, 0, _MORE["down"][_ascii()], w - 1, _fade(attr) if dimmed else attr)


def _footer_hints(
    entry: Entry | None, name_input: bool, adding: bool, keys: dict[str, str], *, moving: bool,
) -> list[tuple[str, str]]:
    """Key hints for the focused row; `entry` is None when nothing actionable is selected."""
    enter = "Enter" if _ascii() else "↵"
    if moving:
        return [("click", "place"), ("Esc", "cancel")]
    if name_input:
        return [(enter, "open/create"), ("Esc", "back")]
    if adding:
        hints = [(enter, "select"), ("Esc", "back")]
        if entry is not None and entry.kind in ("location", "host_unavailable") and entry.host:
            hints.insert(1, (keys["remove"], "remove host"))
        return hints
    resize = (f"{keys['resize_inc']}/{keys['resize_dec']}", "resize")
    if entry is None or entry.kind not in ("session", "agent", "order"):
        return [(enter, "add")]
    if entry.kind == "order":
        return [("Left/Right" if _ascii() else "←/→", "order"), resize]
    if entry.kind == "agent":
        return [(enter, "jump"), (keys["kill"], "kill"), resize]
    hints = [(enter, "open"), (keys["rename"], "rename")]
    if entry.tracked:
        hints.append((keys["remove"], "remove"))
    return hints + [(keys["kill"], "kill")]


def _draw_footer(stdscr: curses.window, h: int, w: int, hints: list[tuple[str, str]], dimmed: bool = False) -> int:
    """Draw one bar of key hints, dropping trailing hints that do not fit."""
    row = h - 1
    width = max(1, w - 1)  # ncurses rejects writing the bottom-right cell.
    bar_attr = _color("footer") or (curses.A_BOLD | curses.A_REVERSE)
    key_attr = _color("title") or (curses.A_BOLD | curses.A_REVERSE)
    bar_attr, key_attr = (_fade(bar_attr), _fade(key_attr)) if dimmed else (bar_attr, key_attr)
    stdscr.addnstr(row, 0, " " * width, width, bar_attr)
    stdscr.chgat(row, w - 1, 1, bar_attr)
    column = 0
    for key, label in hints:
        needed = _cell_width(key) + 1 + _cell_width(label) + (2 if column else 1)
        if column + needed > width:
            break
        column += 2 if column else 1
        # Pairs like "[/]" draw the slash as label text so both keys read separately.
        for index, part in enumerate(key.split("/") if len(key) > 1 else [key]):
            if index:
                stdscr.addnstr(row, column, "/", width - column, bar_attr)
                column += 1
            stdscr.addnstr(row, column, part, width - column, key_attr)
            column += _cell_width(part)
        column += 1
        stdscr.addnstr(row, column, label, width - column, bar_attr)
        column += _cell_width(label)
    return 1


def _draw_name(stdscr: curses.window, state: SidebarState, dimmed: bool = False) -> int | None:
    """Draw the single-field input screen used by rename and add host."""
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    width = max(1, w)
    attr = _color("title") or (curses.A_BOLD | curses.A_REVERSE)
    ascii_mode = _ascii()
    if state.add_view == "host":
        title, label, placeholder, rule, action = " letee / Add host", "Host", "user@host or alias", HOST_RULE, "add"
    else:
        # Same layout as add-search: the host lives in the title and the field sits on row 1.
        host = "localhost" if state.creation_host == "" else (state.creation_host or "")
        title = f" letee / Rename{_SEPARATOR[ascii_mode]}{host}" if host else " letee / Rename"
        label, placeholder, rule, action = "Name", "session-name", NAME_RULE, "rename"
    back_col = _draw_back_title(stdscr, width, title, attr, dimmed)
    cursor = _draw_text_field(stdscr, 1, width, state.creation_text, dimmed, placeholder=placeholder, label=label)
    if h > 3:
        message = f" {_icons()['unavailable']} {state.status}" if state.status else f" {rule}"
        message_attr = (_color("danger") or curses.A_BOLD) if state.status else (_color("hints") or curses.A_DIM)
        stdscr.addnstr(2, 0, _truncate_cells(message, width), width, _fade(message_attr) if dimmed else message_attr)
    _draw_footer(stdscr, h, width, [("Enter" if ascii_mode else "↵", action), ("Esc", "back")], dimmed)
    stdscr.move(*cursor)
    _refresh_screen(stdscr)
    return back_col


def _compact_layout(height: int, agent_percentage: int, session_entries: list[Entry]) -> tuple[int, int, int]:
    available = max(0, height - 2)
    # As in `_agent_layout`, the percentage is the agents' minimum share and rows sessions leave blank go to agents.
    unused = available - sum(entry.kind == "session" for entry in session_entries)
    agent_rows = min(max(0, available - 1), max(1, round(available * agent_percentage / 100), unused))
    return 1, height - agent_rows - 1, height


def _compact_rows(
    entries: list[Entry], kind: str, selected: int, scroll_offset: int | None,
    top: int, bottom: int,
) -> list[tuple[int, int]]:
    indices = [index for index, entry in enumerate(entries) if entry.kind == kind]
    capacity = max(0, bottom - top)
    maximum = max(0, len(indices) - capacity)
    if scroll_offset is None:
        position = indices.index(selected) if selected in indices else 0
        start = min(maximum, max(0, position - capacity + 1))
    else:
        start = min(maximum, max(0, scroll_offset))
    return [(index, top + row) for row, index in enumerate(indices[start:start + capacity])]


def _compact_line(
    entry: Entry, number: int | None, alerted: bool, spinner_frame: str | None, pointer: str | None = None,
) -> str:
    """Five columns: a session's number, or an agent's status icon and its session's number.

    Like the expanded rows, the selection pointer takes a session's gutter or an agent's icon.
    """
    mark = "!" if alerted else " "
    if entry.kind == "session":
        return (pointer or " ") + str(number)[:3].ljust(3) + mark
    status = entry.status or "unknown"
    indicator = pointer or (spinner_frame if status == "working" and spinner_frame else _status_icon(status, time.monotonic()))
    # Agents of sessions outside the strip fall back to the first two cells of their name.
    tag = str(number)[:2] if number is not None else ""
    if number is None:
        for char in entry.label:
            if _cell_width(tag + char) > 2:
                break
            tag += char
    return indicator + " " + tag + " " * (2 - _cell_width(tag)) + mark


def _draw_compact(
    stdscr: curses.window, entries: list[Entry], agents: list[Entry], selected: int,
    agent_selected: int, scroll_offset: int | None, agent_scroll_offset: int | None,
    agent_percentage: int, bell_targets: set[Target], current_target: Target | None,
    active_agent_id: str | None, active_agent_pane: PaneTarget | None,
    agent_alerts: set[tuple[PaneTarget, str]],
    spinner_frame: str | None,
    dimmed: bool = False,
    focused_region: str = "sessions",
    pane_active: bool = True,
) -> tuple[int, int | None]:
    height, width = stdscr.getmaxyx()
    top, separator, bottom = _compact_layout(height, agent_percentage, entries)
    def write_row(row: int, line: str, attr: int) -> None:
        try:
            stdscr.addnstr(row, 0, line, len(line), attr)
        except curses.error as error:
            # ncurses reports an error after writing the bottom-right cell.
            diagnostics.error(error, handling="ignore" if row == height - 1 else "reraise", operation="compact_write_row", row=row)
            if row != height - 1:
                raise

    header = "  >> " if _ascii() else "  »  "
    title_attr = _color("title") or (curses.A_BOLD | curses.A_REVERSE)
    write_row(0, header[:width].ljust(width), _fade(title_attr) if dimmed else title_attr)
    if 0 < separator < height:
        write_row(separator, ("-" if _ascii() else "─") * width, _color("section") or curses.A_BOLD)
    session_numbers: dict[Target | None, int] = {}
    for section, kind, selection, offset, start, end in (
        (entries, "session", selected, scroll_offset, top, separator),
        (agents, "agent", agent_selected, agent_scroll_offset, separator + 1, bottom),
    ):
        numbers = {index: number for number, index in enumerate((i for i, entry in enumerate(section) if entry.kind == kind), 1)}
        if kind == "session":
            session_numbers = {section[index].target: number for index, number in numbers.items()}
        # As in the expanded view, the unfocused section fades and only the focused one shows a pointer.
        faded = dimmed or focused_region != kind + "s"
        for index, row in _compact_rows(section, kind, selection, offset, start, end):
            entry = section[index]
            active = entry.target == current_target if kind == "session" else (
                entry.pane_target == active_agent_pane and entry.agent_id == active_agent_id
            )
            attr = _entry_attr(entry, active, faded)
            number = numbers[index] if kind == "session" else session_numbers.get(entry.target)
            alerted = _alerted(entry, bell_targets, current_target, agent_alerts)
            pointed = index == selection and not faded and pane_active
            line = _compact_line(entry, number, alerted, spinner_frame, _icons()["selected"] if pointed else None)
            if diagnostics.get_diagnostics().enabled:
                diagnostics.log("sidebar_entry_draw", **_trace_entry(entry, index), status=entry.status,
                                row=row, row_count=1, viewport_top=start, viewport_bottom=end,
                                compact=True)
            write_row(row, line, attr)
            if kind == "agent":
                status_attr = _status_attr(entry.status or "unknown")
                stdscr.chgat(row, 0, 1, _fade(status_attr) if faded else status_attr)
                if not active:
                    # The session tag is location detail, muted like the expanded row's second line.
                    hint_attr = _color("hints") or curses.A_DIM
                    stdscr.chgat(row, 2, 2, _fade(hint_attr) if faded else hint_attr)
            elif pointed:
                stdscr.chgat(row, 0, 1, (_color("create") or 0) | curses.A_BOLD)
            if alerted and row != height - 1:
                alert_attr = (_color("danger") or 0) | curses.A_BOLD
                stdscr.chgat(row, _cell_width(line) - 1, 1, _fade(alert_attr) if faded else alert_attr)
    _refresh_screen(stdscr)
    return 0, None


def _draw(
    stdscr: curses.window,
    entries: list[Entry],
    selected: int,
    status: str,
    filter_text: str,
    name_input: bool = False,
    bell_targets: set[Target] | None = None,
    current_target: Target | None = None,
    dimmed: bool = False,
    creation_host: str | None = None,
    adding: bool = False,
    scroll_offset: int | None = None,
    agent_entries: list[Entry] | None = None,
    agent_selected: int = 0,
    focused_region: str = "sessions",
    agent_percentage: int = DEFAULT_AGENT_PANEL_PERCENTAGE,
    active_agent_id: str | None = None,
    now: datetime | None = None,
    agent_alerts: set[tuple[PaneTarget, str]] | None = None,
    spinner_frame: str | None = None,
    agent_ordering: Literal["priority", "session"] = "priority",
    add_button_selected: bool = False,
    move_source_entry: int | None = None,
    move_target_entry: int | None = None,
    pane_active: bool = True,
    status_region: str = "sessions",
    agent_scroll_offset: int | None = None,
    compact: bool = False,
    active_agent_pane: PaneTarget | None = None,
    sidebar_keys: dict[str, str] | None = None,
) -> tuple[int, int | None]:
    stdscr.erase()
    if compact:
        return _draw_compact(
            stdscr, entries, agent_entries or [], selected, agent_selected,
            scroll_offset, agent_scroll_offset, agent_percentage, bell_targets or set(),
            current_target, active_agent_id, active_agent_pane, agent_alerts or set(), spinner_frame,
            dimmed, focused_region, pane_active,
        )
    h, w = stdscr.getmaxyx()
    cursor, add_col = _draw_title(
        stdscr, w, entries, filter_text, dimmed, adding,
        add_button_selected and pane_active, creation_host,
    )
    if name_input:
        cursor = _draw_name_input(stdscr, w, filter_text, dimmed)
    message_row = 2 if name_input else 1
    message_attr = _color("hints") or curses.A_DIM
    status = status.replace("\r", " ").replace("\n", " ")
    if status_region == "agents" and status:
        message_attr = (_color("danger") or 0) | curses.A_BOLD
        message = _truncate_cells(f"{_icons()['unavailable']} {status}", max(1, w))
    else:
        message = _truncate_cells(status, max(1, w))
    if status_region != "agents":
        stdscr.addnstr(
            message_row, 0, message, max(1, w),
            _fade(message_attr) if dimmed else message_attr,
        )
    has_real_agents = any(entry.kind == "agent" for entry in agent_entries or ())
    if focused_region == "agents":
        # The order toggle is hidden while there is nothing to order.
        focused_entry = agent_entries[agent_selected] if has_real_agents and agent_selected < len(agent_entries) else None
    else:
        focused_entry = entries[selected] if entries and selected < len(entries) and not add_button_selected else None
    footer_height = _draw_footer(
        stdscr, h, w,
        _footer_hints(
            focused_entry, name_input, adding, sidebar_keys or DEFAULT_SIDEBAR_KEYBINDINGS,
            moving=move_source_entry is not None,
        ),
        dimmed,
    )
    if agent_entries is None:
        _draw_entries(
            stdscr, entries, selected, h - footer_height + 1, w, bell_targets or set(), current_target,
            dimmed, 3 if name_input else 2, scroll_offset,
            move_source_entry=move_source_entry, move_target_entry=move_target_entry,
            selection_pointer_visible=not add_button_selected,
            pane_active=pane_active,
        )
        if name_input:
            stdscr.move(*cursor)
        _refresh_screen(stdscr)
        return footer_height, add_col
    agents = agent_entries
    footer_top, session_top, minimum_agent_rows, separator = _agent_layout(
        h, footer_height, agents, agent_percentage, name_input, entries
    )
    if _list_too_short(footer_top, session_top, minimum_agent_rows):
        stdscr.addnstr(session_top, 0, " Terminal too short; resize window", max(0, w - 1), _color("hints") or curses.A_DIM)
        _refresh_screen(stdscr)
        return footer_height, add_col
    _draw_entries(
        stdscr, entries, selected, separator + 1, w, bell_targets or set(), current_target,
        dimmed or focused_region != "sessions", session_top, scroll_offset,
        move_source_entry=move_source_entry, move_target_entry=move_target_entry,
        selection_pointer_visible=not add_button_selected,
        pane_active=pane_active,
    )
    rule = "-" if _ascii() else "─"
    label = "AGENTS "
    section_attr = _color("section") or curses.A_BOLD
    stdscr.addnstr(separator, 0, label + rule * max(0, w - len(label)), w, section_attr)
    if status_region == "agents" and status and w > len(label):
        # Agent errors sit on the rule so they never cover part of an agent row.
        notice = _truncate_cells(message, max(0, w - len(label) - 1))
        stdscr.addnstr(separator, len(label), notice + " ", max(0, w - len(label)), _fade(message_attr) if dimmed else message_attr)
    if has_real_agents:
        _draw_entries(
            stdscr, agents, agent_selected, footer_top + 1, w, set(), None,
            dimmed or focused_region != "agents", top=separator + 1,
            active_agent_id=active_agent_id, now=now, agent_alerts=agent_alerts,
            spinner_frame=spinner_frame, agent_ordering=agent_ordering,
            scroll_offset=agent_scroll_offset, pane_active=pane_active,
        )
    else:
        # Discovery depends on the plugin, so point at it rather than listing agent names.
        _draw_entries(
            stdscr, _EMPTY_AGENTS, 0, footer_top + 1, w, set(), None,
            dimmed or focused_region != "agents", top=separator + 1,
        )
    if name_input:
        stdscr.move(*cursor)
    _refresh_screen(stdscr)
    return footer_height, add_col


def run(stdscr: curses.window) -> None:
    debug = diagnostics.get_diagnostics(server=cockpit.tmux.SERVER)
    _init_colors()
    curses.curs_set(0)
    mouse_mask_result = _mouse_mask()
    mouse_snapshot = _mouse_diagnostics(mouse_mask_result) if debug.enabled else None
    status_timeout = load_status_timeout()
    agent_panel_resize_step = load_agent_panel_resize_step()
    sidebar_keys = load_sidebar_keybindings()
    initial_target = _current_target()
    tracking_revision = config.sessions_revision()
    state = SidebarState(favorites=list(config.load_sessions()), selected_target=initial_target)
    hosts_watcher = _HostsWatcher()
    poller = AsyncStatusPoller(DiscoveryPoller(hosts_watcher.hosts), initial_target)
    actions = EffectRunner()
    if debug.enabled:
        tmux_version: str | None
        try:
            tmux_version = cockpit.tmux.out("-V", check=False) or None
        except (OSError, SystemExit, subprocess.SubprocessError) as error:
            diagnostics.error(error, operation="tmux_version")
            tmux_version = None
        requested_mask = mouse_mask_result[0] if isinstance(mouse_mask_result, tuple) else None
        supported_mask = mouse_mask_result[1] if isinstance(mouse_mask_result, tuple) else None
        height, width = stdscr.getmaxyx()
        debug.emit(
            "sidebar_startup",
            letee_version=__version__,
            python_version=platform.python_version(),
            ncurses_version=str(
                getattr(curses, "ncurses_version", getattr(curses, "version", "unknown"))
            ),
            tmux_version=tmux_version,
            term=os.environ.get("TERM"),
            term_program=os.environ.get("TERM_PROGRAM"),
            term_program_version=os.environ.get("TERM_PROGRAM_VERSION"),
            tmux_pane=os.environ.get("TMUX_PANE"),
            screen_height=height,
            screen_width=width,
            requested_mouse_mask=requested_mask,
            supported_mouse_mask=supported_mask,
            mouse_debug=mouse_snapshot,
            current_target=_trace_target(initial_target),
            pane_active=poller.pane_active,
        )
    entries = _entries(poller.snapshot, state.favorites)
    entry_id: str | None = None
    entry_snapshot_trace: dict[str, object] = {}

    def trace_entries() -> None:
        nonlocal entry_id, entry_snapshot_trace
        if not debug.enabled:
            return
        entry_id = debug.new_id("entry")
        trace = getattr(poller, "snapshot_trace", {})
        entry_snapshot_trace = dict(trace) if isinstance(trace, dict) else {}
        debug.emit(
            "entries_built", **entry_snapshot_trace, entry_id=entry_id,
            session_count=sum(entry.kind == "session" for entry in entries),
            agent_count=sum(entry.kind == "agent" for entry in agent_entries),
            sessions=[{**_trace_entry(entry, index), "status": entry.status}
                      for index, entry in enumerate(entries)],
            agents=[{**_trace_entry(entry, index), "status": entry.status}
                    for index, entry in enumerate(agent_entries)],
        )

    _update_agent_alerts(
        state, poller.snapshot, state.selected_target, hidden_agents=state.hidden_agents
    )
    agent_entries = [Entry("", "order")] + _agent_entries(
        poller.snapshot,
        state.favorites,
        state.agent_ordering,
        state.agent_alerts,
        transition_at=state.agent_transition_at,
        hidden_agents=state.hidden_agents,
    )
    _reset_selection(state, entries)
    trace_entries()
    cockpit_bell_target: Target | None = None
    active_agent_id: str | None = None
    unavailable_target_shown: Target | None = None
    restoration_retry = RestorationRetry()
    reconciler = SessionReconciler()
    saver = resurrect.SessionSaver() if config.load_session_restore() else None
    awaiting_navigation_sample = False
    pending_navigation: tuple[Target, str | None, PaneTarget | None] | None = None
    rendered: tuple[object, ...] | None = None
    compact = cockpit.sidebar_compact()
    notified_status: tuple[str, float | None] | None = None
    footer_height = 0
    add_col: int | None = None
    move_scroll_direction = 0
    next_move_scroll: float | None = None
    burst_count = 0
    force_render = False
    layout_dirty = True
    layout_dirty_kind = "state"
    last_event: InputEvent | None = None
    last_event_applied = False
    last_event_outcome = "ignored"
    last_event_marked = False
    failed_mouse: tuple[str | None, int, bool] | None = None
    pending_mouse_click_at = float("-inf")
    last_current_target = initial_target
    last_pane_active = poller.pane_active
    last_focused_region = state.focused_region
    last_heartbeat = float("-inf")
    last_idle_state: tuple[object, ...] | None = None
    last_render_outcome: str | None = None
    last_render_log = float("-inf")
    last_drawn_render_id: str | None = None
    stdscr.timeout(UI_POLL_INTERVAL_MS)

    def view_trace() -> dict[str, object]:
        height, width = stdscr.getmaxyx()
        return {
            "mode": "compact" if compact else state.add_view or "normal",
            "session_count": sum(entry.kind == "session" for entry in entries),
            "agent_count": sum(entry.kind == "agent" for entry in agent_entries),
            "session_statuses": dict(Counter(entry.status or "available" for entry in entries if entry.kind == "session")),
            "agent_statuses": dict(Counter(entry.status or "unknown" for entry in agent_entries if entry.kind == "agent")),
            "status_present": bool(state.status),
            "filter_length": len(state.filter_text),
            "session_scroll_offset": state.scroll_offset,
            "agent_scroll_offset": state.agent_scroll_offset,
            "viewport": {
                "height": height, "width": width, "footer_height": footer_height,
                "session_selected": state.selected_index, "agent_selected": state.agent_selected_index,
                "agent_percentage": state.agent_percentage,
            },
        }

    def trace_input(key: object) -> str | None:
        if key == -1 or not isinstance(key, int) or key is getattr(stdscr, "_letee_test_stop", None):
            return None
        if not debug.enabled:
            return None
        input_id = debug.new_input_id()
        debug.emit(
            "input_received",
            input_id=input_id,
            key_code=key,
            key_name=_key_name(key),
            focused_region=state.focused_region,
            selected_target=_trace_target(state.selected_target),
            current_target=_trace_target(poller.current_target),
            pane_active=poller.pane_active,
        )
        return input_id

    def read_input(timeout_ms: int) -> InputEvent | None:
        stdscr.timeout(timeout_ms)
        try:
            with diagnostics.operation("sidebar_input_read", timeout_ms=timeout_ms):
                key = stdscr.getch()
        except KeyboardInterrupt as error:
            diagnostics.error(error, handling="reraise" if state.add_view is None else "cancel", operation="read_input")
            if state.add_view is None:
                raise
            key = 3
        if key == -1:
            return None
        input_id = trace_input(key)
        if key is getattr(stdscr, "_letee_test_stop", None) or key != curses.KEY_MOUSE:
            return InputEvent(key, input_id)
        try:
            mouse = curses.getmouse()
            if not isinstance(mouse, (tuple, list)) or len(mouse) != 5:
                raise ValueError("invalid mouse event")
            mouse_event = tuple(mouse)
            mouse_error = (
                "invalid_row_or_state"
                if not isinstance(mouse_event[2], int) or not isinstance(mouse_event[4], int)
                else None
            )
        except (curses.error, TypeError, ValueError) as error:
            diagnostics.error(error, handling="ignore", operation="read_mouse", input_id=input_id)
            return InputEvent(key, input_id, mouse_error=type(error).__name__)
        return InputEvent(key, input_id, mouse_event, mouse_error)

    def event_is_wheel(event: InputEvent) -> bool:
        if event.key_code != curses.KEY_MOUSE or event.mouse_error is not None:
            return False
        if event.mouse is None or len(event.mouse) != 5 or not isinstance(event.mouse[4], int):
            return False
        wheel = (
            (getattr(curses, "BUTTON4_PRESSED", 0) or 0)
            | (getattr(curses, "BUTTON5_PRESSED", 0) or 0)
        )
        return bool(event.mouse[4] & wheel)

    def event_burst_safe(event: InputEvent) -> bool:
        key = event.key_code
        if key == curses.KEY_MOUSE:
            if event.mouse_error is not None or event.mouse is None or len(event.mouse) != 5:
                return False
            mouse_state = event.mouse[4]
            if not isinstance(mouse_state, int):
                return False
            wheel = (
                (getattr(curses, "BUTTON4_PRESSED", 0) or 0)
                | (getattr(curses, "BUTTON5_PRESSED", 0) or 0)
            )
            motion = getattr(curses, "REPORT_MOUSE_POSITION", 0) or 0
            buttons = (
                (getattr(curses, "BUTTON1_PRESSED", 0) or 0)
                | (getattr(curses, "BUTTON1_RELEASED", 0) or 0)
                | (getattr(curses, "BUTTON1_CLICKED", 0) or 0)
                | (getattr(curses, "BUTTON3_PRESSED", 0) or 0)
                | wheel
            )
            return bool(mouse_state & wheel) or bool(
                mouse_state & motion
                and (not mouse_state & buttons or state.move_source is not None)
            )
        if key in (curses.KEY_UP, curses.KEY_DOWN, ord(sidebar_keys["navigate_up"]), ord(sidebar_keys["navigate_down"])):
            return True
        if key in (curses.KEY_BACKSPACE, 8, 127):
            return state.add_view in _TEXT_VIEWS
        return isinstance(key, int) and 32 <= key <= 126 and (
            state.add_view in _TEXT_VIEWS
        )

    def trace_processed(
        event: InputEvent,
        applied: bool,
        outcome: str,
    ) -> None:
        if not debug.enabled or event.input_id is None:
            return
        debug.emit(
            "input_processed",
            input_id=event.input_id,
            key_code=event.key_code,
            key_name=_key_name(event.key_code) if isinstance(event.key_code, int) else str(event.key_code),
            applied=applied,
            ignored=not applied,
            outcome=outcome,
        )

    def mark_input(applied: bool, outcome: str) -> None:
        nonlocal last_event_applied, last_event_marked, last_event_outcome
        last_event_applied = applied
        last_event_marked = True
        last_event_outcome = outcome

    def mark_layout_dirty(scroll_only: bool = False) -> None:
        nonlocal layout_dirty, layout_dirty_kind
        if not layout_dirty:
            layout_dirty = True
            layout_dirty_kind = "scroll" if scroll_only else "state"
        elif not scroll_only:
            layout_dirty_kind = "state"

    def remember_mouse_failure(input_id: str | None) -> None:
        nonlocal failed_mouse
        failed_mouse = (input_id, time.monotonic_ns(), poller.pane_active)

    def clear_mouse_failure() -> None:
        nonlocal failed_mouse
        failed_mouse = None

    def trace_mouse_recovery_candidate(
        release_input_id: str | None,
        region_hint: str | None,
        row: object,
        mouse_col: object,
        mouse_state: int,
    ) -> bool:
        nonlocal failed_mouse
        if failed_mouse is None:
            return False
        failure_input_id, failure_at, failure_pane_active = failed_mouse
        failed_mouse = None
        age_ms = (time.monotonic_ns() - failure_at) / 1_000_000
        if age_ms > MOUSE_RECOVERY_WINDOW * 1_000:
            return False
        debug.emit(
            "mouse_recovery_candidate",
            input_id=release_input_id,
            failed_input_id=failure_input_id,
            release_input_id=release_input_id,
            failure_age_ms=age_ms,
            failure_pane_active=failure_pane_active,
            release_pane_active=poller.pane_active,
            region_hint=region_hint,
            release_row=row,
            release_column=mouse_col,
            release_mouse_state=mouse_state,
            release_button_flags=_mouse_button_flags(mouse_state),
        )
        return True

    def trace_transitions(current_target: Target | None) -> None:
        if not debug.enabled:
            return
        nonlocal last_current_target, last_pane_active, last_focused_region
        if current_target != last_current_target:
            debug.emit(
                "current_target_transition",
                previous_target=_trace_target(last_current_target),
                current_target=_trace_target(current_target),
            )
            last_current_target = current_target
        if poller.pane_active != last_pane_active:
            debug.emit(
                "pane_focus_transition",
                previous_active=last_pane_active,
                current_active=poller.pane_active,
            )
            last_pane_active = poller.pane_active
        if state.focused_region != last_focused_region:
            debug.emit(
                "sidebar_focus_transition",
                previous_region=last_focused_region,
                current_region=state.focused_region,
            )
            last_focused_region = state.focused_region

    def trace_mouse_received(
        input_id: str | None,
        raw: tuple[object, ...],
        row: int | None,
        mouse_col: object,
        mouse_state: int | None,
        layout: dict[str, object],
    ) -> None:
        if not debug.enabled:
            return
        debug.emit(
            "mouse_received",
            input_id=input_id,
            raw=list(raw),
            mouse_id=raw[0] if len(raw) > 0 else None,
            column=mouse_col,
            row=row,
            mouse_state=mouse_state,
            decoded_button_flags=(
                _mouse_button_flags(mouse_state) if isinstance(mouse_state, int) else {}
            ),
            layout=layout,
            scroll_offsets={
                "sessions": state.scroll_offset,
                "agents": state.agent_scroll_offset,
            },
            visible_rows={
                "sessions": _visible_entry_trace(
                    entries, state.selected_index, layout["session_height"], 0,
                    layout["session_top"], state.scroll_offset,
                ),
                "agents": _visible_entry_trace(
                    agent_entries, state.agent_selected_index, layout["agent_height"], 0,
                    layout["agent_top"], state.agent_scroll_offset,
                ),
            },
        )

    def trace_mouse_map(
        input_id: str | None,
        region: str,
        row: int,
        mouse_col: object,
        index: int | None,
        entry: Entry | None,
    ) -> None:
        if not debug.enabled:
            return
        debug.emit(
            "mouse_mapped",
            input_id=input_id,
            region=region,
            row=row,
            column=mouse_col,
            entry_index=index,
            entry=_trace_entry(entry, index),
            target=_trace_target(entry.target) if entry else None,
        )

    def trace_mouse_decision(
        input_id: str | None,
        decision: str,
        row: int | None,
        mouse_col: object = None,
        **fields: object,
    ) -> None:
        if not debug.enabled:
            return
        debug.emit(
            "mouse_decision",
            input_id=input_id,
            decision=decision,
            row=row,
            column=mouse_col,
            **fields,
        )

    def show_status(
        message: str, region: Literal["sessions", "agents"] = "sessions"
    ) -> None:
        _set_status(state, message, status_timeout, region)

    def sync_cursor() -> None:
        curses.curs_set(1 if state.add_view in _TEXT_VIEWS else 0)

    def read_prompt(
        prompt: str,
        name_input: bool = False,
        row: int | None = None,
    ) -> InputEvent:
        prompt_event: InputEvent | None = None

        def read_prompt_event() -> object:
            nonlocal prompt_event
            prompt_event = read_input(-1)
            return prompt_event if prompt_event is not None else -1

        if row is None:
            _read_key(stdscr, prompt, name_input, input_reader=read_prompt_event)
        else:
            _read_key(stdscr, prompt, name_input, row, input_reader=read_prompt_event)
        if prompt_event is None:
            return InputEvent(-1)
        if prompt_event.key_code == curses.KEY_MOUSE:
            raw = prompt_event.mouse or ()
            prompt_row = raw[2] if len(raw) > 2 and isinstance(raw[2], int) else None
            mouse_col = raw[1] if len(raw) > 1 else None
            mouse_state = raw[4] if len(raw) > 4 and isinstance(raw[4], int) else None
            debug.emit(
                "mouse_received",
                input_id=prompt_event.input_id,
                raw=list(raw) if raw else None,
                column=mouse_col,
                row=prompt_row,
                mouse_state=mouse_state,
                decoded_button_flags=_mouse_button_flags(mouse_state) if mouse_state is not None else {},
                decode_error=prompt_event.mouse_error,
                layout={"mode": "prompt"},
            )
            trace_mouse_decision(
                prompt_event.input_id,
                "ignored_mouse",
                prompt_row,
                mouse_col,
                reason="prompt_confirmation",
            )
        trace_processed(
            prompt_event,
            prompt_event.key_code == ord("y"),
            "prompt_confirmation",
        )
        return prompt_event

    def queue_effect(effect: Effect, input_id: str | None = None) -> bool:
        if effect.automatic and isinstance(poller.launch_id, str):
            effect = replace(effect, launch_id=poller.launch_id)
        if input_id is None:
            return actions.submit(effect, tuple(state.favorites))
        return actions.submit(effect, tuple(state.favorites), input_id=input_id)

    def dispatch(effect: Effect, input_id: str | None = None) -> bool:
        nonlocal pending_navigation
        if effect.kind == "status":
            _execute(effect, state, poller, status_timeout, input_id)
            return True
        if not queue_effect(effect, input_id):
            if effect.kind == "save_favorites" and effect.previous_favorites is not None:
                _apply_effect(EffectResult(
                    effect, effect.previous_favorites, error="another action is still running",
                ), state, poller, status_timeout)
            show_status("another action is still running")
            return False
        if effect.kind in ("switch", "add_switch", "show_reconnecting") and isinstance(effect.target, Target):
            pending_navigation = (effect.target, None, None)
        elif effect.kind == "switch_pane" and isinstance(effect.target, PaneTarget):
            pending_navigation = (effect.target.target, effect.message or None, effect.target)
        return True

    def cancel_move() -> None:
        nonlocal move_scroll_direction, next_move_scroll
        if state.move_source is not None:
            mark_layout_dirty()
            _mouse_mask(False)
        state.move_source = None
        state.move_target = None
        move_scroll_direction = 0
        next_move_scroll = None

    def rebuild() -> None:
        nonlocal entries, agent_entries
        mark_layout_dirty()
        known_agents = {(agent.pane_target, agent.agent_id) for agent in poller.snapshot.agents}
        state.hidden_agents.intersection_update(known_agents)
        entries = (
            _add_entries(
                state.add_view, state.filter_text, poller.snapshot, state.favorites,
                state.creation_host,
            )
            if state.add_view in ("location", "search")
            else _entries(poller.snapshot, state.favorites)
        )
        agent_entries = [Entry("", "order")] + _agent_entries(
            poller.snapshot,
            state.favorites,
            state.agent_ordering,
            state.agent_alerts,
            transition_at=state.agent_transition_at,
            hidden_agents=state.hidden_agents,
        )
        if state.move_source not in state.favorites or not any(
            entry.tracked and entry.target == state.move_source for entry in entries
        ):
            cancel_move()
        _sync_selection(state, entries)
        _sync_agent_selection(state, agent_entries)
        state.scroll_offset = None
        trace_entries()

    def navigation_context(current_target: Target | None) -> tuple[Target | None, str | None, PaneTarget | None]:
        if pending_navigation is not None:
            return pending_navigation
        if poller.pending_agent is not None:
            pane, agent_id = poller.pending_agent
            return pane.target, agent_id, pane
        pane = next((pane for pane in poller.snapshot.focused_panes if pane.target == current_target), None)
        agent_id = poller.current_agent
        if agent_id is None:
            agent_id = _focused_agent_id(poller.snapshot, current_target, None)
        return current_target, agent_id, pane

    def prefix_action(action: str, current_target: Target | None) -> Effect | None:
        if action == "add":
            _open_add(state, poller.snapshot)
            state.focused_region = "sessions"
            sync_cursor()
            rebuild()
            return None
        if state.add_view is not None:
            _reset_add(state)
            sync_cursor()
            rebuild()
        if action in ("remove", "kill"):
            state.focused_region = "sessions"
            state.add_button_selected = False
            if current_target is None:
                show_status("no active session")
                return None
            index = _select_session_entry(state, entries, current_target)
            if index is None:
                show_status(f"active session is not tracked: {current_target.format()}")
                return None
            entry = entries[index]
            if action == "remove":
                if actions.blocks_favorite_changes:
                    show_status("another action is still changing sessions")
                    return None
                return _transition(state, "remove_session", current_target)
            if entry.target not in poller.snapshot.sessions:
                show_status(f"Session unavailable; press {sidebar_keys['remove']} to remove")
                return None
            if actions.busy:
                show_status("another action is still running")
                return None
            if read_prompt(f"kill {current_target.format()}? y/N", state.add_view == "search").key_code != ord("y"):
                return None
            return _transition(state, "kill", current_target)
        if action in ("previous_session", "next_session"):
            if not state.favorites:
                return None
            target, _, _ = navigation_context(current_target)
            step = 1 if action == "next_session" else -1
            anchor = state.favorites.index(target) if target in state.favorites else (-1 if step == 1 else 0)
            destination = state.favorites[(anchor + step) % len(state.favorites)]
            index = _select_session_entry(state, entries, destination)
            state.scroll_offset = None
            mark_layout_dirty()
            if destination == target:
                return None
            if entries[index].status in RETRYING_STATUSES:
                return Effect("show_reconnecting", destination, message=entries[index].status)
            return _transition(state, "switch", destination)
        if action in ("previous_agent", "next_agent"):
            candidates = [index for index, entry in enumerate(agent_entries) if entry.kind == "agent"]
            if not candidates:
                return None
            _, agent_id, pane = navigation_context(current_target)
            active_index = _active_agent_index(agent_entries, pane, agent_id)
            step = 1 if action == "next_agent" else -1
            anchor = candidates.index(active_index) if active_index in candidates else (-1 if step == 1 else 0)
            index = candidates[(anchor + step) % len(candidates)]
            entry = agent_entries[index]
            state.agent_selected_index = index
            state.selected_agent_key = (entry.pane_target, entry.agent_id)
            state.agent_scroll_offset = None
            return Effect("switch_pane", entry.pane_target, message=entry.agent_id or "")
        state.focused_region = "agents"
        effect = _select_alerted_agent(state, agent_entries)
        if effect is None:
            show_status("no agents need attention", "agents")
        return effect

    def expand_controls() -> None:
        nonlocal compact, rendered
        cockpit.expand_sidebar()
        compact = False
        # Resize curses before drawing a prompt, without consuming queued input.
        pane = os.environ.get("TMUX_PANE")
        if pane:
            size = cockpit.tmux.out("display-message", "-p", "-t", pane, "#{pane_height} #{pane_width}", check=False)
            if size:
                height, width = map(int, size.split())
                curses.resizeterm(height, width)
        state.scroll_offset = None
        state.agent_scroll_offset = None
        rendered = None
        render_sidebar(time.monotonic(), poller.current_target, force=True)

    def compact_mouse(event: InputEvent) -> None:
        nonlocal compact
        if event.mouse_error or event.mouse is None:
            mark_input(False, "malformed_mouse")
            return
        _, column, row, _, buttons = event.mouse
        height, width = stdscr.getmaxyx()
        if not isinstance(column, int) or not isinstance(row, int) or not isinstance(buttons, int) or not 0 <= column < width:
            mark_input(False, "malformed_mouse")
            return
        if row == 0 and _mouse_activates(buttons):
            cockpit.expand_sidebar(focus_right=True)
            compact = False
            mark_input(True, "expand_sidebar")
            return
        top, separator, bottom = _compact_layout(height, state.agent_percentage, entries)
        if top <= row < separator:
            section, kind, selected, offset, start, end = entries, "session", state.selected_index, state.scroll_offset, top, separator
        elif separator < row < bottom:
            section, kind, selected, offset, start, end = agent_entries, "agent", state.agent_selected_index, state.agent_scroll_offset, separator + 1, bottom
        else:
            mark_input(False, "empty_row")
            return
        rows = _compact_rows(section, kind, selected, offset, start, end)
        wheel_up = getattr(curses, "BUTTON4_PRESSED", 0) or 0
        wheel_down = getattr(curses, "BUTTON5_PRESSED", 0) or 0
        if buttons & (wheel_up | wheel_down):
            indices = [i for i, entry in enumerate(section) if entry.kind == kind]
            position = indices.index(rows[0][0]) if rows else 0
            maximum = max(0, len(indices) - max(0, end - start))
            position = max(0, min(maximum, position + (-1 if buttons & wheel_up else 1)))
            if kind == "agent":
                state.agent_scroll_offset = position
            else:
                state.scroll_offset = position
            mark_layout_dirty(scroll_only=True)
            mark_input(True, "scroll")
            return
        index = next((index for index, entry_row in rows if row == entry_row), None)
        right_click = buttons & (getattr(curses, "BUTTON3_PRESSED", 0) or 0)
        if index is None or not (_mouse_activates(buttons) or right_click):
            mark_input(False, "empty_row")
            return
        entry = section[index]
        state.focused_region = "agents" if kind == "agent" else "sessions"
        state.add_button_selected = False
        if kind == "agent":
            state.agent_selected_index = index
            state.selected_agent_key = (entry.pane_target, entry.agent_id)
        else:
            state.selected_index = index
            state.selected_target = entry.target
            state.selected_tracked = entry.tracked
        if right_click:
            expand_controls()
            _mouse_cleanup()
            try:
                if kind == "agent":
                    cockpit.show_agent_menu(entry.label, entry.pane_target, column, row, sidebar_keys)
                else:
                    cockpit.show_session_menu(entry.target, column, row, sidebar_keys)
            finally:
                _mouse_mask(False)
            mark_input(True, "open_menu")
        else:
            effect = Effect("switch_pane", entry.pane_target, message=entry.agent_id or "") if kind == "agent" else _transition(state, "switch", entry.target)
            mark_input(dispatch(effect, event.input_id), "activate")
            rebuild()

    def start_move(target: Target) -> None:
        state.move_source = target
        state.move_target = None
        mark_layout_dirty()
        _mouse_mask(True)

    def commit_move(destination: Target, input_id: str | None = None) -> None:
        source = state.move_source
        if source is None:
            return
        if actions.blocks_favorite_changes:
            show_status("another action is still changing sessions")
        elif source not in state.favorites:
            show_status("session disappeared during move")
        elif destination in state.favorites and source != destination:
            previous_favorites = tuple(state.favorites)
            destination_index = state.favorites.index(destination)
            state.favorites.remove(source)
            state.favorites.insert(destination_index, source)
            dispatch(Effect(
                "save_favorites",
                favorites=tuple(state.favorites),
                message=f"moved {source.format()}",
                favorite_move=(source, destination),
                previous_favorites=previous_favorites,
            ), input_id)
            state.selected_target = source
        cancel_move()
        rebuild()

    publisher = runtime.WorkspacePublisher()
    published_workspace: workspace.Workspace | None = None
    published_state: tuple[object, ...] | None = None
    finder_process: subprocess.Popen | None = None

    def publish_workspace(current_target: Target | None, current_agent: str | None) -> None:
        nonlocal published_workspace, published_state
        semantic_state = (
            poller.snapshot, tuple(state.favorites), current_target, current_agent,
            frozenset(state.hidden_agents), frozenset(state.agent_alerts), frozenset(state.rang_bells),
        )
        if semantic_state == published_state:
            return
        published_workspace = workspace.build_workspace(
            poller.snapshot, state.favorites, current_target, current_agent,
            hidden=state.hidden_agents, alerts=state.agent_alerts,
            bells=state.rang_bells, previous=published_workspace,
        )
        publisher.publish(published_workspace)
        published_state = semantic_state

    def render_sidebar(
        now: float,
        current_target: Target | None,
        agent_alert: bool = False,
        force: bool = False,
    ) -> None:
        nonlocal active_agent_id, add_col, cockpit_bell_target, footer_height, layout_dirty, layout_dirty_kind, rendered, notified_status
        nonlocal last_render_outcome, last_render_log, last_drawn_render_id
        status = (state.status, state.status_deadline) if state.status else None
        if compact and status is not None and status != notified_status:
            cockpit.tmux.tmux("display-message", "-t", cockpit.TARGET, state.status, check=False)
            notified_status = status
        elif status is None:
            notified_status = None
        selectable = _selectable(entries)
        if selectable and state.selected_index not in selectable:
            state.selected_index = selectable[0]
        cockpit_bell_target = poller.bell_target
        bell_targets = _bell_targets(poller.snapshot, cockpit_bell_target, state.favorites)
        active_agent_pane = None
        if compact:
            display_target, active_agent_id, active_agent_pane = navigation_context(current_target)
        elif pending_navigation is None:
            display_target = current_target
            active_agent_id = poller.current_agent
        else:
            display_target, active_agent_id, _ = pending_navigation
        visible_bells = bell_targets - ({display_target} if display_target else set())
        if visible_bells - state.rang_bells or agent_alert:
            curses.beep()
        state.rang_bells = bell_targets
        publish_workspace(display_target, active_agent_id)
        working_agents = any(entry.status == "working" for entry in agent_entries)
        spinner_frame = _spinner_frame(now) if working_agents else None
        if state.agent_scroll_offset is not None and not compact:
            footer_top, _, _, separator = _agent_layout(
                stdscr.getmaxyx()[0], footer_height, agent_entries,
                state.agent_percentage, state.add_view == "search", entries,
            )
            state.agent_scroll_offset = min(
                state.agent_scroll_offset,
                _max_scroll_offset(agent_entries, footer_top - separator + 1),
            )
        render_state = (
            tuple(entries), state.selected_index, state.status, state.status_region, state.filter_text,
            state.add_view == "search", state.add_view, state.creation_host, state.creation_text,
            frozenset(bell_targets), display_target, poller.pane_active, stdscr.getmaxyx(),
            state.scroll_offset, state.agent_scroll_offset, tuple(agent_entries),
            state.agent_selected_index, state.focused_region, state.agent_percentage, active_agent_id, active_agent_pane,
            frozenset(state.agent_alerts), spinner_frame,
            int(time.time()) if any(entry.kind == "agent" for entry in agent_entries) else None,
            state.agent_ordering,
            state.add_button_selected, state.move_source, state.move_target, compact,
        )
        render_id = debug.new_id("render")
        render_trace = {
            **entry_snapshot_trace, "entry_id": entry_id, "render_id": render_id,
            "forced": force, "compact": compact,
            "screen_height": stdscr.getmaxyx()[0], "screen_width": stdscr.getmaxyx()[1],
            **(view_trace() if debug.enabled else {}),
        }
        if force or render_state != rendered:
            debug.emit("sidebar_render", **render_trace, outcome="cache_miss")
            try:
                with diagnostics.operation("sidebar_draw", **render_trace):
                    if state.add_view in ("name", "host"):
                        add_col = _draw_name(stdscr, state, False)
                        footer_height = 1
                    else:
                        move_src_entry = _tracked_session_index(entries, state.move_source)
                        move_tgt_entry = _tracked_session_index(entries, state.move_target)
                        footer_height, add_col = _draw(
                            stdscr, entries, state.selected_index, state.status, state.filter_text,
                            state.add_view == "search", bell_targets, display_target, False,
                            state.creation_host, state.add_view is not None, state.scroll_offset,
                            agent_entries if state.add_view is None else None, state.agent_selected_index, state.focused_region, state.agent_percentage,
                            active_agent_id, agent_alerts=state.agent_alerts,
                            spinner_frame=spinner_frame, agent_ordering=state.agent_ordering,
                            add_button_selected=state.add_button_selected,
                            move_source_entry=move_src_entry, move_target_entry=move_tgt_entry,
                            pane_active=poller.pane_active, status_region=state.status_region,
                            agent_scroll_offset=state.agent_scroll_offset, compact=compact,
                            active_agent_pane=active_agent_pane, sidebar_keys=sidebar_keys,
                        )
            except curses.error as error:
                # A resize can invalidate the window midway through drawing.
                diagnostics.error(error, handling="retry", operation="sidebar_draw", **render_trace)
                debug.emit("sidebar_render", **render_trace, outcome="draw_failed")
                last_render_outcome = "draw_failed"
                last_render_log = now
                rendered = None
                mark_layout_dirty()
                return
            rendered = render_state
            debug.emit("sidebar_render", **render_trace, outcome="drawn")
            last_drawn_render_id = render_id
            last_render_outcome = "drawn"
            last_render_log = now
        elif last_render_outcome != "cache_hit" or now - last_render_log >= 5:
            debug.emit("sidebar_render", **render_trace, outcome="cache_hit", drawn_render_id=last_drawn_render_id)
            last_render_outcome = "cache_hit"
            last_render_log = now
        layout_dirty = False
        layout_dirty_kind = "state"

    try:
        publish_workspace(poller.current_target, poller.current_agent)
        while True:
            if finder_process is not None and finder_process.poll() is not None:
                finder_process = None
            if last_event is not None:
                safe_event = event_burst_safe(last_event)
                if safe_event:
                    if not last_event_marked:
                        last_event_applied = True
                        last_event_outcome = "safe_event"
                    burst_count += 1
                    if burst_count >= MAX_INPUT_BURST:
                        burst_count = 0
                        force_render = True
                else:
                    burst_count = 0
                trace_processed(last_event, last_event_applied, last_event_outcome)
                last_event = None
            now = time.monotonic()
            event: InputEvent | None = None
            event_already_read = False
            queued_input = False
            if burst_count:
                event = read_input(UI_POLL_INTERVAL_MS)
                event_already_read = True
                if event is None:
                    burst_count = 0
                else:
                    queued_input = True
                    if event_burst_safe(event):
                        if event.key_code == curses.KEY_MOUSE and (
                            not event_is_wheel(event)
                            or layout_dirty_kind != "scroll"
                            or not rendered
                            or rendered[12] != stdscr.getmaxyx()
                        ) and (
                            layout_dirty
                            or not rendered
                            or rendered[12] != stdscr.getmaxyx()
                        ):
                            render_sidebar(now, poller.current_target)
                    else:
                        burst_count = 0
            if not burst_count:
                if not event_already_read:
                    event = read_input(0)
                    queued_input = event is not None
                stdscr.timeout(UI_POLL_INTERVAL_MS)
            result = actions.poll() if not burst_count else None
            if result is not None:
                if (
                    result.effect.automatic
                    and result.effect.kind != "ensure_created"
                    and result.effect.target != poller.current_target
                ):
                    result = replace(result, stale_navigation=True)
                if not result.stale_navigation and result.effect.kind in (
                    "switch", "add_switch", "switch_pane", "show_reconnecting"
                ):
                    pending_navigation = None
                if _apply_effect(result, state, poller, status_timeout):
                    return
                reconciler.observe(result)
                sync_cursor()
                if (
                    result.error
                    and not result.stale_navigation
                    and result.effect.kind in ("switch", "add_switch", "switch_pane")
                ):
                    awaiting_navigation_sample = True
                unavailable_target_shown = _reconcile_active_session_effect(
                    unavailable_target_shown, result, retry=restoration_retry
                )
                poller.observe_effect(result)
                rebuild()
            current_target = poller.current_target
            if debug.enabled:
                idle_state = (
                    actions.busy, bool(burst_count), queued_input,
                    getattr(poller, "refresh_pending", False) is True,
                    awaiting_navigation_sample, layout_dirty, current_target, poller.pane_active,
                )
                if idle_state != last_idle_state or now - last_heartbeat >= 5:
                    debug.emit(
                        "sidebar_heartbeat", reason="state_changed" if idle_state != last_idle_state else "idle",
                        action_busy=actions.busy, input_burst=burst_count, queued_input=queued_input,
                        refresh_pending=idle_state[3], awaiting_navigation_sample=awaiting_navigation_sample,
                        layout_dirty=layout_dirty, current_target=_trace_target(current_target),
                        pane_active=poller.pane_active, entry_id=entry_id, **entry_snapshot_trace,
                        render_id=last_drawn_render_id, **view_trace(),
                        latest_snapshot_id=(getattr(poller, "snapshot_trace", {}).get("snapshot_id")
                                            if isinstance(getattr(poller, "snapshot_trace", None), dict) else None),
                        restoration_defer_reason=(
                            "input_burst" if burst_count else "queued_input" if queued_input else
                            "action_busy" if actions.busy else "refresh_pending" if idle_state[3] else
                            "awaiting_navigation_sample" if awaiting_navigation_sample else
                            "backoff" if now < restoration_retry.deadline else None
                        ),
                        restoration_deadline=restoration_retry.deadline,
                    )
                    last_idle_state = idle_state
                    last_heartbeat = now
            if (
                not burst_count
                and state.move_source is not None
                and move_scroll_direction
                and next_move_scroll is not None
                and now >= next_move_scroll
            ):
                h = stdscr.getmaxyx()[0]
                footer_top, session_top, _, separator = _agent_layout(
                    h, footer_height, agent_entries, state.agent_percentage,
                    state.add_view == "search", entries,
                )
                if state.add_view is not None:
                    separator = footer_top
                move_target_entry = _tracked_session_index(entries, state.move_target)
                start, end = _viewport(
                    entries, state.selected_index, separator - session_top + 2, state.scroll_offset,
                    move_target_entry,
                )
                can_scroll = start > 0 if move_scroll_direction < 0 else end < len(entries)
                if can_scroll:
                    state.scroll_offset = max(0, start + move_scroll_direction)
                    mark_layout_dirty()
                    start, end = _viewport(
                        entries, state.selected_index, separator - session_top + 2, state.scroll_offset,
                        move_target_entry,
                    )
                    edge = start if move_scroll_direction < 0 else end - 1
                    if entries[edge].tracked:
                        state.move_target = entries[edge].target
                    next_move_scroll = now + MOVE_SCROLL_INTERVAL
                else:
                    move_scroll_direction = 0
                    next_move_scroll = None
            if not burst_count and state.status_deadline is not None and now >= state.status_deadline:
                _clear_status(state)
            agent_alert = False
            if not burst_count and poller.tick(now):
                current_target = poller.current_target
                agent_alert = _update_agent_alerts(
                    state,
                    poller.snapshot,
                    current_target,
                    now=now,
                    hidden_agents=state.hidden_agents,
                )
                scroll_offset = state.scroll_offset
                rebuild()
                state.scroll_offset = min(scroll_offset, max(0, len(entries) - 1)) if scroll_offset is not None else None
            if not burst_count:
                try:
                    hosts = hosts_watcher.changed_hosts()
                except (OSError, UnicodeError, SystemExit) as error:
                    # Keep polling the current hosts while the file is mid-edit or invalid.
                    diagnostics.error(error, handling="status", operation="reload_hosts")
                    show_status(str(error))
                else:
                    if hosts is not None:
                        poller.set_hosts(hosts)
            if not burst_count and not actions.busy:
                tracking = operations.tracking_snapshot(tracking_revision)
                if tracking is not None:
                    tracking_revision, favorites = tracking
                    state.favorites[:] = favorites
                    poller.request_target_sync()
                    poller.refresh()
                    rebuild()
            if restoration_retry.target != current_target:
                restoration_retry.reset()
            if getattr(poller, "status_sampled", False) is True:
                awaiting_navigation_sample = False
                unavailable_target_shown = _reconcile_attachment_failure(
                    unavailable_target_shown, current_target,
                    getattr(poller, "attachment_failure", None), restoration_retry, now,
                )
            if not burst_count:
                trace_transitions(poller.current_target)
            if saver is not None:
                saver.observe(poller.snapshot, now)
            if (
                not burst_count
                and not queued_input
                and not actions.busy
                and getattr(poller, "refresh_pending", False) is not True
                and not awaiting_navigation_sample
            ):
                try:
                    if (
                        current_target is None
                        or current_target in poller.snapshot.sessions
                        or _target_status(current_target, poller.snapshot) is not None
                    ):
                        unavailable_target_shown = _sync_active_session(
                            current_target,
                            poller.snapshot,
                            unavailable_target_shown,
                            submit=queue_effect,
                            retry=restoration_retry,
                            now=now,
                            shared_deadline=poller.startup_deadline,
                        )
                    if not actions.busy:
                        reconciler.reconcile(
                            tuple(state.favorites), current_target, poller.snapshot, queue_effect, now,
                            poller.startup_deadline, poller.launch_id, poller.attachment_failed is True,
                            restoration_retry=restoration_retry,
                        )
                except SystemExit as error:
                    diagnostics.error(error, handling="status", operation="sync_active_session")
                    show_status(str(error))
            if not burst_count:
                render_sidebar(now, current_target, agent_alert, force=force_render)
                force_render = False
            if event is None and not event_already_read:
                event = read_input(UI_POLL_INTERVAL_MS)
            if event is None:
                continue
            key = event.key_code
            input_id = event.input_id
            last_event = event
            last_event_applied = False
            last_event_marked = False
            last_event_outcome = "ignored"
            # Tests use private sentinel; removed q cannot terminate loop.
            if key is getattr(stdscr, "_letee_test_stop", None):
                if burst_count or layout_dirty:
                    render_sidebar(now, current_target)
                return
            if key != curses.KEY_MOUSE:
                clear_mouse_failure()
            # The tmux MouseDown1Pane binding sends F2 before forwarding the report.
            # Consume this evidence on the next input, even if decoding fails.
            click_forwarded = now - pending_mouse_click_at <= MOUSE_RECOVERY_WINDOW
            pending_mouse_click_at = float("-inf")
            if key == curses.KEY_F2:
                pending_mouse_click_at = now
                mark_input(True, "mouse_click_signal")
                continue
            if key == getattr(curses, "KEY_RESIZE", -999):
                compact = cockpit.sidebar_compact()
                rendered = None
                mark_layout_dirty()
                mark_input(True, "resize")
                continue
            if key in (curses.KEY_F6, curses.KEY_F7) and state.add_view is None:
                state.focused_region = "sessions" if key == curses.KEY_F6 else "agents"
                _reset_selection(state, entries, state.focused_region)
                target, agent_id, pane = navigation_context(current_target)
                if state.focused_region == "sessions":
                    if target is not None:
                        _select_session_entry(state, entries, target)
                    state.scroll_offset = None
                else:
                    index = _active_agent_index(agent_entries, pane, agent_id)
                    if index is not None:
                        state.agent_selected_index = index
                        entry = agent_entries[index]
                        state.selected_agent_key = (entry.pane_target, entry.agent_id)
                mark_layout_dirty()
                mark_input(True, "focus_region")
                continue
            if compact and key in (
                curses.KEY_F11, curses.KEY_F8, curses.KEY_F9,
                *(ord(sidebar_keys[action]) for action in ("rename", "remove", "kill", "move_up", "move_down", "resize_inc", "resize_dec")),
            ):
                expand_controls()
            if compact and key == curses.KEY_MOUSE:
                compact_mouse(event)
                continue
            if compact and state.add_button_selected and key in (10, 13, curses.KEY_ENTER):
                expand_controls()
            if key in _PREFIX_ACTIONS:
                effect = prefix_action(_PREFIX_ACTIONS[key], current_target)
                if effect:
                    mark_input(dispatch(effect, input_id), "prefix_action")
                    rebuild()
                else:
                    mark_input(True, "prefix_action")
                continue
            if state.add_view in ("name", "host"):
                if key in (curses.KEY_F6, curses.KEY_F7):
                    state.focused_region = "sessions" if key == curses.KEY_F6 else "agents"
                    _reset_selection(state, entries, state.focused_region)
                    mark_input(True, "focus_region")
                elif key in (27, 3):
                    _add_back(state)
                    curses.curs_set(0)
                    rebuild()
                    mark_input(True, "escape")
                    continue
                elif key == curses.KEY_MOUSE:
                    try:
                        if event.mouse_error is not None:
                            raise ValueError(event.mouse_error)
                        mouse_event = event.mouse
                        if mouse_event is None:
                            raise ValueError("mouse event unavailable")
                        _, mouse_col, row, _, mouse_state = mouse_event
                    except (curses.error, TypeError, ValueError) as error:
                        diagnostics.error(error, handling="ignore", operation="name_mouse", input_id=input_id)
                        remember_mouse_failure(input_id)
                        raw = event.mouse
                        row = raw[2] if raw is not None and len(raw) > 2 else None
                        mouse_col = raw[1] if raw is not None and len(raw) > 1 else None
                        decode_error = event.mouse_error or type(error).__name__
                        reason = (
                            "invalid_row_or_state"
                            if event.mouse_error == "invalid_row_or_state"
                            else "getmouse_failed"
                        )
                        debug.emit(
                            "mouse_received",
                            input_id=input_id,
                            raw=list(raw) if raw is not None else None,
                            column=mouse_col,
                            row=row,
                            decoded_button_flags={},
                            decode_error=decode_error,
                            mouse_debug=mouse_snapshot,
                            mode="name",
                        )
                        trace_mouse_decision(
                            input_id, "malformed_event", row, mouse_col, reason=reason
                        )
                        if event.mouse_error == "invalid_row_or_state":
                            if (
                                raw is not None
                                and len(raw) > 4
                                and isinstance(raw[4], int)
                                and raw[4] & (getattr(curses, "BUTTON1_RELEASED", 0) or 0)
                            ):
                                trace_mouse_recovery_candidate(input_id, None, row, mouse_col, raw[4])
                            else:
                                clear_mouse_failure()
                        mark_input(False, "malformed_mouse")
                    else:
                        debug.emit(
                            "mouse_received",
                            input_id=input_id,
                            raw=list(mouse_event),
                            mouse_id=mouse_event[0],
                            column=mouse_col,
                            row=row,
                            mouse_state=mouse_state,
                            decoded_button_flags=(
                                _mouse_button_flags(mouse_state)
                                if isinstance(mouse_state, int) else {}
                            ),
                            layout={"mode": "name"},
                        )
                        if isinstance(mouse_state, int) and mouse_state & (getattr(curses, "BUTTON1_RELEASED", 0) or 0):
                            trace_mouse_recovery_candidate(
                                input_id, "name", row, mouse_col, mouse_state
                            )
                        else:
                            clear_mouse_failure()
                        valid_back = (
                            isinstance(mouse_col, int)
                            and isinstance(row, int)
                            and isinstance(mouse_state, int)
                            and row == 0
                            and add_col is not None
                            and add_col <= mouse_col < stdscr.getmaxyx()[1]
                            and _mouse_activates(mouse_state)
                        )
                        if valid_back:
                            trace_mouse_map(input_id, "name", row, mouse_col, None, None)
                            _add_back(state)
                            trace_mouse_decision(
                                input_id, "activate_add_back", row, mouse_col
                            )
                            curses.curs_set(0)
                            rebuild()
                            mark_input(True, "activate_add_back")
                            continue
                        trace_mouse_decision(
                            input_id, "ignored_mouse", row, mouse_col,
                            reason="outside_back_button",
                        )
                        mark_input(False, "ignored_mouse")
                else:
                    view = state.add_view
                    try:
                        if view == "host":
                            effect = None
                            if (host := _host_key(state, key)) is not None:
                                config.add_host(host)
                                _add_back(state)
                                show_status(f"added host {host}")
                        else:
                            effect = _rename_key(state, key, poller.snapshot.sessions)
                    except SystemExit as error:
                        diagnostics.error(error, handling="status", operation="host_key" if view == "host" else "rename_key", input_id=input_id)
                        show_status(str(error))
                    else:
                        if effect:
                            if actions.busy:
                                show_status("another action is still running")
                            else:
                                sync_cursor()
                                mark_input(dispatch(effect, input_id), "submit_effect")
                                rebuild()
                                continue
                        elif state.add_view != view:
                            curses.curs_set(0)
                            rebuild()
                            mark_input(True, "editor_closed")
                            continue
                        elif key in (curses.KEY_BACKSPACE, 8, 127) or (isinstance(key, int) and 32 <= key <= 126):
                            mark_layout_dirty()
                            mark_input(True, "edit")
                    if event_burst_safe(event) and not last_event_marked:
                        mark_input(False, "ignored_name_input")
                continue
            if key == curses.KEY_MOUSE:
                mouse_input_id = input_id
                try:
                    if event.mouse_error is not None:
                        raise ValueError(event.mouse_error)
                    mouse_event = event.mouse
                    if mouse_event is None:
                        raise ValueError("mouse event unavailable")
                    _, mouse_col, row, _, mouse_state = mouse_event
                except (curses.error, TypeError, ValueError) as error:
                    diagnostics.error(error, handling="ignore", operation="sidebar_mouse", input_id=mouse_input_id)
                    remember_mouse_failure(mouse_input_id)
                    raw = event.mouse
                    row = raw[2] if raw is not None and len(raw) > 2 else None
                    mouse_col = raw[1] if raw is not None and len(raw) > 1 else None
                    decode_error = event.mouse_error or type(error).__name__
                    reason = (
                        "invalid_row_or_state"
                        if event.mouse_error == "invalid_row_or_state"
                        else "getmouse_failed"
                    )
                    debug.emit(
                        "mouse_received",
                        input_id=mouse_input_id,
                        raw=list(raw) if raw is not None else None,
                        column=mouse_col,
                        row=row,
                        decoded_button_flags={},
                        decode_error=decode_error,
                        mouse_debug=mouse_snapshot,
                    )
                    trace_mouse_decision(
                        mouse_input_id, "malformed_event", row, mouse_col, reason=reason
                    )
                    if event.mouse_error == "invalid_row_or_state":
                        if (
                            raw is not None
                            and len(raw) > 4
                            and isinstance(raw[4], int)
                            and raw[4] & (getattr(curses, "BUTTON1_RELEASED", 0) or 0)
                        ):
                            trace_mouse_recovery_candidate(
                                mouse_input_id, None, row, mouse_col, raw[4]
                            )
                        else:
                            clear_mouse_failure()
                    mark_input(False, "malformed_mouse")
                    continue
                if not isinstance(row, int) or not isinstance(mouse_state, int):
                    debug.emit(
                        "mouse_received",
                        input_id=mouse_input_id,
                        raw=list(mouse_event) if isinstance(mouse_event, (tuple, list)) else None,
                        column=mouse_col,
                        row=row,
                        mouse_state=mouse_state,
                        decoded_button_flags={},
                        decode_error="invalid_row_or_state",
                    )
                    if isinstance(mouse_state, int) and mouse_state & (getattr(curses, "BUTTON1_RELEASED", 0) or 0):
                        trace_mouse_recovery_candidate(
                            mouse_input_id, None, row, mouse_col, mouse_state
                        )
                    else:
                        clear_mouse_failure()
                    trace_mouse_decision(
                        mouse_input_id, "malformed_event", row, mouse_col,
                        reason="invalid_row_or_state",
                    )
                    mark_input(False, "malformed_mouse")
                    continue
                motion = getattr(curses, "REPORT_MOUSE_POSITION", 0) or 0
                button_bits = (
                    (getattr(curses, "BUTTON1_PRESSED", 0) or 0)
                    | (getattr(curses, "BUTTON1_RELEASED", 0) or 0)
                    | (getattr(curses, "BUTTON1_CLICKED", 0) or 0)
                    | (getattr(curses, "BUTTON3_PRESSED", 0) or 0)
                    | (getattr(curses, "BUTTON4_PRESSED", 0) or 0)
                    | (getattr(curses, "BUTTON5_PRESSED", 0) or 0)
                )
                # Compute layout once for this mouse event
                h = stdscr.getmaxyx()[0]
                footer_top, session_top, minimum_agent_rows, separator = _agent_layout(
                    h, footer_height, agent_entries, state.agent_percentage,
                    state.add_view == "search", entries,
                )
                if (
                    state.add_view is None
                    and session_top <= row < footer_top
                    and _list_too_short(footer_top, session_top, minimum_agent_rows)
                ):
                    # The list is hidden behind the resize notice; don't hit-test hidden entries.
                    trace_mouse_decision(mouse_input_id, "ignored_short_terminal", row, mouse_col)
                    mark_input(False, "short_terminal")
                    continue
                if state.add_view is not None:
                    separator = footer_top
                layout = {
                    "footer_top": footer_top,
                    "session_top": session_top,
                    "separator": separator,
                    "footer_height": footer_height,
                    "session_height": separator + 1,
                    "agent_top": separator + 1,
                    "agent_height": footer_top + 1,
                    "screen_height": h,
                    "screen_width": stdscr.getmaxyx()[1],
                }
                trace_mouse_received(
                    mouse_input_id,
                    tuple(mouse_event) if isinstance(mouse_event, (tuple, list)) else (),
                    row,
                    mouse_col,
                    mouse_state,
                    layout,
                )
                recovered_mouse = False
                region_hint: str | None = None
                button1_released = getattr(curses, "BUTTON1_RELEASED", 0) or 0
                if button1_released and mouse_state == button1_released:
                    region_hint = (
                        "agents" if state.add_view is None and separator < row < footer_top
                        else "sessions" if session_top <= row < separator
                        else None
                    )
                    recovered_mouse = trace_mouse_recovery_candidate(
                        mouse_input_id, region_hint, row, mouse_col, mouse_state
                    ) or click_forwarded
                else:
                    clear_mouse_failure()
                if recovered_mouse and state.add_view is None and state.move_source is None:
                    activation_bits = (
                        (getattr(curses, "BUTTON1_PRESSED", 0) or 0)
                        | (getattr(curses, "BUTTON1_CLICKED", 0) or 0)
                    )
                    if region_hint == "sessions":
                        recovery_index = _entry_at_row(
                            entries, state.selected_index, row, separator + 1, 0,
                            session_top, state.scroll_offset,
                        )
                        if recovery_index is not None and not _move_handle_hit(
                            mouse_col, stdscr.getmaxyx()[1]
                        ):
                            mouse_state |= activation_bits
                    elif region_hint == "agents":
                        mouse_state |= activation_bits
                if state.move_source is None and mouse_state & motion and not mouse_state & button_bits:
                    # Motion alone is not click evidence. Recover only the report
                    # paired with tmux's explicit click signal, never a move handle.
                    if (
                        click_forwarded and state.add_view is None
                        and not _move_handle_hit(mouse_col, stdscr.getmaxyx()[1])
                    ):
                        mouse_state |= getattr(curses, "BUTTON1_PRESSED", 0) or 0
                    else:
                        trace_mouse_decision(
                            mouse_input_id, "ignored_motion", row, mouse_col, reason="not_moving"
                        )
                        mark_input(False, "ignored_motion")
                        continue
                if state.move_source is not None:
                    move_target_entry = _tracked_session_index(entries, state.move_target)
                    start, end = _viewport(
                        entries, state.selected_index, separator - session_top + 2,
                        state.scroll_offset, move_target_entry,
                    )
                    top = session_top
                    bottom_marker_row = separator - 1
                    direction = -1 if start > 0 and row == top else 1 if end < len(entries) and row == bottom_marker_row else 0
                    if direction != move_scroll_direction:
                        move_scroll_direction = direction
                        next_move_scroll = now + MOVE_SCROLL_INTERVAL if direction else None
                    index = _entry_at_row(
                        entries, state.selected_index, row, separator + 1, 0,
                        session_top, state.scroll_offset, move_target_entry,
                    )
                    state.move_target = (
                        entries[index].target
                        if index is not None and entries[index].tracked
                        else None
                    )
                    mark_layout_dirty()
                    trace_mouse_map(
                        mouse_input_id,
                        "sessions",
                        row,
                        mouse_col,
                        index,
                        entries[index] if index is not None else None,
                    )
                    if _mouse_activates(mouse_state):
                        if index is None:
                            cancel_move()
                            trace_mouse_decision(
                                mouse_input_id, "cancel_move", row, mouse_col,
                                reason="empty_row",
                            )
                            mark_input(False, "cancel_move")
                        elif entries[index].target == state.move_source and _move_handle_hit(
                            mouse_col, stdscr.getmaxyx()[1]
                        ):
                            cancel_move()
                            trace_mouse_decision(
                                mouse_input_id, "cancel_move", row, mouse_col,
                                reason="source_handle",
                            )
                            mark_input(False, "cancel_move")
                        elif entries[index].tracked and entries[index].target:
                            commit_move(entries[index].target, mouse_input_id)
                            trace_mouse_decision(
                                mouse_input_id, "move_destination", row, mouse_col,
                                target=_trace_target(entries[index].target),
                            )
                            mark_input(True, "move_destination")
                        else:
                            trace_mouse_decision(
                                mouse_input_id, "ignored_move_destination", row, mouse_col,
                                reason="untracked_row",
                            )
                            mark_input(False, "ignored_move_destination")
                        continue
                    if mouse_state & motion:
                        trace_mouse_decision(
                            mouse_input_id, "move_hover", row, mouse_col,
                            target=_trace_target(state.move_target),
                        )
                        mark_input(True, "move_hover")
                        continue
                release_or_click = (
                    (getattr(curses, "BUTTON1_RELEASED", 0) or 0)
                    | (getattr(curses, "BUTTON1_CLICKED", 0) or 0)
                )
                if mouse_state & release_or_click and not _mouse_activates(mouse_state):
                    if state.add_view is None and separator < row < footer_top:
                        release_index = _entry_at_row(
                            agent_entries, state.agent_selected_index, row, footer_top + 1, 0,
                            separator + 1, state.agent_scroll_offset,
                        )
                        trace_mouse_map(
                            mouse_input_id, "agents", row, mouse_col, release_index,
                            agent_entries[release_index] if release_index is not None else None,
                        )
                    else:
                        release_index = _entry_at_row(
                            entries, state.selected_index, row, separator + 1, 0,
                            session_top, state.scroll_offset,
                        )
                        trace_mouse_map(
                            mouse_input_id, "sessions", row, mouse_col, release_index,
                            entries[release_index] if release_index is not None else None,
                        )
                    trace_mouse_decision(
                        mouse_input_id, "ignored_release", row, mouse_col,
                        reason="release_without_press",
                    )
                    mark_input(False, "ignored_release")
                    continue
                wheel_up = getattr(curses, "BUTTON4_PRESSED", 0) or 0
                wheel_down = getattr(curses, "BUTTON5_PRESSED", 0) or 0
                if mouse_state & (wheel_up | wheel_down):
                    over_agents = state.add_view is None and separator < row < footer_top
                    over_sessions = session_top <= row < separator
                    if over_agents or over_sessions:
                        scroll_entries = agent_entries if over_agents else entries
                        selected = state.agent_selected_index if over_agents else state.selected_index
                        viewport_height = (
                            footer_top - separator + 1
                            if over_agents
                            else separator - session_top + 2
                        )
                        scroll_offset = state.agent_scroll_offset if over_agents else state.scroll_offset
                        if scroll_offset is None:
                            start, _ = _viewport(scroll_entries, selected, viewport_height)
                            scroll_offset = start
                        if mouse_state & wheel_up:
                            scroll_offset = max(0, scroll_offset - 1)
                        else:
                            scroll_offset = min(
                                _max_scroll_offset(scroll_entries, viewport_height),
                                scroll_offset + 1,
                            )
                        if over_agents:
                            state.agent_scroll_offset = scroll_offset
                        else:
                            state.scroll_offset = scroll_offset
                        mark_layout_dirty(scroll_only=True)
                        trace_mouse_decision(
                            mouse_input_id,
                            "scroll",
                            row,
                            mouse_col,
                            region="agents" if over_agents else "sessions",
                            direction="up" if mouse_state & wheel_up else "down",
                        )
                        mark_input(True, "scroll")
                    else:
                        trace_mouse_decision(
                            mouse_input_id,
                            "ignored_wheel",
                            row,
                            mouse_col,
                            direction="up" if mouse_state & wheel_up else "down",
                        )
                        mark_input(False, "ignored_wheel")
                    if state.move_source is not None:
                        state.move_target = None
                        mark_layout_dirty()
                    continue
                if (
                    state.add_view is None
                    and row == 0
                    and 1 <= mouse_col <= _cell_width(_COLLAPSE[_ascii()])
                    and add_col is not None
                    and add_col > 1
                    and _mouse_activates(mouse_state)
                ):
                    cockpit.toggle_sidebar()
                    compact = cockpit.sidebar_compact()
                    mark_layout_dirty()
                    trace_mouse_decision(mouse_input_id, "collapse_sidebar", row, mouse_col)
                    mark_input(True, "collapse_sidebar")
                    continue
                find_bounds = _find_bounds(stdscr.getmaxyx()[1], add_col)
                if (
                    not compact
                    and state.add_view is None
                    and state.move_source is None
                    and row == 0
                    and find_bounds is not None
                    and isinstance(mouse_col, int)
                    and find_bounds[0] <= mouse_col < find_bounds[1]
                ):
                    if _mouse_activates(mouse_state):
                        if finder_process is None:
                            try:
                                finder_process = subprocess.Popen(
                                    shlex.split(cockpit._letee_command("find-work")),
                                    stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                )
                            except OSError as error:
                                show_status(f"Could not open Find: {error}")
                        trace_mouse_decision(mouse_input_id, "find_work", row, mouse_col)
                        mark_input(True, "find_work")
                    continue
                right_click = mouse_state & (getattr(curses, "BUTTON3_PRESSED", 0) or 0)
                if right_click:
                    cancel_move()
                    if state.add_view is None and agent_entries and separator < row < footer_top:
                        index = _entry_at_row(
                            agent_entries, state.agent_selected_index, row, footer_top + 1, 0,
                            separator + 1, state.agent_scroll_offset,
                        )
                        trace_mouse_map(
                            mouse_input_id, "agents", row, mouse_col, index,
                            agent_entries[index] if index is not None else None,
                        )
                        valid_agent = (
                            isinstance(mouse_col, int)
                            and 0 <= mouse_col < stdscr.getmaxyx()[1]
                            and index is not None
                            and agent_entries[index].kind == "agent"
                            and agent_entries[index].pane_target
                        )
                        if valid_agent:
                            entry = agent_entries[index]
                            state.focused_region = "agents"
                            state.agent_selected_index = index
                            state.selected_agent_key = (entry.pane_target, entry.agent_id)
                            _mouse_cleanup()
                            try:
                                cockpit.show_agent_menu(entry.label, entry.pane_target, mouse_col, row, sidebar_keys)
                            finally:
                                _mouse_mask(False)
                            trace_mouse_decision(
                                mouse_input_id, "open_agent_menu", row, mouse_col,
                                target=_trace_target(entry.target),
                            )
                            mark_input(True, "open_agent_menu")
                        else:
                            trace_mouse_decision(
                                mouse_input_id, "ignored_right_click", row, mouse_col,
                                reason="unmapped_agent_row",
                            )
                            mark_input(False, "ignored_right_click")
                        continue
                    index = _entry_at_row(
                        entries, state.selected_index, row, separator + 1, 0,
                        session_top,
                        state.scroll_offset,
                    )
                    trace_mouse_map(
                        mouse_input_id, "sessions", row, mouse_col, index,
                        entries[index] if index is not None else None,
                    )
                    valid_session = (
                        isinstance(mouse_col, int)
                        and index is not None
                        and entries[index].kind == "session"
                        and entries[index].tracked
                    )
                    if valid_session:
                        entry = entries[index]
                        state.focused_region = "sessions"
                        state.add_button_selected = False
                        state.selected_index = index
                        state.selected_target = entry.target
                        state.selected_tracked = True
                        _mouse_cleanup()
                        try:
                            cockpit.show_session_menu(entry.target, mouse_col, row, sidebar_keys)
                        finally:
                            _mouse_mask(False)
                        trace_mouse_decision(
                            mouse_input_id, "open_session_menu", row, mouse_col,
                            target=_trace_target(entry.target),
                        )
                        mark_input(True, "open_session_menu")
                    else:
                        trace_mouse_decision(
                            mouse_input_id, "ignored_right_click", row, mouse_col,
                            reason="unmapped_session_row",
                        )
                        mark_input(False, "ignored_right_click")
                    continue
                if (
                    row == 0
                    and add_col is not None
                    and isinstance(mouse_col, int)
                    and 0 <= mouse_col < stdscr.getmaxyx()[1]
                    and mouse_col >= add_col
                ):
                    if _mouse_activates(mouse_state):
                        if state.add_view is None:
                            _open_add(state, poller.snapshot)
                            decision = "open_add"
                        else:
                            _add_back(state)
                            decision = "activate_add_back"
                        sync_cursor()
                        rebuild()
                        trace_mouse_decision(
                            mouse_input_id, decision, row, mouse_col,
                        )
                        mark_input(True, decision)
                    else:
                        trace_mouse_decision(
                            mouse_input_id, "ignored_add_button", row, mouse_col,
                            reason="not_activation",
                        )
                        mark_input(False, "ignored_add_button")
                    continue
                else:
                    if separator < row < footer_top and state.add_view is None and agent_entries:
                        index = _entry_at_row(
                            agent_entries, state.agent_selected_index, row, footer_top + 1, 0,
                            separator + 1, state.agent_scroll_offset,
                        )
                        trace_mouse_map(
                            mouse_input_id, "agents", row, mouse_col, index,
                            agent_entries[index] if index is not None else None,
                        )
                        if index is None:
                            trace_mouse_decision(
                                mouse_input_id, "empty_row", row, mouse_col,
                                region="agents",
                            )
                            mark_input(False, "empty_row")
                            continue
                        state.focused_region = "agents"
                        state.agent_selected_index = index
                        entry = agent_entries[index]
                        state.selected_agent_key = (entry.pane_target, entry.agent_id) if entry.pane_target and entry.agent_id else None
                        if _mouse_activates(mouse_state) and entry.kind == "order":
                            priority, session = _ORDER_WORDS["priority"], _ORDER_WORDS["session"]
                            priority_start = 1 + len(_ORDER_GAP)  # one-cell pointer, see _entry_lines
                            session_start = priority_start + _cell_width(priority) + len(_ORDER_GAP)
                            decision = "ignored_order_click"
                            if isinstance(mouse_col, int):
                                if priority_start <= mouse_col < priority_start + _cell_width(priority):
                                    state.agent_scroll_offset = None
                                    state.agent_ordering = "priority"
                                    rebuild()
                                    decision = "change_order"
                                elif session_start <= mouse_col < session_start + _cell_width(session):
                                    state.agent_scroll_offset = None
                                    state.agent_ordering = "session"
                                    rebuild()
                                    decision = "change_order"
                            trace_mouse_decision(
                                mouse_input_id, decision, row, mouse_col,
                                region="agents", ordering=state.agent_ordering,
                            )
                            mark_input(decision == "change_order", decision)
                            continue
                        if _mouse_activates(mouse_state) and entry.pane_target:
                            dispatch(
                                Effect("switch_pane", entry.pane_target, message=entry.agent_id or ""),
                                input_id,
                            )
                            trace_mouse_decision(
                                mouse_input_id, "activate", row, mouse_col,
                                region="agents", target=_trace_target(entry.target),
                            )
                            mark_input(True, "activate")
                        else:
                            trace_mouse_decision(
                                mouse_input_id, "select", row, mouse_col,
                                region="agents", target=_trace_target(entry.target),
                            )
                            mark_input(True, "select")
                        continue
                    index = _entry_at_row(
                        entries, state.selected_index, row, separator + 1, 0,
                        session_top,
                        state.scroll_offset,
                    )
                    trace_mouse_map(
                        mouse_input_id, "sessions", row, mouse_col, index,
                        entries[index] if index is not None else None,
                    )
                    if index is None:
                        trace_mouse_decision(
                            mouse_input_id, "empty_row", row, mouse_col,
                            region="sessions",
                        )
                        mark_input(False, "empty_row")
                        continue
                    state.focused_region = "sessions"
                    state.add_button_selected = False
                    state.selected_index = index
                    state.selected_target = entries[index].target
                    state.selected_tracked = entries[index].tracked
                    if (
                        _mouse_activates(mouse_state)
                        and entries[index].tracked
                        and _move_handle_hit(mouse_col, stdscr.getmaxyx()[1])
                        and entries[index].target
                    ):
                        start_move(entries[index].target)
                        trace_mouse_decision(
                            mouse_input_id, "move_handle", row, mouse_col,
                            target=_trace_target(entries[index].target),
                        )
                        mark_input(True, "move_handle")
                        continue
                    if _mouse_activates(mouse_state):
                        key = curses.KEY_ENTER
                        trace_mouse_decision(
                            mouse_input_id, "activate", row, mouse_col,
                            region="sessions", target=_trace_target(entries[index].target),
                        )
                        mark_input(True, "activate")
                    else:
                        trace_mouse_decision(
                            mouse_input_id, "select", row, mouse_col,
                            region="sessions", target=_trace_target(entries[index].target),
                        )
                        mark_input(True, "select")
                        continue
            if key in (27, 3) and state.move_source is not None:
                cancel_move()
                mark_input(True, "escape")
                continue
            if state.add_view == "search":
                if key in (27, 3):
                    _add_back(state)
                    sync_cursor()
                    rebuild()
                    mark_input(True, "escape")
                    continue
                if _search_key(state, key, poller.snapshot):
                    rebuild()
                    mark_input(True, "filter_edit")
                    continue
            if key in (27, 3) and state.add_view is not None:
                _add_back(state)
                sync_cursor()
                rebuild()
                mark_input(True, "escape")
                continue
            selectable = _selectable(entries)
            effect: Effect | None = None
            if key in (ord(sidebar_keys["resize_inc"]), ord(sidebar_keys["resize_dec"])):
                state.agent_percentage = max(
                    0,
                    min(
                        100,
                        state.agent_percentage + (
                            agent_panel_resize_step if key == ord(sidebar_keys["resize_inc"]) else -agent_panel_resize_step
                        ),
                    ),
                )
                mark_layout_dirty()
                mark_input(True, "resize_panel")
            elif not compact and state.focused_region == "agents" and key in (curses.KEY_LEFT, curses.KEY_RIGHT) and state.agent_selected_index == 0:
                state.agent_scroll_offset = None
                state.agent_ordering = "session" if state.agent_ordering == "priority" else "priority"
                rebuild()
                mark_input(True, "change_order")
            elif state.focused_region == "agents" and key in (curses.KEY_DOWN, ord(sidebar_keys["navigate_down"])) and agent_entries:
                state.agent_scroll_offset = None
                mark_layout_dirty()
                state.agent_selected_index = (state.agent_selected_index + 1) % len(agent_entries)
                if compact and agent_entries[state.agent_selected_index].kind == "order" and len(agent_entries) > 1:
                    state.agent_selected_index = 1
                entry = agent_entries[state.agent_selected_index]
                state.selected_agent_key = (entry.pane_target, entry.agent_id) if entry.pane_target and entry.agent_id else None
                mark_input(True, "navigate")
            elif state.focused_region == "agents" and key in (curses.KEY_UP, ord(sidebar_keys["navigate_up"])) and agent_entries:
                state.agent_scroll_offset = None
                mark_layout_dirty()
                state.agent_selected_index = (state.agent_selected_index - 1) % len(agent_entries)
                if compact and agent_entries[state.agent_selected_index].kind == "order" and len(agent_entries) > 1:
                    state.agent_selected_index = len(agent_entries) - 1
                entry = agent_entries[state.agent_selected_index]
                state.selected_agent_key = (entry.pane_target, entry.agent_id) if entry.pane_target and entry.agent_id else None
                mark_input(True, "navigate")
            elif state.focused_region == "agents" and key in (10, 13, curses.KEY_ENTER):
                if agent_entries:
                    entry = agent_entries[state.agent_selected_index]
                    if entry.pane_target:
                        effect = Effect("switch_pane", entry.pane_target, message=entry.agent_id or "")
            elif state.focused_region == "agents" and key == ord(sidebar_keys["kill"]):
                if agent_entries:
                    entry = agent_entries[state.agent_selected_index]
                    if entry.kind == "agent" and entry.pane_target:
                        if actions.busy:
                            show_status("another action is still running", "agents")
                        else:
                            confirmation = read_prompt(
                                f"kill {entry.label} in {entry.pane_target.target.format()}? y/N",
                                state.add_view == "search",
                                row=_agent_prompt_row(
                                    stdscr,
                                    footer_height,
                                    agent_entries,
                                    state.agent_percentage,
                                    state.add_view == "search",
                                    entries,
                                ),
                            )
                            rendered = None
                            if confirmation.key_code == ord("y"):
                                effect = Effect(
                                    "kill_agent",
                                    entry.pane_target,
                                    message=entry.label,
                                    agent_id=entry.agent_id or "",
                                )
            elif state.focused_region == "agents" and key in (ord(sidebar_keys["remove"]), ord(sidebar_keys["move_up"]), ord(sidebar_keys["move_down"])):
                effect = Effect("status", message="agent panes are automatic")
            elif key in (curses.KEY_DOWN, ord(sidebar_keys["navigate_down"])) and (selectable or state.add_view is not None):
                state.scroll_offset = None
                mark_layout_dirty()
                if state.add_button_selected:
                    if selectable:
                        state.add_button_selected = False
                        state.selected_index = selectable[0]
                        state.selected_target = entries[state.selected_index].target
                        state.selected_tracked = entries[state.selected_index].tracked
                elif not selectable:
                    state.add_button_selected = True
                else:
                    state.selected_index = selectable[(selectable.index(state.selected_index) + 1) % len(selectable)]
                    state.selected_target = entries[state.selected_index].target
                    state.selected_tracked = entries[state.selected_index].tracked
                mark_input(True, "navigate")
            elif key in (curses.KEY_UP, ord(sidebar_keys["navigate_up"])) and (selectable or state.add_view is not None):
                state.scroll_offset = None
                mark_layout_dirty()
                if state.add_view is not None:
                    if not state.add_button_selected and (not selectable or state.selected_index == selectable[0]):
                        state.add_button_selected = True
                    elif not state.add_button_selected:
                        state.selected_index = selectable[(selectable.index(state.selected_index) - 1) % len(selectable)]
                        state.selected_target = entries[state.selected_index].target
                        state.selected_tracked = entries[state.selected_index].tracked
                elif state.selected_index == selectable[0] and not state.add_button_selected:
                    state.add_button_selected = True
                elif state.add_button_selected:
                    state.add_button_selected = False
                    state.selected_index = selectable[-1]
                    state.selected_target = entries[state.selected_index].target
                    state.selected_tracked = entries[state.selected_index].tracked
                else:
                    state.selected_index = selectable[(selectable.index(state.selected_index) - 1) % len(selectable)]
                    state.selected_target = entries[state.selected_index].target
                    state.selected_tracked = entries[state.selected_index].tracked
                mark_input(True, "navigate")
            elif key == ord(sidebar_keys["move_up"]):
                if actions.blocks_favorite_changes:
                    show_status("another action is still changing sessions")
                else:
                    effect = _transition(state, "move_session_up")
            elif key == ord(sidebar_keys["move_down"]):
                if actions.blocks_favorite_changes:
                    show_status("another action is still changing sessions")
                else:
                    effect = _transition(state, "move_session_down")
            elif key == ord(sidebar_keys["rename"]) and state.add_view is None and state.focused_region == "sessions" and entries:
                entry = entries[state.selected_index]
                if entry.kind == "session" and entry.target and entry.tracked:
                    if actions.blocks_favorite_changes:
                        show_status("another action is still changing sessions")
                    elif entry.target not in poller.snapshot.sessions:
                        show_status("Session unavailable; rename a running session")
                    else:
                        _start_rename(state, entry.target)
                        sync_cursor()
                        mark_input(True, "open_rename")
            elif key == ord(sidebar_keys["remove"]) and state.add_view == "location" and entries:
                entry = entries[state.selected_index]
                if entry.kind in ("location", "host_unavailable") and entry.host:
                    confirmed = read_prompt(f"remove host {entry.host}? y/N").key_code == ord("y")
                    rendered = None
                    if confirmed:
                        try:
                            config.remove_host(entry.host)
                        except SystemExit as error:
                            diagnostics.error(error, handling="status", operation="remove_host", input_id=input_id)
                            show_status(str(error))
                        else:
                            show_status(f"removed host {entry.host}")
                    mark_input(True, "remove_host")
            elif key == ord(sidebar_keys["remove"]) and state.add_view is None and entries:
                entry = entries[state.selected_index]
                if entry.kind == "session" and entry.target:
                    if actions.blocks_favorite_changes:
                        show_status("another action is still changing sessions")
                    else:
                        effect = _transition(state, "remove_session", entry.target)
            elif key in (10, 13, curses.KEY_ENTER):
                state.scroll_offset = None
                mark_layout_dirty()
                if state.add_button_selected:
                    state.add_button_selected = False
                    if state.add_view is None:
                        _open_add(state, poller.snapshot)
                    else:
                        _add_back(state)
                    sync_cursor()
                    rebuild()
                    mark_input(True, "activate_add_button")
                    continue
                if not entries:
                    mark_input(False, "empty_view")
                    continue
                entry = entries[state.selected_index]
                if entry.kind == "create":
                    host = state.creation_host or ""
                    target = Target("local", entry.label) if host == "" else Target("ssh", entry.label, host)
                    source = poller.snapshot.remotes.get(host) if host else None
                    status = sessions.LETEE_MISSING if source is not None and source.status == sessions.LETEE_MISSING else ""
                    effect = Effect("create", target, message=status)
                elif entry.kind == "location":
                    _select_location(state, entry.host or "")
                    sync_cursor()
                    rebuild()
                    mark_input(True, "open_session_search")
                    continue
                elif entry.kind == "add_host":
                    _start_add_host(state)
                    sync_cursor()
                    rebuild()
                    mark_input(True, "open_add_host")
                    continue
                elif entry.kind == "host_unavailable":
                    show_status(f"{entry.label}; press {sidebar_keys['remove']} to remove")
                elif entry.target:
                    if entry.status in RETRYING_STATUSES:
                        effect = Effect("show_reconnecting", target=entry.target, message=entry.status)
                    else:
                        effect = _transition(state, "add_switch" if state.add_view == "search" else "switch", entry.target)
            elif key == ord(sidebar_keys["kill"]):
                if not entries:
                    continue
                entry = entries[state.selected_index]
                if entry.kind != "session" or not entry.target:
                    continue
                if entry.target not in poller.snapshot.sessions:
                    show_status(f"Session unavailable; press {sidebar_keys['remove']} to remove")
                    continue
                if read_prompt(f"kill {entry.target.format()}? y/N", state.add_view == "search").key_code != ord("y"):
                    continue
                effect = _transition(state, "kill", entry.target)
            if event_burst_safe(event) and not last_event_marked:
                mark_input(False, "ignored_input")
            if effect:
                mark_input(dispatch(effect, input_id), "submit_effect")
                if effect.kind in ("switch", "create"):
                    sync_cursor()
                rebuild()
    finally:
        cancel_move()
        actions.close()
        poller.close()
        publisher.close()
        if finder_process is not None:
            # Reap a finished launcher without closing an active popup.
            finder_process.poll()
        _mouse_cleanup()
        debug.flush()


def _maintain_sidebar(stop: threading.Event, pane: str) -> None:
    while not stop.is_set():
        diagnostics.log("layout_repair_attempt", pane=pane)
        try:
            cockpit.repair_layout(pane)
        except (OSError, SystemExit, subprocess.SubprocessError) as error:
            diagnostics.error(error, handling="ignore", operation="layout_repair", pane=pane)
            diagnostics.log(
                "layout_repair_error",
                pane=pane,
                handled=True,
                error_type=type(error).__name__,
            )
        except BaseException as error:
            diagnostics.error(error, handling="reraise", operation="layout_repair", pane=pane)
            diagnostics.log(
                "layout_repair_error",
                pane=pane,
                handled=False,
                error_type=type(error).__name__,
            )
            raise
        stop.wait(LAYOUT_REPAIR_INTERVAL)


def main() -> int:
    stop = threading.Event()
    pane = os.environ.get("TMUX_PANE")
    if pane:
        threading.Thread(
            target=_maintain_sidebar,
            args=(stop, pane),
            daemon=True,
        ).start()
    try:
        while True:
            try:
                curses.wrapper(run)
                return 0
            except KeyboardInterrupt as error:
                diagnostics.error(error, handling="retry", operation="sidebar_wrapper")
    finally:
        stop.set()
        diagnostics.close()
