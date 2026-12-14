"""Park live relays in detached windows of this cockpit's tmux session."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
import hashlib
import re
import sys
import time

from . import config, diagnostics, sessions, tmux
from .names import Target, parse_target
from .warm_relay import control

FORMAT = '\t'.join('#{' + name + '}' for name in (
    'window_name', '@letee_cockpit', '@letee_sidebar_pane', '@letee_right_pane', 'pane_id',
    'pane_pid', 'pane_dead', '@letee_attachment_generation', '@letee_attachment_id',
    '@letee_attachment_target', '@letee_cache', '@letee_used', 'pane_width', 'pane_height',
)) + '\t.'
# tmux next-3.9 shows popups as floating panes in the cockpit window, and {right} can resolve to one.
TILED = '#{!=:#{pane_floating_flag},1}'
RIGHT = f'#{{&&:{TILED},#{{pane_at_right}}}}'


@dataclass(frozen=True)
class Entry:
    pane: str
    attachment: str
    target: str
    key: str
    used: int
    pid: str
    width: int = 0
    height: int = 0


def snapshot(rows, entries: list[Entry]) -> str | None:
    members = set()
    left = right = ''
    for row in rows:
        fields = row.split('\t')
        if len(fields) != 15 or fields[1] != '1':
            continue
        window, _, left, right, pane, pid, dead, generation, attachment, target, cache, used, width, height, _ = fields
        if window == tmux.WINDOW:
            members.add(pane)
            if pane != right:
                continue
        elif window != 'letee-park':
            continue
        if (cache and pid.isdecimal() and pid == generation and dead == '0'
                and re.fullmatch('[a-f0-9]{32}', attachment) and target.startswith('ssh:')):
            entries.append(Entry(pane, attachment, target, cache, int(used) if used.isdecimal() else 0,
                                 pid, int(width), int(height)))
    return right if left != right and {left, right} == members else None


def rows() -> list[str]:
    return tmux.out('list-panes', '-s', '-t', tmux.SESSION, '-f', TILED,
                    '-F', FORMAT, check=False).splitlines()


def key(master: str) -> str:
    if not master:
        return ''
    return settings() + hashlib.sha256(master.encode()).hexdigest()[:32]


def settings() -> str:
    return f'{int(config.load_ssh_image_paste())}{int(config.load_tmux_config_overlay())}:'


def candidate(target: Target) -> bool:
    if not target.host or not (master := sessions.warm_master(target.host)):
        return False
    entries = []
    return bool(snapshot(rows(), entries)) and any(
        e.target == target.format() and e.key == key(master) for e in entries
    )


def victims(entries: list[Entry], incoming: str, total: int, per_host: int) -> list[Entry]:
    counts = Counter([incoming] if incoming else [])
    available = total - bool(incoming)
    evict = []
    for entry in sorted(entries, key=lambda e: e.used, reverse=True):
        if available <= 0 or counts[entry.key] >= per_host:
            evict.append(entry)
        else:
            available -= 1
            counts[entry.key] += 1
    return evict[::-1]


def clear_bell(entry: Entry) -> str:
    return f"set-option -F -t letee @letee_park_bells '#{{s|:{entry.attachment}:||:@letee_park_bells}}'"


def evict(entry: Entry) -> None:
    # A delayed eviction must never touch the visible pane or its successor.
    guard = f'#{{&&:#{{==:#{{window_name}},letee-park}},#{{==:#{{pane_pid}},{entry.pid}}}}}'
    tmux.tmux('if-shell', '-F', '-t', entry.pane, guard, f'{clear_bell(entry)} ; kill-pane -t {entry.pane}', check=False, capture=True)
    diagnostics.log('cache_evicted', attachment_id=entry.attachment, target=entry.target)


def invalidate(target: Target | None = None) -> None:
    entries = []
    right = snapshot(rows(), entries)
    for entry in entries:
        if target is not None and entry.target != target.format():
            continue
        if entry.pane == right:
            control(entry.attachment, 'disable')
            tmux.tmux('set-option', '-pu', '-t', right, '@letee_cache', check=False)
        else:
            evict(entry)


def reconcile(incoming: str = '') -> None:
    """Apply a changed host list or cache policy without interrupting the foreground."""
    entries = []
    right = snapshot(rows(), entries)
    if not right or not entries:
        return
    hosts = set(config.load_hosts()) if config.load_persistent_ssh() else set()
    prefix = settings()
    foreground = incoming
    parked = []
    for entry in entries:
        valid = parse_target(entry.target).host in hosts and entry.key.startswith(prefix)
        if entry.pane == right:
            foreground = incoming or entry.key
            if not valid:
                control(entry.attachment, 'disable')
                tmux.tmux('set-option', '-pu', '-t', right, '@letee_cache', check=False)
        elif valid:
            parked.append(entry)
        else:
            evict(entry)
    for entry in victims(parked, foreground, config.load_remote_session_cache_size(),
                         config.load_remote_session_cache_size_per_host()):
        evict(entry)


def exchange(entries: list[Entry], right: str, target: Target, master: str, launch: str,
             markers, destination: dict[str, str], *, reuse: bool) -> tuple[str, bool]:
    """Gate before swapping. Only release a promoted relay after checking the committed slot."""
    incoming = key(master)
    hosts = set(config.load_hosts()) if config.load_persistent_ssh() else set()
    prefix = settings()
    outgoing = hit = None
    parked = []
    for entry in entries:
        valid = parse_target(entry.target).host in hosts and entry.key.startswith(prefix)
        if reuse and valid and entry.target == target.format() and entry.key == incoming and hit is None:
            hit = entry
        elif entry.pane == right:
            if valid and entry.target != target.format():
                outgoing = entry
        elif valid and entry.target != target.format():
            parked.append(entry)
        else:
            evict(entry)
    total = config.load_remote_session_cache_size()
    per_host = config.load_remote_session_cache_size_per_host()
    if hit and not control(hit.attachment, 'arm', launch=launch):
        if hit.pane != right:
            evict(hit)
        hit = None
    if outgoing and not control(outgoing.attachment, 'park'):
        outgoing = None
    if outgoing:
        outgoing = replace(outgoing, used=time.monotonic_ns())
        parked.append(outgoing)
    for victim in victims(parked, incoming, total, per_host):
        if victim == outgoing:
            outgoing = None
        else:
            evict(victim)
    if not hit and not outgoing:
        return right, False

    if hit:
        slot = hit.pane
    else:
        try:
            # An empty command creates a special tmux pane that mishandles
            # nested redraws even after respawn. Keep a normal PTY until then.
            slot = tmux.out('new-window', '-d', '-P', '-F', '#{pane_id}', '-t', tmux.SESSION + ':',
                            '-n', 'letee-park', 'exec cat')
            if not re.fullmatch(r'%\d+', slot):
                raise SystemExit('Could not create parking window')
        except BaseException:
            # The outgoing relay is still visible, but its input gate is closed.
            control(outgoing.attachment, 'restore')
            raise
    queue = []
    if slot != right:
        # A new window defaults to the whole terminal. Keep the remote PTY
        # at its visible size while parked, rather than reflowing it twice.
        if outgoing and outgoing.width and outgoing.height:
            queue.append(f'resize-window -t {slot} -x {outgoing.width} -y {outgoing.height}')
        queue.extend([f'swap-pane -Z -s {slot} -t {right}',
                      f'set-option -t letee @letee_right_pane {slot}',
                      f'set-option -p -t {slot} remain-on-exit on'])
        if outgoing:
            queue.extend([f'set-option -p -t {right} @letee_used {outgoing.used}',
                          f'set-option -p -t {right} remain-on-exit off',
                          f'set-window-option -t {right} monitor-bell on'])
        else:
            queue.append(f'kill-pane -t {right}')
    if hit:
        queue.extend([markers(slot), clear_bell(hit), f'select-pane -Z -t {slot}'])
    queue.append(f"list-panes -t {tmux.SESSION}:{tmux.WINDOW} -f '{RIGHT}' "
                 "-F '#{pane_id}\t#{pane_pid}\t#{pane_dead}\t#{@letee_startup_launch}\t#{session_attached}'")
    guard = f'#{{&&:#{{==:#{{window_name}},cockpit}},#{{==:#{{@letee_right_pane}},{right}}}}}'
    if outgoing:
        guard = f'#{{&&:{guard},#{{==:#{{pane_pid}},{outgoing.pid}}}}}'
    if hit:
        window = tmux.WINDOW if slot == right else 'letee-park'
        valid = f'#{{&&:#{{==:#{{window_name}},{window}}},#{{==:#{{pane_pid}},{hit.pid}}}}}'
        queue = [f"if-shell -F -t {slot} '{valid}' {{ {' ; '.join(queue)} }}"]
    try:
        result = tmux.out('if-shell', '-F', '-t', right, guard, ' ; '.join(queue))
        result, _, clients = result.rpartition('\t')
        if result.split('\t')[0] != slot or not clients.isdecimal() or (hit and result != f'{slot}\t{hit.pid}\t0\t{launch}'):
            raise SystemExit('Cockpit changed during promotion')
        if outgoing:
            diagnostics.log('cache_parked', attachment_id=outgoing.attachment, target=outgoing.target)
        if hit:
            diagnostics.log('cache_promoted', attachment_id=hit.attachment, launch_id=launch, right_pane=slot)
            op = 'resume' if int(clients) else 'detach'
            if not control(hit.attachment, op, launch=launch, **destination):
                raise SystemExit('Remote attachment is no longer available')
        return slot, bool(hit)
    except BaseException:
        actual = tmux.out('list-panes', '-t', f'{tmux.SESSION}:{tmux.WINDOW}', '-f', RIGHT, '-F', '#{pane_id}', check=False)
        if actual in (slot, right):
            tmux.tmux('set-option', '-t', tmux.SESSION, '@letee_right_pane', actual, check=False)
        if hit:
            control(hit.attachment, 'shutdown', launch=launch)
        if outgoing and actual == right:
            control(outgoing.attachment, 'shutdown')
        if not hit and actual == right:
            tmux.tmux('kill-pane', '-t', slot, check=False)
        raise


if __name__ == '__main__':
    control(sys.argv[1], sys.argv[2])
