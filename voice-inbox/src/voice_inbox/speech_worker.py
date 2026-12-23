"""The child process that turns one recording into text: `python -m voice_inbox.speech_worker`.

It reads a JSON request from stdin and writes a JSON answer to stdout. A process of its own gives the memory
of the model back after every recording, and a crash in native code cannot take the service down.
"""

from itertools import chain
import json
import os
import sys
from typing import Any

RATE = 16_000


class _Problem(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def decode(path: str, max_seconds: int) -> Any:
    """Mono 16 kHz float samples. The declared duration is not trusted: decoding stops at the limit.

    Telegram states whole seconds and drops the rest, so a recording it calls 600 s may last almost 601 s.
    """
    import av
    import numpy

    parts, total, limit = [], 0, (max_seconds + 1) * RATE
    try:
        with av.open(path) as container:
            if not container.streams.audio:
                raise _Problem("bad_audio")
            resampler = av.AudioResampler(format="flt", layout="mono", rate=RATE)
            for frame in chain(container.decode(audio=0), (None,)):  # None flushes the resampler
                for piece in resampler.resample(frame):
                    samples = piece.to_ndarray().ravel()
                    total += samples.size
                    if total > limit:
                        raise _Problem("too_long")
                    parts.append(samples)
    except (av.FFmpegError, ValueError):
        raise _Problem("bad_audio") from None
    if not total:
        raise _Problem("no_speech")
    return numpy.concatenate(parts)


def transcribe(request: dict[str, Any]) -> str:
    samples = decode(request["audio"], request["max_seconds"])
    import transcribe_cpp

    transcribe_cpp.set_log_callback(lambda *_: None)
    options = {"vocabulary": request["vocabulary"]} if request["vocabulary"] else {}
    try:
        with transcribe_cpp.Model(request["model"], backend="cpu") as model:
            with model.session(n_threads=request["threads"]) as session:
                return session.run(samples, **options).text
    except transcribe_cpp.ModelFileNotFound:
        raise _Problem("model_missing") from None
    except transcribe_cpp.InputTooShort:
        raise _Problem("no_speech") from None
    except transcribe_cpp.OutOfMemory:
        raise _Problem("out_of_memory") from None


def main() -> int:
    answer_fd = os.dup(1)
    os.dup2(2, 1)  # whatever a native library prints must not end up in the answer
    request = json.load(sys.stdin)
    try:
        text = transcribe(request).strip()
        answer = {"text": text} if text else {"error": "no_speech"}
    except _Problem as problem:
        answer = {"error": problem.code}
    except MemoryError:
        answer = {"error": "out_of_memory"}
    except Exception as error:
        answer = {"error": "speech_failed", "type": type(error).__name__}
    with os.fdopen(answer_fd, "wb") as out:
        out.write(json.dumps(answer).encode("ascii"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
