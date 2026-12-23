"""`voice-inbox`: set up the bot, run the service, look at the queue. No command prints a secret or a chat id."""

import argparse
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
import fcntl
import getpass
import hashlib
from importlib.util import find_spec
import os
from pathlib import Path
import secrets
import signal
import sys
import threading
import time

from . import __version__
from .api import make_server
from .config import (
    BOT_TOKEN, ConfigError, Paths, Settings, default_paths, load_settings, parse_listen, read_api_token,
    read_bot_token, read_chat_id, write_private,
)
from .service import Service
from .speech import ChildRecognizer, SpeechError
from .store import Item, Store, UnknownItem, WrongState
from .telegram import Telegram, TelegramError

PAIR_SECONDS = 600
PAIR_MAX_WRONG = 20


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="voice-inbox", description="A Telegram inbox for dictated ideas")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config-dir", help="settings and private files (default ~/.config/voice-inbox)")
    parser.add_argument("--data-dir", help="queue and recordings (default ~/.local/share/voice-inbox)")
    commands = parser.add_subparsers(dest="command", required=True)
    token = commands.add_parser("set-token", help="Ask for the bot token without showing it, check and save it")
    token.add_argument("--force", action="store_true", help="replace the saved token")
    pair = commands.add_parser("pair", help="Show a code; the chat that sends it to the bot becomes the owner")
    pair.add_argument("--force", action="store_true", help="replace the saved chat")
    api = commands.add_parser("api-token", help="Create the token of the local API")
    api.add_argument("--force", action="store_true", help="replace the token")
    commands.add_parser("check", help="Check settings, private files, the speech model and its libraries")
    speech = commands.add_parser("transcribe", help="Print the text of one recording; nothing is queued")
    speech.add_argument("file", type=Path)
    commands.add_parser("serve", help="Run the service")
    commands.add_parser("status", help="Show the queue without texts")
    retry = commands.add_parser("retry", help="Try failed ideas again")
    retry.add_argument("id", nargs="?", help="one idea; all failed ones without it")
    drop = commands.add_parser("drop", help="Delete a waiting, failed or finished idea")
    drop.add_argument("id")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    os.umask(0o077)
    try:
        return HANDLERS[args.command](args, default_paths(args.config_dir, args.data_dir))
    except (ConfigError, TelegramError, SpeechError) as error:
        print(f"voice-inbox: {error}", file=sys.stderr)
        return 2
    except UnknownItem:
        print("voice-inbox: no such idea", file=sys.stderr)
        return 2
    except WrongState:
        print("voice-inbox: this idea cannot be deleted while it is transcribed or a run has it", file=sys.stderr)
        return 2


def _set_token(args: argparse.Namespace, paths: Paths) -> int:
    if paths.bot_token.exists() and not args.force:
        raise ConfigError("the bot token is already saved; use --force to replace it")
    token = getpass.getpass("Bot token (not shown): ").strip()
    if not BOT_TOKEN.fullmatch(token):
        raise ConfigError("this is not a bot token; copy the whole line from @BotFather")
    name = Telegram(token).get_me()
    write_private(paths.bot_token, token, replace=args.force)
    print(f"Saved. The bot is @{name}.")
    return 0


def _pair(args: argparse.Namespace, paths: Paths) -> int:
    if paths.chat_id.exists() and not args.force:
        raise ConfigError("a chat is already paired; use --force to replace it")
    telegram = Telegram(read_bot_token(paths))
    with _only_one(paths):  # two programs cannot read the messages of one bot
        code = f"{secrets.randbelow(10**8):08d}"
        print(f"Send this code to the bot within {PAIR_SECONDS // 60} minutes: {code}", flush=True)
        chat = find_owner(telegram, code)
        write_private(paths.chat_id, str(chat), replace=args.force)
    print("Paired. The bot now listens to this chat only.")
    try:
        telegram.send_message(chat, "Підключено. Коли служба запуститься, надсилайте ідеї сюди.")
    except TelegramError:
        pass  # the pairing itself is saved
    return 0


def find_owner(telegram: Telegram, code: str, *, clock: Callable[[], float] = time.monotonic) -> int:
    """The private chat that sent `code`. Everything the bot got before is dropped: it is no idea yet."""
    deadline = clock() + PAIR_SECONDS
    offset, wrong = None, 0
    while (left := deadline - clock()) > 0:
        for update in telegram.get_updates(offset, timeout=max(1, min(25, int(left)))):
            if type(update.get("update_id")) is not int:
                continue
            offset = update["update_id"] + 1
            message = update.get("message")
            chat = message.get("chat") if isinstance(message, dict) else None
            if not isinstance(chat, dict) or chat.get("type") != "private" or type(chat.get("id")) is not int:
                continue
            text = message.get("text")
            if isinstance(text, str) and secrets.compare_digest(text.strip().encode("utf-8", "replace"), code.encode()):
                telegram.get_updates(offset, timeout=0)  # confirms the code, so that it does not become an idea
                return chat["id"]
            wrong += 1
            if wrong >= PAIR_MAX_WRONG:
                raise ConfigError("too many messages without the code; run `voice-inbox pair` again")
    raise ConfigError("the code did not arrive; run `voice-inbox pair` again")


