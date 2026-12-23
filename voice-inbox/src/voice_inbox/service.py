"""The service: three loops over one queue.

- `poll_once` takes messages from Telegram and saves them; only then the next request confirms them.
- `speech_once` downloads and transcribes the oldest recording.
- `send_once` sends the oldest reply of the bot.

Each step can be repeated safely. The journal gets ids, lengths and codes, never a text, a name or a chat id.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any

from . import messages
from .config import Settings
from .journal import log
from .speech import MAX_TEXT_CHARS, Recognizer, SpeechError, SpeechStopped
from .store import Item, NewItem, Reply, Store
from .telegram import MAX_FILE_BYTES, Telegram, TelegramError

POLL_SECONDS = 50
SPEECH_PAUSES = (60, 300)  # after a failed attempt; one more attempt than pauses
OUTAGE_PAUSE = 60
RUN_PAUSES = (15 * 60, 60 * 60)
IDLE_SECONDS = 5
CLEANUP_SECONDS = 3600
MAX_BACKOFF = 60
SEEN = "👀"
_COMMAND = re.compile(r"^/([A-Za-z_]+)(?:@\w+)?(?:\s|$)")
_BUTTON = re.compile(r"^(ok|no):(tg-[0-9]{1,20}-[0-9]{1,20})$")
MAX_REVIEW = 10
_AUDIO_NAME = re.compile(r"^(tg-[0-9]+-[0-9]+)\.ogg(?:\.part)?$")


@dataclass(frozen=True, slots=True)
class Incoming:
    """A message of the owner, reduced to what the service uses."""

    message_id: int
    date: int
    text: str | None = None
    file_id: str | None = None
    duration: int = 0
    file_size: int = 0

    @property
    def item_id(self) -> str:
        # The date keeps ids apart when another bot starts counting its messages from 1 again.
        return f"tg-{self.date}-{self.message_id}"


@dataclass(frozen=True, slots=True)
class Press:
    """A button the owner pressed under a message of the bot."""

    query_id: str
    message_id: int
    data: str


def read_press(update: Mapping[str, Any], owner: int) -> Press | None:
    """The press in an update, or None when it is not one of the owner in the private chat."""
    query = update.get("callback_query")
    if not isinstance(query, dict):
        return None
    message, sender = query.get("message"), query.get("from")
    chat = message.get("chat") if isinstance(message, dict) else None
    if not isinstance(chat, dict) or not isinstance(sender, dict):
        return None
    if chat.get("type") != "private" or chat.get("id") != owner or sender.get("id") != owner:
        return None
    query_id, message_id, data = query.get("id"), message.get("message_id"), query.get("data")
    if not isinstance(query_id, str) or type(message_id) is not int or not isinstance(data, str):
        return None
    return Press(query_id, message_id, data)


def read_update(update: Mapping[str, Any], owner: int) -> Incoming | None:
    """The message in an update, or None when it is not a private message of the owner."""
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    chat, sender = message.get("chat"), message.get("from")
    if not isinstance(chat, dict) or not isinstance(sender, dict):
        return None
    if chat.get("type") != "private" or chat.get("id") != owner or sender.get("id") != owner:
        return None
    message_id, date = message.get("message_id"), message.get("date")
    if type(message_id) is not int or type(date) is not int or message_id <= 0 or date <= 0:
        return None
    text, voice = message.get("text"), message.get("voice")
    if isinstance(voice, dict) and isinstance(voice.get("file_id"), str):
        return Incoming(message_id, date, file_id=voice["file_id"],
                        duration=_number(voice.get("duration")), file_size=_number(voice.get("file_size")))
    # Half an emoji or a NUL would break the queue or the runner; everything else stays as it is.
    clean = text.encode("utf-8", "replace").decode("utf-8").replace("\0", "") if isinstance(text, str) else None
    return Incoming(message_id, date, text=clean if clean and clean.strip() else None)


def _number(value: Any) -> int:
    return value if type(value) is int and value > 0 else 0


class Service:
    def __init__(
        self, *, store: Store, telegram: Telegram, recognizer: Recognizer, settings: Settings, chat_id: int,
        audio_dir: Path, now: Callable[[], float] = time.time,
        log: Callable[[str], None] = log,
    ) -> None:
        self.store = store
        self.telegram = telegram
        self.recognizer = recognizer
        self.settings = settings
        self.chat_id = chat_id
        self.audio_dir = audio_dir
        self.now = now
        self.log = log
        self.stop = threading.Event()
        self._speech_wake = threading.Event()
        self._send_wake = threading.Event()
        self._threads: list[threading.Thread] = []
        self._last_error: dict[str, Any] | None = None
        self._last_poll: float | None = None
        self._next_cleanup = 0.0

    # --- Telegram -------------------------------------------------------------------------------------

    def poll_once(self, timeout: int = POLL_SECONDS) -> int:
        offset = self.store.offset()
        updates = self.telegram.get_updates(offset, timeout=timeout)
        self._last_poll = self.now()
        if offset is not None and not updates:
            self.store.confirmed()
        for update in updates:
            if type(update.get("update_id")) is not int:
                continue
            try:
                self._take(update)
            except (sqlite3.Error, OSError, MemoryError):
                raise  # the machine is to blame, not the message: ask for it again
            except Exception as error:
                # It would fail the same way every time, and one message must not block all later ones.
                self._note("bad_update", type(error).__name__)
                self.store.accept(update["update_id"], None, self._apology(update))
        return len(updates)

    def _apology(self, update: Mapping[str, Any]) -> list[Reply]:
        """Tell the owner about a skipped message; a stranger still gets no answer."""
        try:
            return [Reply(messages.NOT_TAKEN)] if read_update(update, self.chat_id) is not None else []
        except Exception:
            return []

    def _take(self, update: Mapping[str, Any]) -> None:
        press = read_press(update, self.chat_id)
        if press is not None:
            self._pressed(update["update_id"], press)
            return
        incoming = read_update(update, self.chat_id)
        if incoming is None:
            self.log("ignored an update that is not a message of the owner")
            self.store.accept(update["update_id"])
            return
        item, replies = self._answer(incoming)
        if item is not None and item.file_id is not None:
            replies = [Reply(SEEN, incoming.message_id, "reaction")]
        new = self.store.accept(update["update_id"], item, replies)
        if item is not None:
            self.log(f"{item.id}: {item.source} accepted" if new else f"{item.id}: already in the queue")
        self._speech_wake.set()
        self._send_wake.set()

    def _pressed(self, update_id: int, press: Press) -> None:
        button = _BUTTON.match(press.data)
        if button is None:  # the label that replaced the buttons
            self.store.accept(update_id)
            notice = ""
        else:
            item_id = button.group(2)
            outcome = self.store.decide(update_id, item_id, button.group(1) == "ok", lambda outcome: Reply(
                messages.DECISIONS[outcome][0], press.message_id, "mark"))
            self.log(f"{item_id}: button, {outcome}")
            notice = messages.DECISIONS[outcome][1]
            self._send_wake.set()
        try:
            self.telegram.answer_button(press.query_id, notice)
        except TelegramError as error:  # the decision is saved, and the label under the message will show it
            self._note(error.code)

    def _answer(self, message: Incoming) -> tuple[NewItem | None, list[Reply]]:
        """What to queue and what to say at once. A recording gets its answer after the transcription."""

        def reply(text: str) -> list[Reply]:
            return [Reply(text, message.message_id)]

        if message.file_id is not None:
            if message.duration > self.settings.max_voice_seconds:
                return None, reply(messages.too_long(self.settings.max_voice_seconds))
            if message.file_size > MAX_FILE_BYTES:
                return None, reply(messages.FILE_TOO_LARGE)
            return NewItem(message.item_id, message.message_id, message.date, file_id=message.file_id), []
        if message.text is None:
            return None, reply(messages.UNSUPPORTED)
        command = _COMMAND.match(message.text)
        if command:
            name = command.group(1).lower()
            if name == "review" and (waiting := self.store.undecided()):
                return None, [Reply(messages.review(item.text or "", self.settings.preview_chars), item.message_id,
                                    item_id=item.id) for item in waiting[:MAX_REVIEW]]
            return None, reply(self._command(name))
        text = message.text[:MAX_TEXT_CHARS]
        return (NewItem(message.item_id, message.message_id, message.date, text=text),
                [Reply(messages.ACCEPTED_TEXT, message.message_id, item_id=message.item_id)])

    def _command(self, name: str) -> str:
        if name in ("start", "help"):
            return messages.HELP
        if name == "status":
            return messages.queue_status(self.store.counts(), self.store.undecided_count())
        if name == "review":
            return messages.NOTHING_TO_REVIEW
        if name == "retry":
            return messages.retried(self.store.retry())
        return messages.UNKNOWN_COMMAND

    def send_once(self) -> bool:
        """Send one reply. The row goes only after Telegram took it, so a crash can repeat a reply, not lose it."""
        reply = self.store.next_reply()
        if reply is None:
            return False
        try:
            if reply.kind == "reaction":
                self.telegram.react(self.chat_id, reply.message_id or 0, reply.text)
            elif reply.kind == "mark":
                self.telegram.set_buttons(self.chat_id, reply.message_id or 0, [(reply.text, "-")])
            else:
                item = reply.item_id
                buttons = [(messages.APPROVE, f"ok:{item}"), (messages.DELETE, f"no:{item}")] if item else []
                self.telegram.send_message(self.chat_id, reply.text, reply_to=reply.message_id, buttons=buttons)
        except TelegramError as error:
            if error.temporary:
                raise
            if reply.kind == "mark":  # the label is there already after a double press, or the message is gone
                self.log(f"label not changed, {error.code}")
            else:
                self._note(error.code)  # refused for good, such as a reaction to a deleted message
        self.store.drop_reply(reply.seq)
        return True

    # --- speech ---------------------------------------------------------------------------------------

    def speech_once(self) -> bool:
        now = self.now()
        if now >= self._next_cleanup:
            self.cleanup()
            self._next_cleanup = now + CLEANUP_SECONDS
        item = self.store.next_recording(now)
        if item is None:
            return False
        audio = self.audio_dir / f"{item.id}.ogg"
        if not audio.exists() and not self._download(item, audio):
            return True
        if self.stop.is_set():
            return False
        attempt = self.store.begin_speech(item.id)
        if attempt > len(SPEECH_PAUSES) + 1:  # every counted attempt took the whole service down
            self._give_up(item, "speech_crashed")
            return True
        started = time.monotonic()
        try:
            text = self.recognizer.run(audio, self.stop)
        except SpeechStopped:
            self.store.undo_speech(item.id)
            return False
        except OSError:  # the child did not even start: the machine is short of something
            self.store.undo_speech(item.id)
            self._wait(item, "speech_not_started")
        except SpeechError as error:
            self._speech_problem(item, attempt, error.code, final=error.final)
        else:
            reply = Reply(messages.accepted_voice(text, self.settings.preview_chars), item.message_id,
                          item_id=item.id)
            self.store.transcribed(item.id, text, [reply])
            self.log(f"{item.id}: transcribed, {len(text)} characters in {time.monotonic() - started:.0f} s")
            self._send_wake.set()
        return True

    def _download(self, item: Item, audio: Path) -> bool:
        """Fetch the recording. This is not an attempt yet: a stop, a lost connection or a full disk says nothing
        about the recording. It counts only when Telegram refuses the file itself."""
        try:
            self.telegram.download(item.file_id or "", audio)
            return True
        except TelegramError as error:
            if error.temporary:
                self._wait(item, error.code)
            else:
                attempt = self.store.begin_speech(item.id)
                self._speech_problem(item, attempt, error.code, final=error.kind == "file_too_large")
        except OSError:
            self._wait(item, "disk_error")
        return False

    def _wait(self, item: Item, code: str) -> None:
        """The recording is not to blame, so it waits as long as it takes."""
        self.store.postpone(item.id, self.now() + OUTAGE_PAUSE, code)
        self._note(code)

    def _speech_problem(self, item: Item, attempt: int, code: str, *, final: bool) -> None:
        if final:
            self.store.closed(item.id, code, self.now(), [Reply(messages.speech_failed(code), item.message_id)])
            self.log(f"{item.id}: closed, {code}")
            self._send_wake.set()
        elif attempt > len(SPEECH_PAUSES):
            self._give_up(item, code)
        else:
            self.store.postpone(item.id, self.now() + SPEECH_PAUSES[attempt - 1], code)
            self._note(code)

    def _give_up(self, item: Item, code: str) -> None:
        self.store.failed(item.id, code, [Reply(messages.speech_failed(code), item.message_id)])
        self._note(code)
        self._send_wake.set()

    def cleanup(self) -> None:
        """Delete finished ideas after `keep_days`, then every recording whose idea is gone."""
        for item_id in self.store.expired(self.now() - self.settings.keep_days * 86400):
            self.store.drop(item_id)
        known = self.store.ids()
        for path in self.audio_dir.iterdir():
            match = _AUDIO_NAME.match(path.name)
            if match and (match.group(1) not in known or path.name.endswith(".part")):
                path.unlink(missing_ok=True)

    # --- the local API --------------------------------------------------------------------------------

    def done(self, item_id: str, run_id: str, status: str, notes: list[dict[str, Any]]) -> None:
        reply = Reply(messages.written(status, notes), self.store.get(item_id).message_id)
        if self.store.done(item_id, run_id, self.now(), [reply]):
            self.log(f"{item_id}: written by {run_id}, {len(notes)} notes")
        self._send_wake.set()

    def run_failed(self, item_id: str, run_id: str, code: str) -> str:
        now = self.now()
        reply = Reply(messages.run_failed(code), self.store.get(item_id).message_id)
        state = self.store.run_failed(item_id, run_id, code, retry_at=[now + pause for pause in RUN_PAUSES],
                                      replies=[reply])
        self._note(code)
        self._send_wake.set()
        return state

    def health(self) -> dict[str, Any]:
        poll = self._last_poll
        return {
            "status": "ok" if all(thread.is_alive() for thread in self._threads) else "broken",
            "queue": self.store.counts(), "undecided": self.store.undecided_count(),
            "replies_waiting": self.store.replies_waiting(),
            "last_poll_seconds_ago": None if poll is None else max(0, round(self.now() - poll)),
            "last_error": self._last_error,
        }

    # --- running --------------------------------------------------------------------------------------

    def start(self) -> None:
        for name, step, wake in (("poll", self.poll_once, None), ("speech", self.speech_once, self._speech_wake),
                                 ("send", self.send_once, self._send_wake)):
            thread = threading.Thread(target=self._loop, args=(name, step, wake), name=name, daemon=True)
            self._threads.append(thread)
            thread.start()

    def shut_down(self, timeout: float = 10) -> None:
        """A long poll may hang on for a minute; it holds nothing that is not saved, so nobody waits for it."""
        self.stop.set()
        self._speech_wake.set()
        self._send_wake.set()
        for thread in self._threads:
            if thread.name != "poll":
                thread.join(timeout)

    def _loop(self, name: str, step: Callable[[], Any], wake: threading.Event | None) -> None:
        failures = 0
        while not self.stop.is_set():
            if wake is not None:
                wake.clear()
            try:
                busy = step()
                failures = 0
            except Exception as error:
                if self.stop.is_set():
                    return
                failures += 1
                self.stop.wait(self._pause(name, error, failures))
                continue
            if not busy and wake is not None:
                wake.wait(IDLE_SECONDS)

    def _pause(self, name: str, error: Exception, failures: int) -> float:
        pause = min(MAX_BACKOFF, 2 ** min(failures, 10))
        if isinstance(error, TelegramError):
            self._note(error.code, f"{name} waits")
            if error.kind in ("unauthorized", "conflict"):  # a wrong token or a second copy: a person must look
                return max(pause, 60)
            return max(pause, error.retry_after)
        code = "queue_error" if isinstance(error, sqlite3.Error) else "internal_error"
        self._note(code, f"{name}: {type(error).__name__}")
        return pause

    def _note(self, code: str, detail: str = "") -> None:
        self._last_error = {"code": code, "at": int(self.now())}
        self.log(f"{code}{f' ({detail})' if detail else ''}")
