"""The journal: lines on stderr, which systemd keeps."""

import sys


def log(line: str) -> None:
    """Write a line, or drop it when stderr is closed or full. No idea may wait for a line about it."""
    try:
        print(f"voice-inbox: {line}", file=sys.stderr, flush=True)
    except (OSError, ValueError):  # ValueError: the stream itself was closed
        pass
