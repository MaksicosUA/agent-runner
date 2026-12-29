# Agent Feeds · agent-runner

Scheduled tasks for an AI agent that runs on a local language model. The agent searches the web, compares what it finds with a skills profile and returns a structured answer. The runner checks that answer in code before anything is saved: as notes in an Obsidian vault, or as cards in the [Work Route](https://github.com/MaksicosUA/work-route) desktop app.

Two tasks run on it today:

| Task | What it finds | Where the result goes |
|---|---|---|
| `tech-radar` | New tools and releases that match the user's stack | Notes and a daily digest in the vault |
| `jobs` | Job postings that match the skills profile | Cards in the Work Route database |

## How a run works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/system-dark.svg">
  <img alt="Searches and voice ideas in one queue: n8n ticks the runner every 15 minutes and hands over approved ideas from the Telegram bot, tasks run one at a time, context comes from the user profile and the vault, the local model calls web search in a loop within a budget, the answer is checked, and the result becomes cards in the Work Route database, whose pages are then checked by rules and closed jobs archived, or notes in the vault; contacts in the profile or an answer broken twice stop a search run." src="docs/assets/system-light.svg">
</picture>

1. **Schedule.** n8n calls `POST /tick`; the runner decides which task is due. A due task waits while the search service or the model server is down. Tasks run one at a time, because there is one model.
2. **Context.** The prompt, the profile, the limits and the titles already found. The profile is a vault note or, for `jobs`, the user profile that Work Route keeps; roles, levels, languages, formats and pay come from it, not from the code or the prompt. It is checked for contact data first, and a run stops if it finds any.
3. **Agent loop.** The model calls `web_search` and `web_extract` over MCP. The code enforces the budgets for searches, turns, tokens and time.
4. **Answer check.** The answer must match a JSON schema and may cite only URLs that the tools really returned. A broken answer gets one retry.
5. **Write.** Duplicates are dropped, web text is neutralised, and the result is written. Every run leaves a journal.
6. **Posting check** (optional, `workroute.check_postings`). Apart from the queue and without the model, the server opens the pages of saved jobs and marks the closed ones in Work Route. It tells whether a posting is still open, not whether the job is real. With `workroute.employer_model` it also looks for the employer on request: the model picks the site from search results, code checks everything else. The rules and their sources are in the [Work Route docs](https://github.com/MaksicosUA/work-route/blob/main/docs/vacancy-check/README.md).

## Voice ideas

Dictate an idea to a private Telegram bot, approve it with a button, and it becomes a note in the vault, linked to the right project. This works while the workstation is off: the message waits in a queue on a small server.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/voice-dark.svg">
  <img alt="Way of a dictated idea: a message to a private Telegram bot is checked, saved in a queue and transcribed on an always-on server, and the bot shows the text with two buttons; an approved text goes through n8n to the runner on the workstation, a deleted one is gone; the local model splits it into ideas, every section is checked against a quote, one note per idea is written and the bot names it; strangers are ignored, a recording that fails three times is kept for a retry, and a text the model cannot sort is saved as it is." src="docs/assets/voice-light.svg">
</picture>

1. **On the server**, [voice-inbox](voice-inbox/) saves the message, turns speech into text on the CPU and shows what it understood. One minute of speech takes about half a minute.
2. **You decide.** Under the text are two buttons: send it on or delete it. Without a press it just waits, so a slip of the tongue never becomes a note.
3. **On the workstation**, the runner puts the text into the same queue as the searches. The local model splits it into ideas; a section without a real quote from the message is dropped.
4. **In the vault**, every idea gets its own note with the exact words of the message. If the model fails, the note holds the text alone.

Status on 24 December 2026: the whole path is in use. The first real notes were written on 23 December, and the n8n workflow between the two machines has run on its own schedule since the next day. The design, the measurements and what is still open are in [docs/voice-ideas.md](docs/voice-ideas.md).

## Design decisions

- **The model never writes anything itself.** It returns data; code checks it and writes it.
- **Web text is untrusted.** It is framed as data for the model and neutralised before it reaches a note.
- **Vault writes go through a separate tool**, `knowledge-service`, limited to the agent's own folders. Work Route rows are only added, never changed or deleted.
- **Dry runs.** `--dry-run` does everything except the writes, so prompts can be compared safely.
- **Models are interchangeable.** Adapters exist for OpenAI-compatible servers (such as llama.cpp) and for the Anthropic API.

## Getting started

You need Python 3.12+. Exact dependency versions are in `constraints.txt`.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -c constraints.txt -e .
.venv/bin/agent-runner --help
```

Tasks, prompts, model profiles and `runner.yaml` live in `~/.config/pkams-agent-runner/`; state and journals in `~/.local/state/pkams-agent-runner/`. This repository holds only code, schemas and made-up examples: [tasks](examples/tasks/), [prompts](examples/prompts/), [skills profile](examples/profile.md), [user profile](examples/profile.example.json), [a `jobs` task on the Work Route profile](examples/workroute/).

The commands are `validate`, `run`, `idea` (turns a dictated text into idea notes, see [voice ideas](docs/voice-ideas.md)), `tick`, `status`, `report` (compares prompt variants), `serve` (the HTTP API for n8n) and `token create`.

## Tests

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv/bin/python -m unittest discover
```

There are 834 tests. They use no network, no real vault and no user folders. The tests of the vault adapter run the real `knowledge-service` command on a temporary copy of a made-up vault; point `PKAMS_TEST_KS_ROOT` at that project, otherwise they are skipped.

## Documentation

The commit history and the documents below keep the whole path of the project: plans, decisions, reviews and mistakes. The detailed documents are in Ukrainian.

- [Roadmap](docs/roadmap.md): stages with dates and results
- [Specification](docs/specification.md)
- [Voice ideas](docs/voice-ideas.md): design, speech model measurements and stages
- [HTTP API contract](docs/runner-api-contract.md) and [n8n integration](docs/n8n-integration.md)
- [Search tools contract](docs/seekrelay-mcp-contract.md)
- [First smoke test with a real model](docs/a3-smoke-report.md)
- [Review log](docs/deferred-review.md): who wrote each task and how it was checked
- [Plan of job search profiles](docs/search-profiles-plan.md): the current work
- Schemas: [task](src/agent_runner/schemas/task.schema.json), [agent answer](src/agent_runner/schemas/agent-output.schema.json), [runner settings](src/agent_runner/schemas/runner.schema.json), [user profile](src/agent_runner/schemas/profile.schema.json)

## License

[MIT](LICENSE)
