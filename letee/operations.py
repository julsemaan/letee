"""Server-scoped transactions. Callers submit intent, never hold sessions_lock."""
from __future__ import annotations

from collections.abc import Callable
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Literal

from . import cockpit, config, diagnostics, errors, parking, sessions
from .names import PaneTarget, Target, validate_session_name


@dataclass(frozen=True)
class Effect:
    kind: Literal[
        "switch", "switch_pane", "add_switch", "create", "kill", "kill_agent", "rename",
        "save_favorites", "status", "show_reconnecting", "ensure_created", "show_unavailable",
    ]
    target: Target | PaneTarget | None = None
    favorites: tuple[Target, ...] | None = None
    # Free text: a status message, new session name, show_reconnecting's target status,
    # or LETEE_MISSING on a create that only saves the session and shows the install screen.
    message: str = ""
    automatic: bool = False
    recovery_launch: str | None = field(default=None, compare=False)
    recovery_revision: str = field(default="", compare=False)
    navigation_current: Callable[[], bool] | None = field(default=None, compare=False, repr=False)
    agent_id: str = ""
    attach_command: str | Callable[[], str] | None = None
    destination: dict[str, str] | None = None
    favorite_move: tuple[Target, Target] | None = None
    previous_favorites: tuple[Target, ...] | None = None
    launch_id: str | None = field(default=None, compare=False)
    target_revision: str | None = field(default=None, compare=False)
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex, compare=False)
    track: bool = True


@dataclass(frozen=True)
class EffectResult:
    effect: Effect
    favorites: tuple[Target, ...]
    error: str = ""
    stale_navigation: bool = False
    action_id: str | None = None
    input_id: str | None = None
    partial_success: bool = False
    reset_matched: bool = False
    completed_at: float | None = field(default=None, compare=False)
    launch_id: str | None = None


def _state() -> dict:
    return config.load_operations()


def launch_identity() -> str:
    return _state()["launch"]


def capture(effect: Effect) -> Effect:
    """Capture before queueing automatic work, not after waiting for the lock."""
    if effect.automatic and (effect.launch_id is None or effect.target_revision is None):
        state = _state()
        target = effect.target.target if isinstance(effect.target, PaneTarget) else effect.target
        revision = state.get("revisions", {}).get(target.format(), "") if target else ""
        return replace(effect, launch_id=state["launch"] if effect.launch_id is None else effect.launch_id,
                       target_revision=revision if effect.target_revision is None else effect.target_revision)
    return effect


def _advance(state: dict, invalidated: Target | None = None, explicit: Target | None = None, *, new_launch: bool = True) -> None:
    original = state
    state = {**state, "revisions": dict(state.get("revisions", {})), "invalidated": list(state["invalidated"])}
    if new_launch:
        state["launch"] = uuid.uuid4().hex
    if invalidated is not None:
        state.setdefault("revisions", {})[invalidated.format()] = uuid.uuid4().hex
        if invalidated.format() not in state["invalidated"]:
            state["invalidated"].append(invalidated.format())
    if explicit is not None:
        state.setdefault("revisions", {})[explicit.format()] = uuid.uuid4().hex
        if explicit.format() in state["invalidated"]:
            state["invalidated"].remove(explicit.format())
    config.save_operations(state)
    original.update(state)
    if invalidated and invalidated.host:
        parking.invalidate(invalidated)


def is_current(result: EffectResult) -> bool:
    return result.launch_id is None or result.launch_id == launch_identity()


def renamed_target(effect: Effect) -> Target | None:
    if effect.kind != "rename" or not isinstance(effect.target, Target):
        return None
    return Target(effect.target.kind, validate_session_name(effect.message), effect.target.host)


def planned_favorites(effect: Effect, favorites: tuple[Target, ...]) -> tuple[Target, ...]:
    if (effect.kind == "add_switch" or (effect.kind == "create" and effect.track)) and isinstance(effect.target, Target):
        return favorites if effect.target in favorites else (*favorites, effect.target)
    if effect.kind == "kill" and isinstance(effect.target, Target):
        return tuple(target for target in favorites if target != effect.target)
    if effect.kind == "rename":
        renamed = renamed_target(effect)
        if renamed is not None:
            return tuple(dict.fromkeys(renamed if target == effect.target else target for target in favorites))
    if effect.kind == "save_favorites":
        if isinstance(effect.target, Target):
            return tuple(target for target in favorites if target != effect.target)
        if effect.favorite_move is not None:
            source, destination = effect.favorite_move
            if source in favorites and destination in favorites:
                planned = list(favorites)
                index = planned.index(destination)
                planned.remove(source)
                planned.insert(index, source)
                return tuple(planned)
    return favorites


