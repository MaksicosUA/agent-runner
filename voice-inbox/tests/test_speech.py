"""The child process with a fake engine, and the real decoder on generated sound."""

import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest import mock

import av
import numpy

from voice_inbox.config import Settings
from voice_inbox.speech import ChildRecognizer, SpeechError, SpeechStopped

HERE = Path(__file__).resolve().parent


def write_ogg(path, seconds):
    """A Telegram voice message is mono Opus in an Ogg file. This one holds a quiet tone in frames of 20 ms."""
    with av.open(str(path), "w", format="ogg") as container:
        stream = container.add_stream("libopus", rate=48000, layout="mono")
        wave = (numpy.sin(numpy.arange(round(seconds * 50) * 960) / 20) * 3000).astype("<i2")
        for start in range(0, wave.size, 960):
            frame = av.AudioFrame.from_ndarray(wave[None, start:start + 960], format="s16", layout="mono")
            frame.sample_rate, frame.pts = 48000, start
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)


class SpeechTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.folder = Path(folder.name)
        cls.audio = cls.folder / "voice.ogg"
        write_ogg(cls.audio, 3)

    def setUp(self):
        self.stop = threading.Event()
        path = os.pathsep.join([str(HERE / "fake_engine"), str(HERE.parent / "src")])
        patch = mock.patch.dict(os.environ, {"PYTHONPATH": path})
        patch.start()
        self.addCleanup(patch.stop)

    def run_child(self, order, *, audio=None, **settings):
        model = self.folder / "model"
        if order is None:
            model.unlink(missing_ok=True)
        else:
            model.write_text(order, encoding="utf-8")
        recognizer = ChildRecognizer(Settings(model=model, **settings))
        return recognizer.run(audio or self.audio, self.stop)

    def code(self, order, **options):
        with self.assertRaises(SpeechError) as raised:
            self.run_child(order, **options)
        self.assertNotIn("transcript", str(raised.exception))
        return raised.exception.code, raised.exception.final

    def test_sound_settings_and_names_reach_the_engine(self):
        self.assertEqual(self.run_child("echo", threads=3, vocabulary=("воксентра",)), "3.0 s, 3 threads, ['воксентра']")

    def test_no_names_means_no_option(self):
        self.assertEqual(self.run_child("echo"), "3.0 s, 2 threads, None")

    def test_every_failure_has_a_code(self):
        broken = self.folder / "broken.ogg"
        broken.write_bytes(b"not a sound at all" * 50)
        for order, options, expected in (
            ("silent", {}, ("no_speech", True)), ("memory", {}, ("out_of_memory", False)),
            ("crash", {}, ("speech_crashed", False)), ("error", {}, ("speech_failed", False)),
            ("long", {}, ("text_too_long", True)), (None, {}, ("model_missing", False)),
            ("echo", {"audio": broken}, ("bad_audio", True)),
            ("echo", {"audio": self.folder / "absent.ogg"}, ("bad_audio", True)),
            ("echo", {"max_voice_seconds": 1}, ("too_long", True)),
        ):
            with self.subTest(order=order, options=options):
                self.assertEqual(self.code(order, **options), expected)

    def test_the_limit_leaves_room_for_the_second_telegram_drops(self):
        """3.98 s arrive announced as 3. What was accepted must not be refused after the download."""
        for seconds, taken in ((3.02, True), (3.98, True), (4.02, False)):
            with self.subTest(seconds=seconds):
                audio = self.folder / "edge.ogg"
                write_ogg(audio, seconds)
                if taken:
                    self.assertIn("2 threads", self.run_child("echo", audio=audio, max_voice_seconds=3))
                else:
                    self.assertEqual(self.code("echo", audio=audio, max_voice_seconds=3), ("too_long", True))

    def test_a_hanging_model_is_killed(self):
        clock = iter([0, *[100] * 50])
        self.model = self.folder / "model"
        self.model.write_text("hang", encoding="utf-8")
        recognizer = ChildRecognizer(Settings(model=self.model, speech_timeout_seconds=50), clock=lambda: next(clock))
        started = time.monotonic()
        with self.assertRaises(SpeechError) as raised:
            recognizer.run(self.audio, self.stop)
        self.assertEqual((raised.exception.code, raised.exception.final), ("speech_timeout", False))
        self.assertLess(time.monotonic() - started, 5)

    def test_stopping_the_service_stops_the_child(self):
        threading.Timer(0.2, self.stop.set).start()
        started = time.monotonic()
        with self.assertRaises(SpeechStopped):
            self.run_child("hang")
        self.assertLess(time.monotonic() - started, 5)

    def test_a_child_that_answers_nonsense(self):
        for text, code in (("[]", "speech_failed"), ('{"error": "таємне"}', "speech_failed"), ("", "speech_crashed")):
            recognizer = ChildRecognizer(Settings(model=self.audio), command=(sys.executable, "-c", f"print({text!r}, end='')"))
            with self.assertRaises(SpeechError) as raised:
                recognizer.run(self.audio, self.stop)
            self.assertEqual(raised.exception.code, code)


if __name__ == "__main__":
    unittest.main()
