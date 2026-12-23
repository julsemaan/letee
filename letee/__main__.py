from __future__ import annotations

import argparse
from pathlib import Path
import os
import shutil
import signal
import stat
import subprocess
import sys

from . import __version__, agents, config, cockpit, diagnostics, open_file, operations, resurrect, sessions, tmux
from .config import ensure_config
from .discovery import discover
from .entrypoint import run_warm
from .names import (
    DEFAULT_SERVER,
    Target,
    legacy_server_socket,
    normalize_server,
    parse_target,
    server_socket,
    validate_server,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="letee")
    parser.add_argument("-L", dest="server", metavar="SERVER", help="select named letee server")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("cockpit", help="launch or attach cockpit")
    sub.add_parser("version", help="show letee version")
    sub.add_parser("paste-image", help="save the laptop clipboard image and print its path")
    open_file.add_arguments(sub.add_parser("open-file", help="open a file link in this window's Neovim"))
    sub.add_parser("sidebar", help=argparse.SUPPRESS)
    sub.add_parser("finder", help=argparse.SUPPRESS)
    sub.add_parser("tmux-path", help=argparse.SUPPRESS)
    install_remote = sub.add_parser("install-remote", help=argparse.SUPPRESS)
    install_remote.add_argument("host")
    install_remote.add_argument("session")
    paste = sub.add_parser("paste-bridge", help=argparse.SUPPRESS)
    paste_sub = paste.add_subparsers(dest="paste_action", required=True)
    paste_prepare = paste_sub.add_parser("prepare")
    paste_prepare.add_argument("key")
    paste_prepare.add_argument("tmux_base_json")
    paste_attach = paste_sub.add_parser("attach")
    paste_attach.add_argument("session")
    paste_attach.add_argument("tmux_base_json")
    paste_attach.add_argument("attach_command")
    resurrect_parser = sub.add_parser("resurrect", help=argparse.SUPPRESS)
    resurrect_parser.add_argument("action", choices=("restore", "save", "forget"))
    resurrect_parser.add_argument("--no-pane-contents", action="store_true")
    sub.add_parser("tmux", help="run letee's tmux with the given arguments", add_help=False)
    sub.add_parser("find-work", help="find a session, window, pane, or agent")
    attachment_exit = sub.add_parser("attachment-exited", help=argparse.SUPPRESS)
    for field in (
        "right_pane", "attachment_id", "generation", "target", "agent_id",
        "switch_id", "exit_status", "exit_signal", "expected_death",
    ):
        attachment_exit.add_argument(field)
    attachment_exit.add_argument("--parent-run-id")
    sub.add_parser("toggle-sidebar", help="collapse/expand cockpit sidebar")
    focus_sidebar = sub.add_parser("focus-sidebar", help="focus/open cockpit sidebar")
    focus_sidebar.add_argument(
        "region",
        nargs="?",
        choices=("sessions", "agents", "add", "remove", "kill", "alert", "previous_agent", "next_agent", "previous_session", "next_session"),
        default="sessions",
    )
    sub.add_parser("init", help="create missing config files")
    sub.add_parser("list", help="list discovered targets")
    sub.add_parser("list-servers", help="list running letee servers")
    sub.add_parser("kill-server", help="kill selected letee server")

    switch = sub.add_parser("switch", help="switch cockpit target")
    switch.add_argument("target")

    switch_star = sub.add_parser("switch-session", help="switch to numbered tracked target")
    switch_star.add_argument("slot", type=int, choices=range(1, 10))

    kill_parser = sub.add_parser("kill", help="kill target tmux session")
    kill_parser.add_argument("target")

    rename_parser = sub.add_parser("rename", help="rename target tmux session")
    rename_parser.add_argument("target")
    rename_parser.add_argument("new_name")

    create = sub.add_parser("create", help="create target then switch")
    create_sub = create.add_subparsers(dest="create_kind", required=True)
    local = create_sub.add_parser("local", help="create local tmux session")
    local.add_argument("session")
    ssh = create_sub.add_parser("ssh", help="create remote tmux session")
    ssh.add_argument("host")
    ssh.add_argument("session")

    agents_parser = sub.add_parser("agents", help="manage coding agent integrations")
    agents_sub = agents_parser.add_subparsers(dest="agents_action", required=True)
    agents_sub.add_parser("install", help="install the agent-status plugin into coding agents on PATH")
    return parser