def effect_error(effect: Effect, error: BaseException) -> str:
    if isinstance(error, subprocess.TimeoutExpired):
        target = effect.target.target if isinstance(effect.target, PaneTarget) else effect.target
        return f"{effect.kind}{f' {target.format()}' if isinstance(target, Target) else ''} timed out"
    if isinstance(error, subprocess.CalledProcessError):
        return (error.stderr or error.stdout or "").strip() or f"exit status {error.returncode}"
    if isinstance(error, OSError):
        return error.strerror or str(error)
    message = str(error)
    if effect.kind == "kill_agent" and message.startswith("kill agent "):
        _, separator, reason = message.partition(" failed: ")
        if separator:
            return reason
        if message.endswith(" timed out"):
            return "timed out"
    return message


def installs_letee(effect: Effect) -> bool:
    return effect.kind == "create" and effect.message == sessions.LETEE_MISSING


def needs_remote_recovery(effect: Effect) -> bool:
    if installs_letee(effect):
        return False
    target = effect.target.target if isinstance(effect.target, PaneTarget) else effect.target
    if isinstance(target, Target) and effect.kind != "create":
        try:
            validate_session_name(target.session)
        except SystemExit:
            return False
    return (effect.recovery_launch is None and isinstance(target, Target)
            and target.kind == "ssh" and effect.attach_command is None
            and effect.kind in ("switch", "switch_pane", "add_switch", "create", "ensure_created")
            and config.load_session_restore())


def perform(effect: Effect, favorites: tuple[Target, ...] = (), *, raise_errors: bool = False) -> EffectResult:
    if effect.kind == "status":
        return EffectResult(effect, favorites)
    effect = capture(effect)
    fallback = effect.previous_favorites if effect.previous_favorites is not None else favorites
    remote_exists = False
    try:
        recovery = needs_remote_recovery(effect)
        inline_remote = (recovery and not effect.automatic and isinstance(effect.target, Target)
                         and effect.kind in ("switch", "add_switch"))
        if (recovery and not effect.automatic and isinstance(effect.target, PaneTarget)
                and parking.candidate(effect.target.target)):
            recovery = False
        if recovery and not inline_remote:
            target = effect.target.target if isinstance(effect.target, PaneTarget) else effect.target
            validate_session_name(target.session)
            with config.sessions_lock():
                state = _state()
                if effect.navigation_current is not None and not effect.navigation_current():
                    return EffectResult(effect, tuple(config.load_sessions()), stale_navigation=True)
                if not effect.automatic:
                    _advance(state, explicit=target)
                else:
                    revision = state.get("revisions", {}).get(target.format(), "")
                    if (effect.launch_id != state["launch"] or effect.target_revision != revision
                            or target.format() in state["invalidated"]
                            or (effect.kind != "ensure_created" and cockpit.current_target() != target)):
                        return EffectResult(effect, tuple(config.load_sessions()), stale_navigation=True)
                    deadline = cockpit.startup_deadline(target)
                    if (deadline is not None and time.monotonic() < deadline
                            and not cockpit.attachment_failed(target, state["launch"])):
                        return EffectResult(effect, tuple(config.load_sessions()), stale_navigation=True)
                    if effect.kind == "ensure_created" and target not in config.load_sessions() and cockpit.current_target() != target:
                        return EffectResult(effect, tuple(config.load_sessions()), stale_navigation=True)
                effect = replace(effect, recovery_launch=state["launch"],
                                 recovery_revision=state.get("revisions", {}).get(target.format(), ""))
            remote = sessions.remote_state(target)
            remote_exists = remote.ready and remote.session_exists
            with config.sessions_lock():
                state = _state()
                if (effect.recovery_launch != state["launch"]
                        or effect.recovery_revision != state.get("revisions", {}).get(target.format(), "")
                        or (effect.navigation_current is not None and not effect.navigation_current())
                        or (effect.automatic and effect.kind != "ensure_created"
                            and cockpit.current_target() != target)):
                    return EffectResult(effect, tuple(config.load_sessions()), stale_navigation=True)
                if not remote.ready:
                    if not effect.automatic and effect.kind != "ensure_created":
                        cockpit.switch_reconnecting(target, "restoring…", launch_id=state["launch"])
                    elif effect.automatic and cockpit.current_target() == target:
                        cockpit.show_reconnecting(target, "restoring…")
            restore_outcome = sessions.RestoreOutcome() if remote.ready else sessions.restore_remote(target)
        with config.sessions_lock():
            favorites = tuple(config.load_sessions())
            fallback = favorites
            state = _state()
            if effect.navigation_current is not None and not effect.navigation_current():
                return EffectResult(effect, favorites, stale_navigation=True, launch_id=state["launch"])
            if effect.recovery_launch is not None:
                target = effect.target.target if isinstance(effect.target, PaneTarget) else effect.target
                if (effect.recovery_launch != state["launch"] or
                        effect.recovery_revision != state.get("revisions", {}).get(target.format(), "")):
                    return EffectResult(effect, favorites, stale_navigation=True, launch_id=effect.recovery_launch)
                token = sessions.remote_restore_prepared.set(True)
                try:
                    result = _perform_unlocked(effect, favorites, state, raise_errors=raise_errors,
                                               remote_exists=remote_exists)
                    if result.error and cockpit.current_target() == target:
                        cockpit.show_unavailable(target)
                    if restore_outcome and restore_outcome.error and not result.error:
                        result = replace(result, error=f"Remote restore failed: {restore_outcome.error}", partial_success=True)
                    return result
                finally:
                    sessions.remote_restore_prepared.reset(token)
            return _perform_unlocked(effect, favorites, state, raise_errors=raise_errors,
                                     inline_remote=inline_remote)
    except (Exception, SystemExit) as error:
        if effect.recovery_launch is not None and cockpit.current_target() == target:
            cockpit.show_unavailable(target)
        diagnostics.error(error, handling="reraise" if raise_errors else "status", operation="perform_effect", effect=effect.kind)
        if raise_errors:
            raise
        return EffectResult(effect, fallback, effect_error(effect, error), launch_id=launch_identity())


