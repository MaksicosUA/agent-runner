"""The few Bot API methods the service needs, over the standard library.

The bot token is part of every request path, so an exception of the HTTP layer must never travel further:
each one becomes a `TelegramError` that carries a fixed kind and nothing else.
"""

from collections.abc import Callable, Sequence
import http.client
import json
import os
from pathlib import Path
import re
import ssl
from typing import Any, Literal

HOST = "api.telegram.org"
MAX_FILE_BYTES = 20 * 1024 * 1024  # the Bot API gives bots no larger files
MAX_REPLY_BYTES = 8 * 1024 * 1024
FILE_PATH = re.compile(r"^[A-Za-z0-9_-]+(?:[/.][A-Za-z0-9_-]+)*$")
REQUEST_TIMEOUT = 30
MAX_RETRY_AFTER = 3600

Kind = Literal["network", "server", "rate_limited", "unauthorized", "conflict", "rejected", "file_too_large"]


class TelegramError(Exception):
    """`kind` says what to do: wait and repeat, or give up. The text is safe for a journal."""

    def __init__(self, kind: Kind, *, retry_after: int = 0) -> None:
        super().__init__(f"telegram_{kind}")
        self.kind = kind
        self.retry_after = retry_after

    @property
    def code(self) -> str:
        return f"telegram_{self.kind}"

    @property
    def temporary(self) -> bool:
        """Whether the same request may work later without a change."""
        return self.kind not in ("rejected", "file_too_large")


def _connect(timeout: float) -> http.client.HTTPConnection:
    return http.client.HTTPSConnection(HOST, timeout=timeout, context=ssl.create_default_context())


class Telegram:
    def __init__(self, token: str, *, connect: Callable[[float], http.client.HTTPConnection] = _connect) -> None:
        self._token = token
        self._connect = connect

    def __repr__(self) -> str:
        return "Telegram()"

    def get_me(self) -> str:
        """The username of the bot."""
        result = self._call("getMe", {})
        name = result.get("username") if isinstance(result, dict) else None
        if not isinstance(name, str):
            raise TelegramError("server")
        return name

    def get_updates(self, offset: int | None, *, timeout: int) -> list[dict[str, Any]]:
        """Wait up to `timeout` seconds for new messages. Asking with an offset confirms all earlier ones."""
        body: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message", "callback_query"], "limit": 100}
        if offset is not None:
            body["offset"] = offset
        result = self._call("getUpdates", body, timeout=timeout + 15)
        if not isinstance(result, list):
            raise TelegramError("server")
        return [update for update in result if isinstance(update, dict)]

    def send_message(self, chat_id: int, text: str, *, reply_to: int | None = None,
                     buttons: Sequence[tuple[str, str]] = ()) -> None:
        """Plain text: no parse mode, so nothing in a transcript can act as markup. `buttons` are label and data."""
        body: dict[str, Any] = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
        if reply_to is not None:
            body["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        if buttons:
            body["reply_markup"] = _keyboard(buttons)
        self._call("sendMessage", body)

    def set_buttons(self, chat_id: int, message_id: int, buttons: Sequence[tuple[str, str]]) -> None:
        """Replace the buttons under a message of the bot."""
        self._call("editMessageReplyMarkup", {
            "chat_id": chat_id, "message_id": message_id, "reply_markup": _keyboard(buttons)})

    def answer_button(self, query_id: str, text: str) -> None:
        """The short notice after a press. Without it the button of the app keeps spinning."""
        self._call("answerCallbackQuery", {"callback_query_id": query_id, "text": text}, timeout=10)

    def react(self, chat_id: int, message_id: int, emoji: str) -> None:
        self._call("setMessageReaction", {
            "chat_id": chat_id, "message_id": message_id, "reaction": [{"type": "emoji", "emoji": emoji}],
        })

    def download(self, file_id: str, target: Path) -> None:
        """Save a file under `target`. The name appears only when every byte is on the disk."""
        info = self._call("getFile", {"file_id": file_id})
        path = info.get("file_path") if isinstance(info, dict) else None
        if not isinstance(path, str) or len(path) > 300 or not FILE_PATH.match(path):
            raise TelegramError("server")
        size = info.get("file_size")
        if isinstance(size, int) and size > MAX_FILE_BYTES:
            raise TelegramError("file_too_large")
        part = target.with_name(target.name + ".part")
        connection = self._connect(REQUEST_TIMEOUT)
        try:
            try:
                connection.request("GET", f"/file/bot{self._token}/{path}")
                response = connection.getresponse()
                if response.status != 200:
                    raise _status_error(response.status)
                expected = response.length
                self._save(response, part, expected)
            except (OSError, http.client.HTTPException) as error:
                if isinstance(error, _DiskError):
                    raise error.reason from None
                raise TelegramError("network") from None
            os.replace(part, target)
        finally:
            connection.close()
            part.unlink(missing_ok=True)

    @staticmethod
    def _save(response: http.client.HTTPResponse, part: Path, expected: int | None) -> None:
        total = 0
        try:
            file = os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "wb")
        except OSError as error:
            raise _DiskError(error) from None
        with file:
            while chunk := response.read(64 * 1024):
                total += len(chunk)
                if total > MAX_FILE_BYTES:
                    raise TelegramError("file_too_large")
                try:
                    file.write(chunk)
                except OSError as error:
                    raise _DiskError(error) from None
            if expected is not None and total != expected:
                raise TelegramError("network")
            try:
                file.flush()
                os.fsync(file.fileno())
            except OSError as error:
                raise _DiskError(error) from None

    def _call(self, method: str, body: dict[str, Any], *, timeout: float = REQUEST_TIMEOUT) -> Any:
        connection = self._connect(timeout)
        try:
            connection.request("POST", f"/bot{self._token}/{method}", json.dumps(body).encode("ascii"),
                               {"Content-Type": "application/json"})
            response = connection.getresponse()
            status = response.status
            data = response.read(MAX_REPLY_BYTES + 1)
        except (OSError, http.client.HTTPException):
            raise TelegramError("network") from None
        finally:
            connection.close()
        if len(data) > MAX_REPLY_BYTES:
            raise TelegramError("server")
        try:
            reply = json.loads(data)
        except (ValueError, RecursionError):
            reply = None
        if status == 200 and isinstance(reply, dict) and reply.get("ok") is True:
            return reply.get("result")
        raise _status_error(status, reply)


def _keyboard(buttons: Sequence[tuple[str, str]]) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in buttons]]}


class _DiskError(OSError):
    """A local write failed. Kept apart from the network errors, which are OSError too."""

    def __init__(self, reason: OSError) -> None:
        super().__init__("disk")
        self.reason = reason


def _status_error(status: int, reply: Any = None) -> TelegramError:
    if status == 429:
        parameters = reply.get("parameters") if isinstance(reply, dict) else None
        wait = parameters.get("retry_after") if isinstance(parameters, dict) else None
        return TelegramError("rate_limited", retry_after=min(wait, MAX_RETRY_AFTER) if type(wait) is int else 5)
    if status in (401, 404) and (reply is not None or status == 401):
        return TelegramError("unauthorized")  # Telegram answers 404 to a token that is not a token at all
    if status == 409:
        return TelegramError("conflict")
    if 400 <= status < 500:
        return TelegramError("rejected")
    return TelegramError("server")


__all__: Sequence[str] = ("Telegram", "TelegramError", "MAX_FILE_BYTES")
