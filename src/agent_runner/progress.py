"""The steps of one run: what it is doing now and what it has already done.

`RunProgress` times the steps of a run and counts what each of them produced. It feeds `GET /runs/{id}` while
a run is in progress (the `progress` key) and the journal afterwards (`detail.timeline`). It holds step names,
times and numbers only — never text from the web, the model, the prompt or the profile.
"""

from collections.abc import Callable

from .interfaces import Clock

STEPS = frozenset({"context", "model", "search", "extract", "tool", "review",
                   "dedupe", "write", "archive", "digest"})
MAX_TIMELINE = 300


class RunProgress:
    """One run's step timeline. `on_change` is called after every begin and every end, so the caller can
    rewrite its journal while the run is still going."""

    def __init__(self, clock: Clock, on_change: Callable[[], None] = lambda: None) -> None:
        self._clock = clock
        self._on_change = on_change
        self._origin = clock.monotonic()
        self._entries: list[dict] = []
        self._open: tuple[str, float, dict] | None = None
        self.truncated = False

    def begin(self, step: str, **counts: int | float) -> None:
        """Open a step. A step that is still open is ended first, exactly as `end()` would end it."""
        if step not in STEPS:
            raise ValueError("unknown step")
        if self._open is not None:
            self.end()
        self._open = (step, self._clock.monotonic(), dict(counts))
        self._on_change()

    def end(self, *, error: str | None = None, **counts: int | float) -> None:
        """Close the open step and put it on the timeline. Does nothing when no step is open."""
        if self._open is None:
            return
        name, start, begin_counts = self._open
        entry = {
            "step": name,
            "start_s": round(start - self._origin, 1),
            "duration_s": round(self._clock.monotonic() - start, 1),
            **begin_counts,
            **counts,
        }
        if error is not None:
            entry["error"] = error
        self._open = None
        if len(self._entries) >= MAX_TIMELINE:
            self.truncated = True
        else:
            self._entries.append(entry)
        self._on_change()

    def close(self, error: str) -> None:
        """End an open step with an error code; the run is over and the step never finished."""
        if self._open is not None:
            self.end(error=error)

    def current(self) -> dict | None:
        """The step that is open now, or None."""
        if self._open is None:
            return None
        name, start, counts = self._open
        return {"step": name, "start_s": round(start - self._origin, 1), **counts, "now_s": self.now_s()}

    def now_s(self) -> float:
        """Seconds since the run's progress started."""
        return round(self._clock.monotonic() - self._origin, 1)

    def timeline(self) -> list[dict]:
        """A copy of the finished steps."""
        return [dict(entry) for entry in self._entries]