def _api_token(args: argparse.Namespace, paths: Paths) -> int:
    write_private(paths.api_token, secrets.token_urlsafe(32), replace=args.force)
    print(f"Saved in {paths.api_token}")
    return 0


def _check(_: argparse.Namespace, paths: Paths) -> int:
    settings = load_settings(paths.config_file)
    problems = []
    for read in (read_bot_token, read_chat_id, read_api_token):
        try:
            read(paths)
        except ConfigError as error:
            problems.append(str(error))
    problems += _model_problems(settings, deep=True)
    for problem in problems:
        print(f"problem: {problem}")
    if not problems:
        print("ok: settings, private files, speech model and libraries")
    return 2 if problems else 0


def _model_problems(settings: Settings, *, deep: bool) -> list[str]:
    """`deep` reads the whole model and loads the libraries. The service must not: only its child needs them."""
    problems = []
    try:
        with settings.model.open("rb") as file:
            if deep and settings.model_sha256:
                if hashlib.file_digest(file, "sha256").hexdigest() != settings.model_sha256:
                    problems.append("the speech model does not match model_sha256")
    except OSError as error:
        problems.append(f"cannot read the speech model ({type(error).__name__})")
    for name in ("av", "numpy", "transcribe_cpp"):
        try:
            found = find_spec(name) is not None
            if found and deep:
                __import__(name)
        except Exception as error:
            problems.append(f"the library {name} does not load ({type(error).__name__})")
        else:
            if not found:
                problems.append(f"the library {name} is not installed")
    return problems


def _transcribe(args: argparse.Namespace, paths: Paths) -> int:
    print(ChildRecognizer(load_settings(paths.config_file)).run(args.file.absolute(), threading.Event()))
    return 0


def _serve(_: argparse.Namespace, paths: Paths) -> int:
    settings = load_settings(paths.config_file)
    telegram, chat_id, token = Telegram(read_bot_token(paths)), read_chat_id(paths), read_api_token(paths)
    problems = _model_problems(settings, deep=False)
    if problems:
        raise ConfigError(problems[0])
    host, port = parse_listen(settings.listen)
    with _only_one(paths), _store(paths) as store:
        paths.audio_dir.mkdir(mode=0o700, exist_ok=True)
        service = Service(store=store, telegram=telegram, recognizer=ChildRecognizer(settings), settings=settings,
                          chat_id=chat_id, audio_dir=paths.audio_dir)
        server = make_server(service, host=host, port=port, token=token)

        def stop(*_: object) -> None:  # in a thread: shutdown() waits for the loop that this handler interrupts
            threading.Thread(target=server.shutdown, daemon=True).start()

        # systemd, Ctrl-C and a closed terminal end the service the same orderly way.
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            if signal.getsignal(number) is not signal.SIG_IGN:  # under nohup SIGHUP stays ignored
                signal.signal(number, stop)
        service.start()
        service.log(f"{__version__} listens on {host}:{port}")
        try:
            server.serve_forever()
        finally:
            server.server_close()
            service.shut_down()
    return 0


def _status(_: argparse.Namespace, paths: Paths) -> int:
    with _store(paths) as store:
        print(" ".join(f"{state}={count}" for state, count in store.counts().items()),
              f"replies={store.replies_waiting()}")
        for item in store.droppable():
            print(f"{item.id} {item.source} {_why(item)}")
    return 0


def _why(item: Item) -> str:
    if item.state == "failed":
        return item.error or "failed"
    return "waiting for the runner" if item.approved else "waiting for your decision"


def _retry(args: argparse.Namespace, paths: Paths) -> int:
    with _store(paths) as store:
        print(f"{store.retry(args.id)} queued again")
    return 0


def _drop(args: argparse.Namespace, paths: Paths) -> int:
    with _store(paths) as store:
        store.drop(args.id)
    print("deleted; the recording goes with the next cleanup")
    return 0


@contextmanager
def _store(paths: Paths) -> Iterator[Store]:
    paths.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = Store(paths.database)
    try:
        yield store
    finally:
        store.close()


@contextmanager
def _only_one(paths: Paths) -> Iterator[None]:
    paths.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with paths.lock.open("w") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ConfigError("voice-inbox is already running; stop it first") from None
        yield


HANDLERS: dict[str, Callable[[argparse.Namespace, Paths], int]] = {
    "set-token": _set_token, "pair": _pair, "api-token": _api_token, "check": _check, "transcribe": _transcribe,
    "serve": _serve, "status": _status, "retry": _retry, "drop": _drop,
}
