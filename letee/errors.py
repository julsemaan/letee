"""Error types shared across modules."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager


class TransientError(SystemExit):
    """Failed before changing any state; the same call may succeed later."""


@contextmanager
def committing() -> Iterator[None]:
    """Failures past this point may have published state, so they are final."""
    try:
        yield
    except TransientError as error:
        raise SystemExit(error.code) from error
