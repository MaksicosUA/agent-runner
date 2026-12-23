"""Invented data only: a Telegram that lives in memory, a recogniser that reads its answers from a list."""

from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from voice_inbox.config import Settings
from voice_inbox.service import Service
from voice_inbox.speech import SpeechStopped
from voice_inbox.store import Store
from voice_inbox.telegram import TelegramError

OWNER = 1001
STRANGER = 2002
START = 1_790_000_000


class FakeTelegram:
    """Keeps updates until an offset confirms them, like the real one. `fail` holds errors to raise first."""

    def __init__(self):
        self.updates = []
        self.next_update = 500
        self.next_message = 1
        self.sent = []
        self.reactions = []
        self.buttons = []  # (id of the bot's message, labels and data)
        self.marks = []
        self.notices = []
        self.files = {}
        self.downloads = []
        self.offsets = []
        self.fail = {"get_updates": [], "send_message": [], "react": [], "download": [], "set_buttons": [],
                     "answer_button": []}

    def _maybe_fail(self, name):
        if self.fail[name]:
            raise self.fail[name].pop(0)

    def message(self, *, sender=OWNER, chat=None, chat_type="private", **content):
        message = {"message_id": self.next_message, "date": START + self.next_message, "from": {"id": sender},
                   "chat": {"id": sender if chat is None else chat, "type": chat_type}, **content}
        self.next_message += 1
        return self.update(message=message)

    def update(self, **content):
        update = {"update_id": self.next_update, **content}
        self.next_update += 1
        self.updates.append(update)
        return update

    def voice(self, name="file-1", *, duration=5, size=1000, **more):
        self.files.setdefault(name, b"OggS")
        return self.message(voice={"file_id": name, "duration": duration, "file_size": size}, **more)

    def get_updates(self, offset, *, timeout):
        self._maybe_fail("get_updates")
        self.offsets.append(offset)
        if offset is not None:
            self.updates = [update for update in self.updates if update["update_id"] >= offset]
        return list(self.updates)

    def send_message(self, chat_id, text, *, reply_to=None, buttons=()):
        self._maybe_fail("send_message")
        self.sent.append((chat_id, text, reply_to))
        if buttons:
            self.buttons.append((9000 + len(self.sent), list(buttons)))

    def set_buttons(self, chat_id, message_id, buttons):
        self._maybe_fail("set_buttons")
        if (chat_id, message_id, buttons[0][0]) in self.marks:
            raise TelegramError("rejected")  # "message is not modified"
        self.marks.append((chat_id, message_id, buttons[0][0]))

    def answer_button(self, query_id, text):
        self._maybe_fail("answer_button")
        self.notices.append((query_id, text))

    def press(self, data, *, message_id=9001, sender=OWNER, chat=None, chat_type="private"):
        return self.update(callback_query={
            "id": f"q-{self.next_update}", "from": {"id": sender}, "data": data,
            "message": {"message_id": message_id, "date": 0,
                        "chat": {"id": sender if chat is None else chat, "type": chat_type}}})

    def react(self, chat_id, message_id, emoji):
        self._maybe_fail("react")
        self.reactions.append((chat_id, message_id, emoji))

    def download(self, file_id, target):
        self.downloads.append(file_id)
        self._maybe_fail("download")
        if file_id not in self.files:
            raise TelegramError("rejected")
        target.write_bytes(self.files[file_id])

    @property
    def texts(self):
        return [text for _, text, _ in self.sent]


class FakeRecognizer:
    """Answers are texts or exceptions, one per call; the last one repeats."""

    def __init__(self, *answers):
        self.answers = list(answers) or ["розпізнаний текст"]
        self.calls = []

    def run(self, audio, stop):
        self.calls.append(audio.name)
        if stop.is_set():
            raise SpeechStopped
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer


class LostStderr:
    """stderr after its reader went away."""

    def write(self, _):
        raise BrokenPipeError

    flush = write


class Clock:
    def __init__(self):
        self.time = float(START + 1000)

    def __call__(self):
        return self.time


class ServiceCase(unittest.TestCase):
    """A service on a queue in a temporary folder. `restart` opens the same queue again."""

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.audio = self.folder / "audio"
        self.audio.mkdir()
        self.telegram = FakeTelegram()
        self.recognizer = FakeRecognizer()
        self.clock = Clock()
        self.log = []
        self.settings = Settings(model=Path("/nowhere/model.gguf"), max_voice_seconds=600)
        self.store = None
        self.restart()

    def restart(self, **options):
        """`options` replace arguments of the service; `log=journal.log` keeps the real journal."""
        if self.store is not None:
            self.store.close()
        self.store = Store(self.folder / "queue.sqlite3")
        self.addCleanup(self.store.close)
        self.service = Service(store=self.store, telegram=self.telegram, recognizer=self.recognizer,
                               settings=self.settings, chat_id=OWNER, audio_dir=self.audio, now=self.clock,
                               **{"log": self.log.append, **options})

    def poll(self):
        return self.service.poll_once(timeout=0)

    def speak(self):
        while self.service.speech_once():
            pass

    def send(self):
        while self.service.send_once():
            pass

    def everything(self):
        self.poll()
        self.speak()
        self.send()

    def approve(self):
        """The owner presses the button under everything that waits for a decision."""
        for item in self.store.undecided():
            self.telegram.press(f"ok:{item.id}")
        self.poll()

    def pending(self):
        return self.store.pending(self.clock(), 10)

    def only(self):
        """The single idea in the queue."""
        (item_id,) = self.store.ids()
        return self.store.get(item_id)


def wait_until(condition, seconds=10):
    done = threading.Event()
    for _ in range(int(seconds / 0.01)):
        if condition():
            return True
        done.wait(0.01)
    return False
