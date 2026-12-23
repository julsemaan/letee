"""Right-pane screen for a remote host without letee: press i to install it over SSH."""

from __future__ import annotations

import itertools
import os
import select
import subprocess
import sys
import termios
import tty

from . import attachment, diagnostics, sessions
from .names import Target

INSTALL_KEY = b"i"
PROGRESS = "Waiting for letee"
_INDENT = "    "
_SAVE_CURSOR = "\0337"
_CLEAR_SCREEN = "\033[2J\033[H"


def _show(text: str) -> None:
    """Print indented lines and save the cursor where the spinner goes."""
    sys.stdout.write("".join(f"{_INDENT}{line}\n" for line in text.splitlines()) + "\n" + _SAVE_CURSOR)
    sys.stdout.flush()


def _spin(states: list[tuple[int, str, str]], *, until_key: bool) -> None:
    """Animate the spinner; return once INSTALL_KEY is pressed if until_key, else forever."""
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    try:
        for color, frame, dots in itertools.cycle(states):
            sys.stdout.write(f"\0338\033[2K{_INDENT}\033[38;5;{color}m{frame}\033[0m {PROGRESS}{dots}")
            sys.stdout.flush()
            if select.select([fd], [], [], 0.1)[0] and os.read(fd, 1) == INSTALL_KEY and until_key:
                return
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def install(host: str) -> int:
    """Run the installer on host in this terminal so prompts and output stay visible."""
    # Never log installer output or remote paths.
    with diagnostics.operation("remote_install.install", host=host) as span:
        returncode = subprocess.run(sessions.install_argv(host)).returncode
        span.fields["returncode"] = returncode
        span.outcome = "installed" if returncode == 0 else "failed"
    return returncode


def main(target: Target) -> int:
    host = target.host
    header, states = attachment.animation_data(target, "letee not installed")
    manual = f"Or run on {host}: {sessions.INSTALL_COMMAND}"
    sys.stdout.write(header)
    _show(f"Press i to install letee on {host}.\n{manual}")
    while True:
        _spin(states, until_key=True)
        sys.stdout.write(_CLEAR_SCREEN)
        sys.stdout.flush()
        returncode = install(host)
        if returncode == 0:
            # The sidebar replaces this pane once discovery finds letee on the host.
            _show(f"\nletee installed on {host}. Connecting...")
            _spin(states, until_key=False)
        _show(f"\nInstall failed with exit status {returncode}. Press i to try again.\n{manual}")