def _show_reconnecting(state: dict, target: Target, status: str) -> None:
    """Navigate to target's reconnecting screen; a status screen has no attachment to wait for."""
    _advance(state, explicit=target)
    cockpit.switch_reconnecting(target, status, launch_id=state["launch"])
    deadline = cockpit.startup_deadline(target)
    if deadline is not None:
        cockpit.clear_startup(target, deadline)


def _perform_unlocked(
    effect: Effect, favorites: tuple[Target, ...], state: dict, *,
    raise_errors: bool = False, remote_exists: bool = False, inline_remote: bool = False,
) -> EffectResult:
    target = effect.target.target if isinstance(effect.target, PaneTarget) else effect.target
    planned = favorites
    partial = reset = False
    def result(error: str = "", stale: bool = False) -> EffectResult:
        return EffectResult(effect, planned, error, stale_navigation=stale,
                            partial_success=partial, reset_matched=reset, launch_id=state["launch"],
                            completed_at=time.monotonic())
    try:
        if effect.automatic:
            revision = state.get("revisions", {}).get(target.format(), "") if target else ""
            if (effect.launch_id != state["launch"] or effect.target_revision != revision
                    or (target is not None and target.format() in state["invalidated"])):
                return result(stale=True)
            if effect.kind == "ensure_created":
                if target not in favorites and target != cockpit.current_target():
                    return result(stale=True)
            elif target != cockpit.current_target():
                return result(stale=True)
            if isinstance(target, Target):
                deadline = cockpit.startup_deadline(target)
                if (deadline is not None and time.monotonic() < deadline
                        and not cockpit.attachment_failed(target, state["launch"])):
                    return result(stale=True)
        legacy_attach = False
        if (effect.kind in ("switch", "add_switch", "switch_pane", "create")
                and isinstance(effect.target, Target) and effect.attach_command is None):
            try:
                validate_session_name(target.session)
            except SystemExit:
                if effect.kind == "create":
                    raise
                sessions.require_existing(target)
                legacy_attach = True
        planned = planned_favorites(effect, favorites)
        if effect.kind in ("switch", "add_switch", "switch_pane", "create") and isinstance(target, Target):
            if installs_letee(effect):
                # Discovery creates the session once letee is installed.
                if planned != favorites:
                    config.save_sessions(list(planned))
                _show_reconnecting(state, target, sessions.LETEE_MISSING)
                return result()
            if effect.kind == "create":
                if effect.recovery_launch is None:
                    sessions.create(target)
                elif not remote_exists:
                    sessions.ensure_created(target)
            if planned != favorites:
                config.save_sessions(list(planned))
            # Ensure creation under the lock; delayed pane commands must not recreate renamed targets.
            # Automatic preparation must leave the current overlay in place on failure.
            command = effect.attach_command
            if legacy_attach:
                command = sessions.attach_command(target, attach_only=True)
            elif inline_remote:
                def prepare():
                    return sessions.attach_command(target, attach_only=True, require_ready=True)
                command = prepare if sessions.warm_master(target.host) else prepare()
            elif effect.automatic or effect.recovery_launch is not None:
                if not remote_exists and effect.kind != "create":
                    sessions.ensure_created(target)
                command = (sessions.pane_attach_command(effect.target) if isinstance(effect.target, PaneTarget)
                           else sessions.attach_command(target, attach_only=True))
            if effect.automatic and cockpit.current_target() != target:
                return result(stale=True)
            _advance(state, explicit=None if effect.automatic else target)
            options = {}
            if effect.destination:
                options["destination"] = effect.destination
            if target.host and (effect.automatic or effect.kind == "create" or legacy_attach) and sessions.warm_master(target.host):
                options["reuse"] = False
            if isinstance(effect.target, PaneTarget):
                if target.host and not effect.destination:
                    options["destination"] = cockpit.destination_fields(effect.target)
                cockpit.switch(target, command if command is not None else lambda: sessions.pane_attach_command(effect.target),
                               effect.agent_id or effect.message, launch_id=state["launch"], **options)
            else:
                cockpit.switch(target, command if command is not None else lambda: sessions.attach_command(target), launch_id=state["launch"], **options)
        elif effect.kind == "ensure_created" and isinstance(target, Target):
            if not remote_exists:
                sessions.ensure_created(target)
        elif effect.kind == "kill_agent" and isinstance(effect.target, PaneTarget):
            sessions.kill_agent(effect.target)
        elif effect.kind == "rename" and isinstance(target, Target):
            if target not in favorites:
                raise SystemExit(f"Session not tracked: {target.format()}")
            renamed = renamed_target(effect)
            active = cockpit.current_target() == target
            sessions.rename(target, renamed.session)
            partial = True
            try:
                try:
                    _advance(state, invalidated=target, explicit=renamed, new_launch=active)
                finally:
                    cockpit.rename_target(target, renamed)
                if active:
                    cockpit.switch(renamed, lambda: sessions.attach_command(renamed, attach_only=True), launch_id=state["launch"])
            finally:
                config.save_sessions(list(planned))
        elif effect.kind == "kill" and isinstance(target, Target):
            active = cockpit.current_target() == target
            if active:
                cockpit.set_expected_right_pane_death(target)
            try:
                sessions.kill(target)
            except (SystemExit, OSError, subprocess.SubprocessError) as error:
                diagnostics.error(error, handling="reraise", operation="kill_session")
                if active:
                    cockpit.resolve_expected_right_pane_death(target, False)
                raise
            partial = True
            try:
                try:
                    _advance(state, invalidated=target, new_launch=active)
                finally:
                    if active:
                        cockpit.resolve_expected_right_pane_death(target, True)
                    else:
                        reset = cockpit.reset_to_help(target)
            finally:
                config.save_sessions(list(planned))
        elif effect.kind == "save_favorites":
            active = isinstance(target, Target) and cockpit.current_target() == target
            config.save_sessions(planned)
            partial = True
            if isinstance(target, Target):
                try:
                    _advance(state, invalidated=target, new_launch=active)
                finally:
                    if active:
                        reset = cockpit.reset_to_help(target)
        elif effect.kind == "show_reconnecting" and not effect.automatic and isinstance(target, Target):
            _show_reconnecting(state, target, effect.message)
        elif effect.kind in ("show_reconnecting", "show_unavailable") and isinstance(target, Target):
            deadline = cockpit.startup_deadline(target)
            if effect.kind == "show_reconnecting":
                cockpit.show_reconnecting(target, effect.message)
            else:
                cockpit.show_unavailable(target)
            if deadline is not None:
                cockpit.clear_startup(target, deadline)
    except (SystemExit, OSError, subprocess.SubprocessError) as error:
        diagnostics.error(error, handling="reraise" if raise_errors else "status", operation="perform_effect", effect=effect.kind)
        diagnostics.log("effect_error", effect=effect.kind, error_type=type(error).__name__)
        if raise_errors:
            raise
        if effect.kind == "save_favorites" and not partial:
            planned = favorites
        return result(effect_error(effect, error))
    return result()