def _tmux_socket_dir() -> Path:
    root = Path(os.environ.get("TMUX_TMPDIR") or "/tmp").expanduser()
    return root / f"tmux-{os.getuid()}"


def _run_server_tmux(server: str, *args: str) -> subprocess.CompletedProcess[str]:
    timeout = config.load_timing().local_command_timeout
    with diagnostics.operation("cli.server_tmux", server=server, timeout=timeout) as operation:
        result = subprocess.run(
            [tmux.tmux_executable(), "-L", server_socket(server), *args],
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
        operation.fields["returncode"] = result.returncode
        operation.outcome = "completed" if result.returncode == 0 else "nonzero_exit"
        return result


def _run_legacy_tmux(socket_name: str, *args: str) -> subprocess.CompletedProcess[str]:
    # Legacy servers were created by the tmux found on PATH.
    timeout = config.load_timing().local_command_timeout
    with diagnostics.operation("cli.legacy_tmux", timeout=timeout) as operation:
        result = subprocess.run(
            ["tmux", "-L", socket_name, *args],
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
        operation.fields["returncode"] = result.returncode
        operation.outcome = "completed" if result.returncode == 0 else "nonzero_exit"
        return result


def _legacy_socket_present(server: str) -> bool:
    path = _tmux_socket_dir() / legacy_server_socket(server)
    try:
        mode = os.lstat(path).st_mode
    except OSError as error:
        diagnostics.error(error, operation="legacy_socket_probe")
        return False
    return stat.S_ISSOCK(mode)


def _cleanup_legacy_server(server: str) -> None:
    if not _legacy_socket_present(server):
        return
    socket_name = legacy_server_socket(server)
    try:
        marker = _run_legacy_tmux(socket_name, "show-options", "-v", "-t", tmux.SESSION, "@letee_cockpit")
        if marker.returncode != 0:
            diagnostics.error(handling="fallback", operation="legacy_marker_probe", returncode=marker.returncode, server=server)
            return
        if (marker.stdout or "").strip() != "1":
            diagnostics.log("legacy_server_unverified", server=server)
            return
        result = _run_legacy_tmux(socket_name, "kill-server")
        if result.returncode != 0:
            diagnostics.error(handling="ignored", operation="legacy_server_kill", returncode=result.returncode, server=server)
    except (OSError, subprocess.SubprocessError) as error:
        diagnostics.error(error, operation="legacy_server_cleanup")
        return


def _server_attached(server: str) -> bool | None:
    try:
        marker = _run_server_tmux(server, "show-options", "-v", "-t", tmux.SESSION, "@letee_cockpit")
        if marker.returncode != 0:
            diagnostics.error(handling="fallback", operation="server_marker_probe", returncode=marker.returncode, server=server)
            return None
        if (marker.stdout or "").strip() != "1":
            diagnostics.log("server_unverified", server=server)
            return None
        clients = _run_server_tmux(server, "list-clients", "-t", tmux.SESSION, "-F", "#{client_name}")
    except (OSError, subprocess.SubprocessError) as error:
        diagnostics.error(error, operation="server_attached_probe")
        return None
    if clients.returncode != 0:
        diagnostics.error(handling="fallback", operation="server_clients_probe", returncode=clients.returncode, server=server)
        return None
    return bool(clients.stdout.strip())


def list_servers() -> list[tuple[str, bool]]:
    try:
        paths = sorted(_tmux_socket_dir().iterdir(), key=lambda path: path.name)
    except OSError as error:
        diagnostics.error(error, operation="list_server_sockets")
        return []
    servers: list[tuple[str, bool]] = []
    current_socket = server_socket(DEFAULT_SERVER)
    legacy_socket = legacy_server_socket(DEFAULT_SERVER)
    for path in paths:
        if path.name == current_socket:
            server = DEFAULT_SERVER
        elif path.name.startswith(f"{current_socket}-"):
            try:
                server = validate_server(path.name.removeprefix(f"{current_socket}-"))
            except SystemExit as error:
                diagnostics.error(error, handling="ignored", operation="server_name_parse")
                continue
            if server == DEFAULT_SERVER:
                continue
        else:
            if path.name == legacy_socket:
                _cleanup_legacy_server(DEFAULT_SERVER)
            elif path.name.startswith(f"{legacy_socket}-"):
                try:
                    legacy_server = validate_server(path.name.removeprefix(f"{legacy_socket}-"))
                except SystemExit as error:
                    diagnostics.error(error, handling="ignored", operation="legacy_server_name_parse")
                    continue
                if legacy_server != DEFAULT_SERVER:
                    _cleanup_legacy_server(legacy_server)
            continue
        attached = _server_attached(server)
        if attached is not None:
            servers.append((server, attached))
    return sorted(servers, key=lambda item: (item[0] != DEFAULT_SERVER, item[0]))


def _configure_server(server: str | None) -> None:
    selected = config.set_server(server)
    tmux.set_server(selected)


def _tmux_arguments(argv: list[str]) -> list[str] | None:
    """Arguments after a `tmux` subcommand, passed to tmux verbatim.

    argparse would reject tmux's own options, so this runs before parsing.
    """
    index = 0
    while index < len(argv) and argv[index].startswith("-L"):
        index += 2 if argv[index] == "-L" else 1
    return argv[index + 1:] if index < len(argv) and argv[index] == "tmux" else None


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if (status := run_warm(argv)) is not None:
        return status
    if (tmux_args := _tmux_arguments(argv)) is not None:
        executable = tmux.tmux_executable()
        diagnostics.flush()
        os.execvpe(executable, [executable, *tmux_args], sessions.bundle_env())
    args = build_parser().parse_args(argv)
    if args.command == "open-file":
        return open_file.dispatch(args, tmux=tmux.tmux_executable())
    if args.command == "paste-image":
        from . import clipboard
        try:
            return clipboard.paste_image()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"letee: image paste failed: {error}", file=sys.stderr)
            return 1
    if args.command == "paste-bridge":
        from . import clipboard
        try:
            if args.paste_action == "prepare":
                print(clipboard.prepare(args.key, args.tmux_base_json))
                return 0
            return clipboard.attach(args.session, args.tmux_base_json, args.attach_command)
        except (OSError, ValueError, subprocess.SubprocessError):
            # Helper subprocess arguments and metadata can contain the token.
            print("letee: image paste bridge failed. Check private directories and concurrent attachments.", file=sys.stderr)
            return 1
    if args.command == "version":
        print(__version__)
        return 0
    if args.command == "tmux-path":
        executable = tmux.tmux_executable()
        print(sessions.WARM_MARKER)
        print(f"{sessions.TMUX_PATH_MARKER}{shutil.which(executable) or executable}")
        return 0
    if args.command == "resurrect":
        if args.action == "restore":
            return 1 if resurrect.ensure_restored(pane_contents=not args.no_pane_contents) == "failed" else 0
        if args.action == "forget":
            return 1 if resurrect.forget() == "failed" else 0
        return 0 if resurrect.save(pane_contents=not args.no_pane_contents) == "saved" else 1
    if args.command == "agents":
        return agents.install()
    _configure_server(args.server)
    if args.command == "attachment-exited":
        diagnostics.log(
            "attachment_exited", right_pane=args.right_pane,
            attachment_id=args.attachment_id or None, generation=int(args.generation) if args.generation else None,
            target=args.target or None, agent_id=args.agent_id or None, switch_id=args.switch_id or None,
            exit_status=int(args.exit_status) if args.exit_status else None,
            exit_signal=(
                int(args.exit_signal) if args.exit_signal.isdecimal()
                else int(getattr(signal, "SIG" + args.exit_signal.removeprefix("SIG"), 0)) or None
            ),
            expected_death=args.expected_death,
            parent_run_id=args.parent_run_id or None,
            intentional=args.expected_death in ("1", "consumed", "succeeded"),
        )
        return 0
    if args.command == "sidebar":
        from .sidebar import main as sidebar_main
        return sidebar_main()
    if args.command == "install-remote":
        from .remote_install import main as remote_install_main
        return remote_install_main(Target("ssh", args.session, args.host))
    if args.command == "finder":
        from .finder_ui import main as finder_main
        return finder_main()
    if args.command == "find-work":
        return cockpit.find_work()
    if args.command in (None, "cockpit"):
        _cleanup_legacy_server(tmux.SERVER)
        return cockpit.cockpit()
    if args.command == "init":
        cfg, wrapper = ensure_config()
        print(f"Config: {cfg}")
        print(f"Wrapper: {wrapper}")
        return 0
    if args.command == "toggle-sidebar":
        return cockpit.toggle_sidebar()
    if args.command == "focus-sidebar":
        return cockpit.focus_sidebar(args.region)
    if args.command == "list-servers":
        for server, attached in list_servers():
            print(f"{server} ({'attached' if attached else 'detached'})")
        return 0
    if args.command == "kill-server":
        server = normalize_server(args.server)
        if _server_attached(server) is None:
            raise SystemExit(f"Not a running letee server: {server}")
        result = _run_server_tmux(server, "kill-server")
        if result.returncode != 0:
            raise subprocess.CalledProcessError(
                result.returncode,
                [tmux.tmux_executable(), "-L", server_socket(server), "kill-server"],
                result.stdout,
                result.stderr,
            )
        return 0
    if args.command == "list":
        snapshot = discover()
        if not snapshot.local.available:
            print(f"local unavailable: {snapshot.local.error or 'unknown error'}")
        else:
            for target in snapshot.local.sessions:
                print(target.format())
        for host, source in snapshot.remotes.items():
            if not source or not source.available:
                reason = f": {source.error}" if source and source.error else ""
                print(f"ssh:{host} unavailable{reason}")
            else:
                for target in source.sessions:
                    print(target.format())
        return 0
    if args.command == "switch":
        target = parse_target(args.target)
        operations.navigate(target)
        return 0
    if args.command == "switch-session":
        operations.navigate(slot=args.slot)
        return 0
    if args.command == "kill":
        target = parse_target(args.target)
        operations.kill(target)
        return 0
    if args.command == "rename":
        target = parse_target(args.target)
        operations.rename(target, args.new_name)
        return 0
    if args.command == "create":
        target = Target("local", args.session) if args.create_kind == "local" else Target("ssh", args.session, args.host)
        operations.create_and_switch(target)
        return 0


def run_cli(argv: list[str] | None = None) -> int:
    try:
        return main(argv)
    except subprocess.CalledProcessError as error:
        diagnostics.error(error, handling="reported", operation="cli")
        command = Path(str(error.cmd[0] if isinstance(error.cmd, (list, tuple)) else error.cmd)).name
        reason = (error.stderr or error.stdout or "").strip() or f"exit status {error.returncode}"
        print(f"letee: {command} failed: {reason}", file=sys.stderr)
    except OSError as error:
        diagnostics.error(error, handling="reported", operation="cli")
        reason = error.strerror or str(error)
        detail = f"{error.filename}: {reason}" if error.filename else reason
        print(f"letee: {detail}", file=sys.stderr)
    except UnicodeError as error:
        diagnostics.error(error, handling="reported", operation="cli")
        print(f"letee: text decoding failed: {error}", file=sys.stderr)
    except subprocess.SubprocessError as error:
        diagnostics.error(error, handling="reported", operation="cli")
        print(f"letee: subprocess failed: {error}", file=sys.stderr)
    except BaseException as error:
        if isinstance(error, SystemExit) and error.code in (None, 0):
            diagnostics.log("cli_exit", outcome="completed", exit_code=0)
        else:
            diagnostics.error(error, handling="cancel" if isinstance(error, KeyboardInterrupt) else "propagate", operation="cli")
        raise
    finally:
        diagnostics.flush()
    return 1


if __name__ == "__main__":
    raise SystemExit(run_cli())
