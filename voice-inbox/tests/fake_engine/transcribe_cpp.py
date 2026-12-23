"""Stands in for the real engine in the child process: the model file says what it should do."""

import os
from pathlib import Path
import sys
import time


class ModelFileNotFound(RuntimeError): ...
class InputTooShort(RuntimeError): ...
class OutOfMemory(RuntimeError): ...


def set_log_callback(handler):
    print("noise of a native library")  # must not reach the answer


class Model:
    def __init__(self, path, backend):
        assert backend == "cpu"
        try:
            self.order = Path(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            raise ModelFileNotFound from None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def session(self, n_threads):
        self.threads = n_threads
        return self

    def run(self, samples, **options):
        match self.order:
            case "echo":
                result = f"{len(samples) / 16000:.1f} s, {self.threads} threads, {options.get('vocabulary')}"
            case "silent":
                result = "  "
            case "memory":
                raise OutOfMemory
            case "crash":
                os.abort()
            case "error":
                raise ValueError("a private transcript")
            case "hang":
                time.sleep(60)
            case "long":
                result = "а" * 20_001
        sys.stdout.flush()
        return type("Result", (), {"text": result})()
