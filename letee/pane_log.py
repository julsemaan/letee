"""Keep each pane's scrollback on disk, capturing only the lines tmux added since the last save.

`history_added` only grows, so the rows pushed into history since the last save are the
bottom `added - previous` rows. `history_generation` changes whenever tmux rewrites the
history (reflow on resize, ED3, clear-history); the log no longer lines up, so the pane is
captured again from scratch. A system tmux without these counters always gets a full capture.

Files live in `<resurrect dir>/panes/`: `<pane_id>.log` (history), `<pane_id>.screen`
(visible rows) and `state.json`. Before a restore they become the per-pane files that
tmux-resurrect replays.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from .config import load_timing

Run = Callable[..., subprocess.CompletedProcess]

_FIELDS = ("pid", "start_time", "pane_id", "history_added", "history_generation", "history_size",
           "history_limit", "alternate_on", "window_activity")
# The target goes last so a tab in a session name cannot shift the other fields.
_FORMAT = "\t".join(f"#{{{field}}}" for field in _FIELDS) + "\t#{session_name}:#{window_index}.#{pane_index}"
# Printed in the same tmux command list as a history capture, so they describe the captured rows.
_COUNTERS = "#{history_added}\t#{history_generation}\t#{history_size}"
# Rows that keep arriving between listing and capture end in a full capture after this many tries.
_ATTEMPTS = 3
# Each capture starts from default attributes, so reset whatever the previous chunk left set.
_RESET = "\x1b[0m"


def _counter(value: str) -> int | None:
    return int(value) if value else None


@dataclass(frozen=True)
class _Pane:
    server: str
    id: str
    added: int | None
    generation: int | None
    history_size: int
    limit: int
    alternate: bool
    activity: int
    target: str

    @classmethod
    def parse(cls, line: str) -> _Pane:
        pid, start, pane_id, added, generation, size, limit, alternate, activity, target = line.split("\t", len(_FIELDS))
        return cls(f"{pid} {start}", pane_id, _counter(added), _counter(generation),
                   int(size), int(limit), alternate == "1", int(activity), target)


def panes_dir(directory: Path) -> Path:
    return directory / "panes"


def _pane_file(directory: Path, pane_id: str, kind: str) -> Path:
    return panes_dir(directory) / f"{pane_id}.{kind}"


def _state_file(directory: Path) -> Path:
    return panes_dir(directory) / "state.json"


def _load_state(directory: Path) -> dict:
    try:
        return json.loads(_state_file(directory).read_text())
    except FileNotFoundError:
        return {"server": None, "panes": {}}


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _tail(text: str, count: int) -> str:
    return "".join(text.splitlines(keepends=True)[-count:]) if count else ""


class _Capture:
    def __init__(self, run: Run, directory: Path):
        self.run = run
        self.directory = directory
        self.timeout = load_timing().session_restore_timeout

    def capture(self, pane: _Pane, *range_args: str, before: tuple[str, ...] = ()) -> str | None:
        result = self.run(*before, "capture-pane", "-epJ", "-t", pane.id, *range_args, timeout=self.timeout)
        return result.stdout if result.returncode == 0 else None

    def screen(self, pane: _Pane) -> str | None:
        text = self.capture(pane)
        return None if text is None else _RESET + text

    def history(self, pane: _Pane, start: str) -> tuple[str, _Pane] | None:
        """Capture history from line `start`, with the pane's counters as of that capture."""
        text = self.capture(pane, "-S", start, "-E", "-1",
                            before=("display-message", "-p", "-t", pane.id, _COUNTERS, ";"))
        if text is None:
            return None
        counters, _, text = text.partition("\n")
        added, generation, size = counters.split("\t")
        current = replace(pane, added=_counter(added), generation=_counter(generation), history_size=int(size))
        return _RESET + text, current

    def new_history(self, pane: _Pane, entry: dict | None) -> tuple[str, bool, _Pane] | None:
        """Return the rows to save, whether they replace the log, and the pane as of the capture."""
        for attempt in range(_ATTEMPTS):
            delta = pane.added - entry["added"] if entry and pane.added is not None else None
            fresh = (delta is None or pane.generation != entry["generation"] or delta > pane.history_size
                     or attempt == _ATTEMPTS - 1)
            rows = pane.history_size if fresh else delta
            if not rows:
                return "", fresh, pane
            # A full capture takes the whole history, including rows that arrived since the listing.
            captured = self.history(pane, "-" if fresh else f"-{rows}")
            if captured is None:
                return None
            text, current = captured
            # The delta came from an older listing; recompute it if rows arrived since.
            if fresh or (current.added, current.generation) == (pane.added, pane.generation):
                return text, fresh, current
            pane = current

    def save_pane(self, pane: _Pane, entry: dict | None) -> dict | None:
        """Bring one pane's files up to date and return its new state, or None if it vanished."""
        log = _pane_file(self.directory, pane.id, "log")
        screen = _pane_file(self.directory, pane.id, "screen")
        captured = self.new_history(pane, entry)
        if captured is None:
            return None
        text, fresh, pane = captured
        if fresh:
            _write_atomic(log, text)
            log_lines = text.count("\n")
            screen.unlink(missing_ok=True)
        else:
            log_lines = entry["log_lines"]
            if text:
                with log.open("a") as handle:
                    handle.write(text)
                log_lines += text.count("\n")
                if log_lines > 2 * pane.limit:
                    _write_atomic(log, _tail(log.read_text(), pane.limit))
                    log_lines = pane.limit
        now = int(time.time())
        if not pane.alternate and (fresh or pane.activity >= entry["at"]):
            text = self.screen(pane)
            if text is None:
                return None
            # Like resurrect, drop trailing empty rows below the cursor.
            _write_atomic(screen, text.rstrip("\n") + "\n")
        return {"added": pane.added, "generation": pane.generation, "log_lines": log_lines,
                "limit": pane.limit, "target": pane.target, "at": now}


