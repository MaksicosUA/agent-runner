# voice-inbox

A small service for a machine that is always on. It takes voice messages and texts from a private Telegram bot, transcribes the voice on the CPU and keeps everything in a queue until [agent-runner](../README.md) can turn it into notes. The workstation with the language model may be off meanwhile.

```text
Telegram ──► voice-inbox ──► n8n ──► agent-runner ──► Obsidian
             queue, speech model,      └─ result ──► the bot says what was written
             all replies of the bot
```

## What it takes care of

- **One owner.** Only the chat paired with a one-time code gets an answer. Everyone else is ignored in silence.
- **Nothing is lost.** Telegram may forget a message only after it is saved here. Every step is one SQLite transaction, replies included, so a power cut at any point costs nothing.
- **Nothing is doubled.** The same message, a repeated report or a restart does not make a second idea.
- **The speech model lives only as long as a recording.** It runs in a child process, gives its memory back and cannot take the service down.
- **No text in the log.** Only ids, lengths and error codes. The bot token never appears in an error.
- **Local API on loopback only**, with a Bearer token.

Recognition uses [transcribe.cpp](https://github.com/handy-computer/transcribe.cpp) with [Parakeet Ultra](https://huggingface.co/handy-computer/parakeet-ultra-gguf) (CC-BY-4.0). A 10-minute recording needs about 1.9 GB of memory.

## Setup

Python 3.12+ on Linux x86_64.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -c constraints.txt -e .
mkdir -p ~/.config/voice-inbox && cp config.example.toml ~/.config/voice-inbox/config.toml   # then edit it

.venv/bin/voice-inbox set-token   # asks for the token from @BotFather and does not show it
.venv/bin/voice-inbox pair        # shows a code; send it to the bot from your chat
.venv/bin/voice-inbox api-token   # the token for n8n
.venv/bin/voice-inbox check
.venv/bin/voice-inbox serve
```

[deploy/voice-inbox.service](deploy/voice-inbox.service) is a unit for the systemd of the user.

| Command | What it does |
|---|---|
| `status` | Numbers of ideas per state and the failed ones, without texts |
| `retry [ID]`, `drop ID` | Try failed ideas again, delete one |
| `transcribe FILE` | Print the text of a recording, nothing is queued |

In the chat: `/status`, `/retry`, `/help`.

## Local API

| Request | Body | Meaning |
|---|---|---|
| `GET /pending` | | Up to 10 texts for the runner, oldest first |
| `POST /items/{id}/sent` | `run_id` | The runner took the text |
| `POST /items/{id}/done` | `run_id`, `status`, `notes` | The notes exist; the bot names them |
| `POST /items/{id}/failed` | `run_id`, `code` | The run failed; the text is queued again after 15 minutes, then after an hour, then the user is told |
| `GET /health` | | Numbers and the last error code |

Each report can be repeated safely. A report from another run gets `409`.

## Tests

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv/bin/python -m unittest
```

They use an invented Telegram, a fake speech engine and temporary folders. Two of them start the real service process, kill it in the middle of a recording and check that the idea arrives once.

The design and the measurements are in [docs/voice-ideas.md](../docs/voice-ideas.md) (Ukrainian).
