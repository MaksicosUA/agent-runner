"""Runs the speech model in a child process and turns every way it can end into a text or a fixed code."""

from collections.abc import Callable, Sequence
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Protocol

from .config import Settings

# Trying the same recording again would end the same way.
FINAL_CODES = frozenset({"no_speech", "too_long", "bad_audio", "text_too_long"})
KNOWN_CODES = FINAL_CODES | {"model_missing", "out_of_memory", "speech_failed"}
MAX_TEXT_CHARS = 20_000  # what the runner takes, docs/runner-api-contract.md


class SpeechError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

    @property
    def final(self) -> bool:
        return self.code in FINAL_CODES


class SpeechStopped(Exception):
    """The service is shutting down; the recording is not to blame."""


class Recognizer(Protocol):
    def run(self, audio: Path, stop: threading.Event) -> str: ...


class ChildRecognizer:
    def __init__(
        self, settings: Settings, *, command: Sequence[str] = (sys.executable, "-m", "voice_inbox.speech_worker"),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.command = tuple(command)
        self.clock = clock

    def run(self, audio: Path, stop: threading.Event) -> str:
        request = json.dumps({
            "audio": str(audio), "model": str(self.settings.model), "threads": self.settings.threads,
            "max_seconds": self.settings.max_voice_seconds, "vocabulary": list(self.settings.vocabulary),
        }).encode("ascii")
        deadline = self.clock() + self.settings.speech_timeout_seconds
        # stderr is thrown away: a native library may print pieces of the transcript there. The session of its own
        # keeps Ctrl-C away from the child: if it died first, the stop would look like a crash of the recording.
        process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            data: bytes | None = request
            while True:
                try:
                    out, _ = process.communicate(data, timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    data = None
                    if stop.is_set():
                        raise SpeechStopped from None
                    if self.clock() >= deadline:
                        raise SpeechError("speech_timeout") from None
        finally:
            if process.returncode is None:
                process.kill()
                process.communicate()
        return self._answer(out)

    @staticmethod
    def _answer(out: bytes) -> str:
        try:
            answer = json.loads(out)
        except ValueError:
            raise SpeechError("speech_crashed") from None  # killed, out of memory, or a crash in native code
        text = answer.get("text") if isinstance(answer, dict) else None
        if isinstance(text, str) and text.strip():
            if len(text) > MAX_TEXT_CHARS:
                raise SpeechError("text_too_long")
            return text
        code = answer.get("error") if isinstance(answer, dict) else None
        raise SpeechError(code if code in KNOWN_CODES else "speech_failed")