def navigate(
    target: Target | PaneTarget | None = None, *, slot: int | None = None,
    attach_command: str | Callable[[], str] | None = None, agent_id: str = "",
    session_id: str = "", socket_path: str = "", window_id: str = "",
    blocking: bool = True, cancelled: Callable[[], bool] | None = None,
) -> None:
    with config.sessions_lock(blocking=blocking) as acquired:
        if not acquired:
            raise errors.TransientError("Session operations are busy")
        destination = None
        session = target.target if isinstance(target, PaneTarget) else target
        if session_id:
            pane = target if isinstance(target, PaneTarget) else None
            destination = dict(session_id=session_id, socket_path=socket_path,
                               window_id=pane.window_id if pane else window_id, pane_id=pane.pane_id if pane else "")
            if attach_command is not None and parking.candidate(session):
                # The relay checks these IDs before releasing input. If it dies before
                # commit, the cold fallback still needs a live membership check.
                prepared = attach_command
                def checked_command():
                    sessions.validate_destination(session, **destination)
                    return prepared() if callable(prepared) else prepared
                attach_command = checked_command
            else:
                sessions.validate_destination(session, **destination)
        if cancelled is not None and cancelled():
            return
        if slot is not None:
            favorites = config.load_sessions()
            if slot > len(favorites):
                raise SystemExit(f"No session in slot {slot}")
            target = favorites[slot - 1]
        cockpit.require_cockpit()
        effect = Effect("switch_pane" if isinstance(target, PaneTarget) else "switch", target,
                        attach_command=attach_command, agent_id=agent_id, destination=destination if session and session.host else None)
        favorites, state = tuple(config.load_sessions()), _state()
        if cancelled is not None and cancelled():
            return
        if not needs_remote_recovery(effect):
            with errors.committing():
                _perform_unlocked(effect, favorites, state, raise_errors=True)
            return
    with errors.committing():
        _report(perform(effect, raise_errors=True))


