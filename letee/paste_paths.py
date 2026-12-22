"""Stdlib-only directory preparation shared by the CLI and clipboard bridge."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat

KEY_RE = re.compile(r"[a-f0-9]{32}")


def private_directory(path: Path) -> Path:
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Image paste requires an owned, non-symlink private 0700 directory")
    return path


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
