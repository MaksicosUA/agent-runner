# voice-inbox

A small service for a machine that is always on. It takes voice messages and texts from a private Telegram bot, transcribes the voice on the CPU and keeps everything in a queue. You decide with a button which texts go on, and [agent-runner](../README.md) turns those into notes. The workstation with the language model may be off meanwhile.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../docs/assets/voice-dark.svg">
  <img alt="Way of a dictated idea: a message to a private Telegram bot is checked, saved in a queue and transcribed on an always-on server, and the bot shows the text with two buttons; an approved text goes through n8n to the runner on the workstation, a deleted one is gone; the local model splits it into ideas, every section is checked against a quote, one note per idea is written and the bot names it; strangers are ignored, a recording that fails three times is kept for a retry, and a text the model cannot sort is saved as it is." src="../docs/assets/voice-light.svg">
</picture>

voice-inbox is the upper row. An n8n workflow asks it for approved texts every 5 minutes and reports back what became of them, see [the design](../docs/voice-ideas.md#n8n--af--ideas).

## What it takes care of

- **One owner.** Only the chat paired with a one-time code gets an answer. Everyone else is ignored in silence.
- **You decide.** The bot shows what it heard with two buttons, send on or delete. Without a press a text just waits, and no model ever sees it.
- **Nothing is lost.** Telegram may forget a message only after it is saved here. Every step is one SQLite transaction, replies included, so a power cut at any point costs nothing.
- **Nothing is doubled.** The same message, a repeated report or a restart does not make a second idea.
- **The speech model lives only as long as a recording.** It runs in a child process, gives its memory back and cannot take the service down.
- **No text in the log.** Only ids, lengths and error codes. The bot token never appears in an error.
- **Local API on loopback only**, with a Bearer token.

Recognition uses [transcribe.cpp](https://github.com/handy-computer/transcribe.cpp) with [Parakeet Ultra](https://huggingface.co/handy-computer/parakeet-ultra-gguf) (CC-BY-4.0). A 10-minute recording needs about 1.9 GB of memory. On a two-core server without AVX2 it takes 5 minutes, one minute of speech takes 30 seconds.

## Setup

Python 3.12+ on Linux x86_64.

The service gets a folder of its own, so later changes in this checkout do not touch it.

```bash
V=~/.local/share/voice-inbox
python3.12 -m venv $V/venv
$V/venv/bin/pip install -c constraints.txt .
curl -L --create-dirs -o $V/models/parakeet-ultra-Q8_0.gguf \
  https://huggingface.co/handy-computer/parakeet-ultra-gguf/resolve/main/parakeet-ultra-Q8_0.gguf   # 0.7 GB
mkdir -p ~/.config/voice-inbox
cp config.example.toml ~/.config/voice-inbox/config.toml   # then edit it

export PATH=$V/venv/bin:$PATH
voice-inbox set-token   # asks for the token from @BotFather and does not show it
voice-inbox pair        # shows a code; send it to the bot from your chat
voice-inbox api-token   # the token for n8n
voice-inbox check
voice-inbox serve       # a first try by hand, Ctrl-C ends it
```

[deploy/voice-inbox.service](deploy/voice-inbox.service) runs it under the systemd of the user:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/voice-inbox.service ~/.config/systemd/user/
systemctl --user enable --now voice-inbox
loginctl enable-linger   # keeps it running while nobody is logged in
```

| Command | What it does |
|---|---|
| `status` | Numbers of ideas per state, then the ids of waiting and failed ones, without texts |
| `retry [ID]`, `drop ID` | Try failed ideas again; delete an idea that waits, failed or is finished |
| `transcribe FILE` | Print the text of a recording, nothing is queued |

In the chat: `/review` shows again what waits for your decision; also `/status`, `/retry`, `/help`.

## Local API

| Request | Body | Meaning |
|---|---|---|
| `GET /pending` | | Up to 10 approved texts for the runner, oldest first |
| `POST /items/{id}/sent` | `run_id` | The runner took the text |
| `POST /items/{id}/done` | `run_id`, `status`, `notes` | The notes exist; the bot names them |
| `POST /items/{id}/failed` | `run_id`, `code` | The run failed; the text is queued again after 15 minutes, then after an hour, then the user is told |
| `GET /health` | | Numbers and the last error code; `status` is `broken` when a worker of the service has died |

Each report can be repeated safely. A report from another run gets `409`.

## Tests

```bash
python3.12 -m venv .venv
.venv/bin/pip install -c constraints.txt -e .
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv/bin/python -m unittest
```

They use an invented Telegram, a fake speech engine and temporary folders. Some start the real service process, stop it or cut its power in the middle of a recording, and check that the idea arrives once.

The design and the measurements are in [docs/voice-ideas.md](../docs/voice-ideas.md) (Ukrainian).
