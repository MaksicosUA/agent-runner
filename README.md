# Agent Feeds · agent-runner

Регулярні завдання агента за розкладом. Агент шукає в інтернеті через SeekRelay і зіставляє знахідки з профілем навичок. Перевірений результат записується в Knowledge Vault окремими нотатками для читання в Obsidian і подальшої індексації RAG.

**Стан:** етап A0. Є специфікація, схеми й приклади, коду ще немає.

- [Специфікація](docs/specification.md)
- [Дорожня карта](docs/roadmap.md)
- [Контракт seekrelay-mcp](docs/seekrelay-mcp-contract.md) — інструменти, поля, помилки для етапу A1
- [Інтеграція з n8n](docs/n8n-integration.md) — проєкт схеми, реалізація в A3 і A5
- [Контракт HTTP API раннера](docs/runner-api-contract.md) — `agent-runner serve` для n8n
- Схеми: [завдання](schemas/task.schema.json), [відповідь агента](schemas/agent-output.schema.json)
- Приклади: [tech-radar](examples/tasks/tech-radar.yaml), [jobs](examples/tasks/jobs.yaml), [промпти](examples/prompts/), [синтетичний профіль](examples/profile.md)

Робочі завдання, промпти й профілі моделей зберігаються в `~/.config/pkams-agent-runner/`, стан і журнали — в `~/.local/state/pkams-agent-runner/`. У цьому каталозі лише код, схеми та синтетичні приклади.