def save(run: Run, directory: Path) -> None:
    """Append new scrollback for every pane on the server behind `run(*tmux_args, timeout=...)`."""
    listing = run("list-panes", "-a", "-F", _FORMAT)
    listing.check_returncode()
    panes = [_Pane.parse(line) for line in listing.stdout.splitlines()]
    capture = _Capture(run, directory)
    panes_dir(directory).mkdir(mode=0o700, exist_ok=True)
    previous = _load_state(directory)
    server = panes[0].server if panes else None
    # A restarted server reuses pane ids, so its old logs describe other panes.
    entries = dict(previous["panes"]) if previous["server"] == server else {}
    try:
        for pane in panes:
            entry = capture.save_pane(pane, entries.pop(pane.id, None))
            if entry is not None:
                entries[pane.id] = entry
        live = {pane.id for pane in panes}
        entries = {pane_id: entry for pane_id, entry in entries.items() if pane_id in live}
    finally:
        # Panes not reached keep their old entries, which still match their files; the pane
        # that failed has none, so its next save is a full capture.
        _write_atomic(_state_file(directory), json.dumps({"server": server, "panes": entries}))
    for path in panes_dir(directory).glob("%*"):
        if path.name.split(".")[0] not in entries:
            path.unlink()


def _restore_contents_dir(directory: Path) -> Path:
    return directory / "restore" / "pane_contents"


def prepare_restore(directory: Path) -> None:
    """Write the files resurrect's restore.sh replays into each pane, in place of its archive."""
    # A save from before pane_log has only resurrect's archive, and restore.sh replays it.
    if not _state_file(directory).exists():
        return
    (directory / "pane_contents.tar.gz").unlink(missing_ok=True)
    restore = _restore_contents_dir(directory)
    # An interrupted restore leaves its files behind, and restore.sh would replay them.
    shutil.rmtree(restore, ignore_errors=True)
    for pane_id, entry in _load_state(directory)["panes"].items():
        log = _pane_file(directory, pane_id, "log")
        screen = _pane_file(directory, pane_id, "screen")
        text = _tail(log.read_text(), entry["limit"]) if log.exists() else ""
        if screen.exists():
            text += screen.read_text()
        if text:
            restore.mkdir(parents=True, exist_ok=True)
            (restore / f"pane-{entry['target']}").write_text(text + _RESET)


def forget(directory: Path) -> None:
    """Drop all saved scrollback."""
    shutil.rmtree(panes_dir(directory), ignore_errors=True)
    shutil.rmtree(_restore_contents_dir(directory), ignore_errors=True)
    (directory / "pane_contents.tar.gz").unlink(missing_ok=True)
