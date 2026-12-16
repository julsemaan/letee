"""Open dedicated file links in a registered Neovim in the source window.

Stdlib only: remote overlays ship this file independently of the letee package.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from urllib.parse import unquote, urlsplit


# The filename enters Lua only through _A, never through Ex or Lua source.
_OPEN_LUA = (
    '(function() local a = _A; local b = vim.fn.bufadd(a[1]); vim.fn.bufload(b); '
    'local w = vim.fn.win_findbuf(b)[1]; '
    'if w then vim.api.nvim_set_current_win(w); else vim.cmd("tab sbuffer " .. b); end; '
    'if a[2] then '
    'vim.api.nvim_win_set_cursor(0, {math.min(a[2], vim.api.nvim_buf_line_count(b)), 0}); end; '
    'return 1 end)()'
)


def parse_uri(uri: str) -> tuple[str, int | None]:
    """Accept only letee-open:///absolute/path with an optional positive line."""
    if (not uri.startswith("letee-open:///") or "#" in uri
            or re.search(r"[\x00-\x20\x7f]", uri) or re.search(r"%(?![0-9a-fA-F]{2})", uri)):
        raise ValueError("expected letee-open:///percent-encoded/absolute/path?line=N")
    parts = urlsplit(uri)
    if parts.netloc or not parts.path.startswith("/"):
        raise ValueError("file link must contain an absolute path without a host")
    try:
        path = unquote(parts.path, errors="strict")
    except UnicodeError as error:
        raise ValueError("file link path must be UTF-8") from error
    if "\x00" in path:
        raise ValueError("file link path must not contain NUL")
    line = None
    if "?" in uri:
        if not re.fullmatch(r"line=[0-9]+", parts.query) or int(parts.query[5:]) < 1:
            raise ValueError("file link accepts only one positive line=N query")
        line = int(parts.query[5:])
    return path, line


def _run(argv: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, check=check, timeout=5)


def open_uri(socket: str, pane: str, uri: str, *, tmux: str = "tmux") -> None:
    path, line = parse_uri(uri)
    if not os.path.isabs(socket) or "\x00" in socket:
        raise ValueError("tmux socket must be absolute")
    if not re.fullmatch(r"%[0-9]+", pane):
        raise ValueError("source pane must be a %ID")
    command = [tmux, "-S", socket]
    window = _run([*command, "display-message", "-p", "-t", pane, "#{window_id}"]).stdout.strip()
    if not re.fullmatch(r"@[0-9]+", window):
        raise ValueError("source pane window no longer exists")
    rows = _run([*command, "list-panes", "-t", window, "-F",
                 "#{pane_id}\t#{@letee_nvim_socket}\t#{@letee_nvim_executable}"]).stdout
    live = []
    for row in rows.splitlines():
        candidate, separator, registration = row.partition("\t")
        server, _, executable = registration.partition("\t")
        # Older registrations contain only a socket and use the host PATH.
        executable = executable or "nvim"
        if not separator or not server or not re.fullmatch(r"%[0-9]+", candidate):
            continue
        try:
            result = _run([executable, "--server", server, "--headless", "--remote-expr", "1"], check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0 and result.stdout.strip() == "1":
            live.append((candidate, server, executable))
    if len(live) != 1:
        raise ValueError(f"expected exactly one live registered Neovim in {window}, found {len(live)}")
    editor_pane, server, executable = live[0]
    # Vim single-quoted strings escape quotes by doubling them; JSON handles all
    # filename characters, including backslashes, newlines and Unicode.
    argument = json.dumps([path, line]).replace("'", "''")
    expression = f"luaeval('{_OPEN_LUA}', json_decode('{argument}'))"
    result = _run([executable, "--server", server, "--headless", "--remote-expr", expression])
    if result.stdout.strip() != "1":
        raise ValueError("Neovim open-file RPC did not report success")
    _run([*command, "select-pane", "-t", editor_pane])


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--socket", required=True, help="absolute source tmux socket path")
    parser.add_argument("--pane", required=True, help="source pane %%ID")
    parser.add_argument("uri", help="letee-open:///absolute/path?line=N")


def dispatch(args: argparse.Namespace, *, tmux: str = "tmux") -> int:
    try:
        open_uri(args.socket, args.pane, args.uri, tmux=tmux)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"letee open-file: {error}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="letee open-file")
    add_arguments(parser)
    return dispatch(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