def create_and_switch(target: Target) -> None:
    effect = Effect("create", target, track=False)
    if needs_remote_recovery(effect):
        cockpit.require_cockpit()
        _report(perform(effect, raise_errors=True))
        return
    with config.sessions_lock():
        sessions.create(target)
        cockpit.require_cockpit()
        _perform_unlocked(Effect("switch", target), tuple(config.load_sessions()), _state(), raise_errors=True)


def _report(result: EffectResult) -> None:
    # With raise_errors=True, only nonfatal errors (a failed restore before a successful fallback) get here.
    if result.error:
        print(f"letee: {result.error}", file=sys.stderr)


def kill(target: Target) -> None:
    perform(Effect("kill", target), raise_errors=True)


def rename(target: Target, name: str) -> None:
    perform(Effect("rename", target, message=name), raise_errors=True)


def synchronize_target() -> Target | None:
    with config.sessions_lock():
        return cockpit.current_target(repair=True)


def reconcile_cache() -> None:
    with config.sessions_lock():
        parking.reconcile()


def sample_target(*, synchronize: bool = False, cached_target: Target | None = None):
    """Read markers and their identity together, outside any launch's preparation window."""
    with config.sessions_lock():
        state = _state()
        launch_id = state["launch"]
        current = cockpit.current_target(repair=True) if synchronize else None
        status = cockpit.status_snapshot()
        target = current if synchronize else (status.current_target if status else None)
        if not synchronize and target is None:
            target = cached_target
        if target is not None and target.format() in state["invalidated"]:
            target = None
        deadline = cockpit.startup_deadline(target) if target else None
        if status is not None and target is not None:
            status = replace(status, attachment_failed=cockpit.attachment_failed(target, launch_id))
        return launch_id, status, target, deadline


def clear_startup(target: Target, deadline: float, launch_id: str | None = None) -> bool:
    try:
        with config.sessions_lock():
            if launch_id is None or launch_id == launch_identity():
                cockpit.clear_startup(target, deadline, launch_id)
    except (OSError, SystemExit, subprocess.SubprocessError):
        # The next discovery observation can retry cleanup.
        return False
    return True


def tracking_snapshot(revision):
    with config.sessions_lock(blocking=False) as acquired:
        if acquired:
            current = config.sessions_revision()
            if current != revision:
                return current, tuple(config.load_sessions())
    return None
