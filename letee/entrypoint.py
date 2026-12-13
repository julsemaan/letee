"""Keep remote directory preparation independent of the full CLI imports."""
from __future__ import annotations

import sys


def run_cli(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 4 and argv[:2] == ["paste-bridge", "prepare"]:
        from .paste_paths import prepare
        try:
            print(prepare(argv[2], argv[3]))
            return 0
        except (OSError, ValueError):
            print("letee: image paste bridge failed. Check private directories and concurrent attachments.", file=sys.stderr)
            return 1
    from .__main__ import run_cli as full_cli
    return full_cli(argv)
