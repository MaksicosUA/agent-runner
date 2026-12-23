"""Everything the bot says. Plain text, no markup; at most 4096 characters, the limit of Telegram."""

from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
import re
from typing import Any

MAX_MESSAGE_CHARS = 4096
_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2} · ")

HELP = (
    "Надішліть голосове або текст з ідеєю. Я покажу, що розпізнав, і спитаю, чи віддавати це на розбір. "
    "Після вашої згоди, коли робоча станція увімкнена, ідея стане нотаткою в Obsidian.\n\n"
    "/review — показати те, що чекає на ваше рішення\n"
    "/status — що зараз у черзі\n"
    "/retry — ще раз спробувати те, що не вдалося"
)
UNKNOWN_COMMAND = "Такої команди немає. Є /review, /status, /retry і /help."
UNSUPPORTED = "Я приймаю лише голосові повідомлення й текст."
ACCEPTED_TEXT = "Прийняв. Віддати на розбір?"
NOT_TAKEN = "Не зміг обробити ваше повідомлення й пропустив його. Надішліть ідею ще раз, інакше сформульовану."
UPGRADED = "Тепер я віддаю на розбір лише те, що ви схвалили. Є ідеї, які чекають на ваше рішення: /review — показати."
NOTHING_TO_REVIEW = "Нічого не чекає на рішення."
APPROVE, DELETE = "✅ На розбір", "🗑 Видалити"
# What a press led to: the label that replaces the buttons, and the notice on the screen.
DECISIONS = {
    "approved": ("✅ Віддано на розбір", "Віддано. Нотатка з'явиться, коли робоча станція її запише."),
    "deleted": ("🗑 Видалено", "Видалено."),
    "taken": ("✅ Віддано на розбір", "Уже віддано на розбір."),
    "done": ("✅ Розібрано", "Цю ідею вже розібрано."),
    "failed": ("⚠️ Не вдалося розібрати", "Розбір не вдався. /retry — спробувати ще раз."),
    "unknown": ("Немає в черзі", "Цієї ідеї вже немає в черзі."),
}
FILE_TOO_LARGE = "Файл завеликий: Telegram віддає ботам не більше 20 МБ. Надішліть коротше голосове."

_SPEECH = {
    "no_speech": "Не почув у записі слів. Надиктуйте ще раз.",
    "too_long": "Запис задовгий. Розділіть його на кілька голосових.",
    "text_too_long": "Запис задовгий. Розділіть його на кілька голосових.",
    "bad_audio": "Не вдалося прочитати цей запис. Надішліть ще раз.",
    "telegram_file_too_large": FILE_TOO_LARGE,
}


def too_long(limit_seconds: int) -> str:
    return f"Запис задовгий: приймаю до {limit_seconds // 60} хв. Розділіть його на кілька голосових."


def accepted_voice(text: str, preview_chars: int) -> str:
    return f"Прийняв. Розпізнав так:\n\n{_preview(text, preview_chars)}"


def review(text: str, preview_chars: int) -> str:
    return f"Чекає на ваше рішення:\n\n{_preview(text, preview_chars)}"


def _preview(text: str, limit: int) -> str:
    text = text.strip()  # a cut that holds nothing but spaces would have no last word
    return text if len(text) <= limit else text[:limit].rsplit(None, 1)[0] + "…"


def speech_failed(code: str) -> str:
    return _SPEECH.get(code, "Не вдалося розпізнати запис. Він збережений: /retry — спробувати ще раз.")


def run_failed(code: str) -> str:
    return f"Не вдалося записати ідею ({code}). Текст збережений: /retry — спробувати ще раз."


def written(status: str, notes: Sequence[Mapping[str, Any]]) -> str:
    """`notes` are `{"path", "projects"}`. The runner names a note `<date> · <title>.md`."""
    lines = []
    for note in notes:
        title = _DATE_PREFIX.sub("", PurePosixPath(note["path"]).stem)
        projects = ", ".join(note.get("projects") or ())
        lines.append(f"{title} · {projects}" if projects else title)
    head = "Записав" if status == "succeeded" else "Записав, але модель упоралася не з усім. Перегляньте нотатку"
    text = f"{head}: {lines[0]}" if len(lines) == 1 else f"{head}:\n" + "\n".join(f"• {line}" for line in lines)
    return text if len(text) <= MAX_MESSAGE_CHARS else text[: MAX_MESSAGE_CHARS - 1] + "…"


def queue_status(counts: Mapping[str, int], undecided: int) -> str:
    waiting = counts["transcribed"] + counts["sent"] - undecided
    if not (counts["received"] or undecided or waiting or counts["failed"]):
        return "Черга порожня."
    lines = [f"Розпізнаю: {counts['received']}", f"Чекають на запис в Obsidian: {waiting}"]
    if undecided:
        lines.insert(1, f"Чекають на ваше рішення: {undecided}. /review — показати")
    if counts["failed"]:
        lines.append(f"Не вдалося: {counts['failed']}. /retry — спробувати ще раз")
    return "\n".join(lines)


def retried(count: int) -> str:
    return f"Пробую ще раз: {count}." if count else "Немає чого повторювати."
