# Agent Feeds · agent-runner

Регулярні завдання агента за розкладом. Агент шукає в інтернеті через SeekRelay і зіставляє знахідки з профілем навичок. Перевірений результат записується в Knowledge Vault окремими нотатками для читання в Obsidian і подальшої індексації RAG.

Завдання з `output.sink: workroute` (зараз `jobs`, пошук вакансій під резюме) пишуть не у Vault, а картки в базу настільного застосунку «Рабочий маршрут» (Work Route): лише `INSERT OR IGNORE`, без зміни схеми й чужих записів. Застосунок має окремий репозиторій `work-route` (`DevShared/work-route/`, поруч із `PK & AMS`). Його README в розділі «Работает в связке» описує, як картки потрапляють у базу.

**Стан:** етап A3 виконано 11 грудня 2026, [smoke-тест](docs/a3-smoke-report.md) з реальною моделлю й SearXNG пройдено. Готові каркас, конфігурація, промпти, розклад, адаптер Vault, рендер, перевірка відповіді агента, дедуплікація, адаптери моделей OpenAI-сумісних серверів і Anthropic, цикл агента з пошуком через seekrelay-mcp, оркестрація запуску, журнал, розклад і команди `validate`, `run`, `tick`, `status` приймальні тести ядра та HTTP API для n8n (`serve`, `token create`) (A3-0…A3-12).

- [Специфікація](docs/specification.md)
- [Дорожня карта](docs/roadmap.md)
- [Smoke-тест A3-13](docs/a3-smoke-report.md) — запуски з реальною моделлю й SearXNG, знахідки перед A4
- [Відкладене рев’ю Copilot](docs/deferred-review.md) — задачі A3, які Copilot перевіряє після 1 січня 2027
- [Контракт seekrelay-mcp](docs/seekrelay-mcp-contract.md) — інструменти, поля, помилки для етапу A1
- [Інтеграція з n8n](docs/n8n-integration.md) — проєкт схеми, реалізація в A3 і A5
- [Контракт HTTP API раннера](docs/runner-api-contract.md) — `agent-runner serve` для n8n
- [План профілів пошуку вакансій (A5c)](docs/search-profiles-plan.md) — регіони, формати, ротація за днями
- Схеми: [завдання](src/agent_runner/schemas/task.schema.json), [відповідь агента](src/agent_runner/schemas/agent-output.schema.json), [налаштування раннера](src/agent_runner/schemas/runner.schema.json), [профіль користувача](src/agent_runner/schemas/profile.schema.json)
- Приклади: [tech-radar](examples/tasks/tech-radar.yaml), [jobs](examples/tasks/jobs.yaml), [промпти](examples/prompts/), [синтетичний профіль](examples/profile.md), [профіль користувача `profile.json`](examples/profile.example.json)

Робочі завдання, промпти, профілі моделей і `runner.yaml` зберігаються в `~/.config/pkams-agent-runner/`, стан і журнали — в `~/.local/state/pkams-agent-runner/`. У цьому каталозі лише код, схеми та синтетичні приклади.

## Розробка

Python 3.12+. Окреме середовище `agent-runner/.venv`. Точні версії залежностей — у `constraints.txt`.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -c constraints.txt -e .
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv/bin/python -m unittest discover -v
```

| Шлях | Зміст |
| --- | --- |
| `src/agent_runner/` | Пакет: `cli`, `domain` (об’єкти-значення), `interfaces` (межі для моделі, пошуку, Vault і годинника), `paths`, `errors`, `config` (завдання й `models.yaml`), `prompts` (читання промпту лише з `prompts/`), `schedule` (cron), `render` (нотатки й зведення), `vault_cli` (Vault через CLI `knowledge-service`), `sanitize` (нейтралізація тексту вебу), `ledger` (URL, повернені інструментами), `profile` (профіль навичок, перевірка на персональні дані, посилання на нотатки навичок), `answer` (перевірка відповіді агента й один повторний запит), `dedupe` (дедуплікація за ключами завдання, журнал хешів ключів), `model_openai` (адаптер OpenAI-сумісного сервера моделі), `model_anthropic` (адаптер API Anthropic через SDK), `bounds` (переписування аргументів пошуку й витягу до меж завдання), `search_mcp` (seekrelay-mcp як дочірній процес STDIO), `agent_loop` (цикл агента: інструменти, бюджети, облік URL, перевірка відповіді), `models` (вибір адаптера й ключ API зі змінної середовища), `settings` (`runner.yaml` і env-файл SeekRelay), `context` (початкові повідомлення моделі), `orchestrator` (один запуск від контексту до журналу), `journal` (журнали запусків і блокування раннера), `scheduler` (який слот розкладу пора виконати), `server` (HTTP API для n8n і токен) |
| `src/agent_runner/schemas/` | JSON-схеми завдання, `models.yaml`, `runner.yaml` і відповіді агента, входять у пакет |
| `tests/fixtures/vault/` | Синтетичний Vault: профіль навичок і дві машинні нотатки |
| `tests/helpers.py` | `make_sandbox()` копіює Vault, приклади завдань і `models.yaml` у тимчасовий каталог |

Тести не звертаються до мережі, реального Vault і каталогів `~/.config` та `~/.local/state`. Тести адаптера Vault запускають справжній CLI з `../knowledge-service/.venv` (або з `PKAMS_TEST_KS_ROOT`) на копії синтетичного Vault; без нього ці тести пропускаються.
