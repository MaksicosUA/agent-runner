# Відкладене рев’ю Copilot

**Стан:** Copilot недоступний до 1 січня 2027 через ліміти. До того часу кожну задачу A3 перевіряє лише Claude: власний прогін тестів, звірка зі специфікацією задачі по пунктах і рев’ю коду. Після повернення лімітів Copilot окремо перевіряє кожну задачу з таблиці нижче.

## Порядок після 1 січня 2027

1. Для кожного рядка без позначки «перевірено» Copilot отримує diff діапазону комітів і запит за шаблоном нижче.
2. Зауваження Copilot порівнюються з рев’ю Claude. Блокувальне зауваження стає окремою задачею-виправленням з тестом, який відтворює проблему.
3. Рядок позначається «перевірено» з датою та підсумком.

Diff задачі: `git diff <база>..<кінець>` у `agent-runner/`. Якщо до того часу з’явиться віддалений репозиторій, кожну задачу можна оформити окремою гілкою від `<база>` і PR для рев’ю.

## Задачі, які чекають рев’ю

| Задача | База | Кінець | Файли | Виконавець | Рев’ю Claude | Copilot |
| --- | --- | --- | --- | --- | --- | --- |
| A3-0 каркас | `4f8ffd2` | `87d2093` | `pyproject.toml`, `src/agent_runner/*`, `tests/*` | Claude | — (власна робота) | чекає |
| A3-1 prep: схема `models.yaml` | `87d2093` | `71788ee` | `src/agent_runner/schemas/models.schema.json`, `tests/test_scaffold.py` | Claude | — (власна робота) | чекає |
| A3-1 завантаження конфігурації | `71788ee` | `c682cb3` | `src/agent_runner/config.py`, `tests/test_config.py` | Qwen, 1 раунд доробки | ПРИЙНЯТИ | чекає |
| A3-1 fix: значення полів у помилках | `c682cb3` | `23d9521` | `src/agent_runner/config.py`, `tests/test_config.py` | Claude | — (власна робота) | чекає |
| A3-2 обмеження шляху промпту | `23d9521` | `1158716` | `src/agent_runner/prompts.py`, `tests/test_prompts.py` | Claude | — (власна робота) | чекає |
| A3-3 розклад cron | `1158716` | `33f0a7e` | `src/agent_runner/schedule.py`, `tests/test_schedule.py`, `src/agent_runner/config.py`, `tests/test_config.py` | Qwen, 1 раунд доробки, добивка Claude (дублікати тесту, умова `N/S`) | ПРИЙНЯТИ | чекає |
| A3-4 адаптер CLI `knowledge-service` | `33f0a7e` | `946aa19` | `src/agent_runner/vault_cli.py`, `src/agent_runner/domain.py`, `src/agent_runner/interfaces.py`, `tests/test_vault_cli.py`, `tests/helpers.py` | Claude | — (власна робота) | чекає |
| A3-5 рендер нотаток і зведення | `946aa19` | `738cb13` | `src/agent_runner/render.py`, `tests/test_render.py` | Qwen, 1 раунд доробки, добивка Claude (`test_different_paths` без setUp) | ПРИЙНЯТИ | чекає |
| A3-6 перевірка відповіді, облік URL, профіль, нейтралізація | `738cb13` | `3133d7b` | `src/agent_runner/{answer,ledger,profile,sanitize}.py`, `domain.py`, `errors.py`, `interfaces.py`, `vault_cli.py`, `render.py`, `tests/test_{answer,ledger,profile,sanitize,render,vault_cli}.py` | Claude | — (власна робота) | чекає |
| A3-7 дедуплікація та журнал ключів | `3133d7b` | `0eb865b` | `src/agent_runner/dedupe.py`, `tests/test_dedupe.py` | Qwen, 1 раунд доробки, добивка Claude (невживані імпорти, вкладений `try` в `append`) | ПРИЙНЯТИ | чекає |
| A3-8 адаптер OpenAI-сумісної моделі | `0eb865b` | `e3c5340` | `src/agent_runner/{model_openai,models}.py`, `domain.py` (`ToolCall.invalid_arguments`), `pyproject.toml` (`httpx2`), `tests/test_model_openai.py` | Claude | — (власна робота) | чекає |
| A3-8b адаптер Anthropic | `e3c5340` | `2dc4b80` | `src/agent_runner/{model_anthropic,models,model_openai}.py`, `domain.py` (`replay`, `is_error`, `served_model`), `pyproject.toml` (`anthropic`), `tests/test_model_{anthropic,openai}.py` | Claude | — (власна робота) | чекає |
| A3-9 цикл агента як MCP-хост | `2dc4b80` | `f7cf018` | `src/agent_runner/{agent_loop,bounds,search_mcp}.py`, `errors.py` (`SearchServerError`), `tests/test_{agent_loop,bounds,search_mcp}.py`, `tests/fakes.py`, `tests/fixtures/fake_seekrelay_mcp.py` | Claude | — (власна робота) | чекає |
| A3-10 оркестрація, журнал, розклад, CLI | `f7cf018` | `f50858a` | `src/agent_runner/{orchestrator,context,journal,scheduler,settings,cli}.py`, `schemas/runner.schema.json`, `paths.py`, `errors.py` (`TaskDisabled`), `agent_loop.py` (закриття корутини після вичерпаного часу), `tests/test_{orchestrator,run_vault,cli,journal,scheduler,settings}.py`, `tests/fakes.py` (`FakeVault`) | Claude | — (власна робота) | чекає |
| A3-11 приймальні тести ядра | `f50858a` | `72a3f7d` | `tests/test_acceptance.py` | Qwen, без доробки; добивка Claude (`summary` у `item()` коротша за `minLength` 20 — помилка специфікації Claude; перевірка перших запусків і повного дубліката в серії) | ПРИЙНЯТИ | чекає |
| A3-12 HTTP API `serve` і `token create` | `72a3f7d` | `d829967` | `src/agent_runner/{server,orchestrator,journal,cli}.py`, `tests/test_scaffold.py` | Claude | — (власна робота); тести — окремий рядок Qwen | чекає |
| A3-12 тести HTTP API | `d829967` | `a3dbcb1` | `tests/test_server.py` | Qwen, 1 раунд доробки; добивка Claude (`bytes` проти `str` у перевірці повідомлення, тіло понад 4 KiB без зайвого поля) | ПРИЙНЯТИ | чекає |
| A3-13 звіт smoke-тесту | `a3dbcb1` | `8764369` | `docs/a3-smoke-report.md`, `docs/roadmap.md`, `README.md` | Claude | — (власна робота) | чекає |
| A3-13 fix: `model_output_truncated` | `8764369` | наступний коміт | `src/agent_runner/agent_loop.py`, `tests/test_agent_loop.py`, `docs/specification.md`, `docs/a3-smoke-report.md` | Claude | — (власна робота) | чекає |
| A4-1 нормалізація навичок, українські причини відхилення | `db1f675` | наступний коміт | `src/agent_runner/{answer,render}.py`, `tests/test_{answer,render}.py`, `docs/specification.md` | Qwen, 1 раунд доробки (рівень брався зі змінної попереднього циклу) | ПРИЙНЯТИ | чекає |
| A4-2 статистика запуску в зведенні | `8999345` | наступний коміт | `src/agent_runner/{render,orchestrator}.py`, `tests/test_{render,orchestrator}.py`, `docs/specification.md` | Qwen, без доробки | ПРИЙНЯТИ | чекає |
| A4-3 повтор HTTP 500 | `1aec55e` | наступний коміт | `src/agent_runner/model_openai.py`, `tests/test_model_openai.py`, `docs/specification.md` | Qwen, без доробки | ПРИЙНЯТИ | чекає |
| A4-4 тип і повідомлення помилки сервера в `ModelError` | `a8803c2` | наступний коміт | `src/agent_runner/{errors,model_openai,model_anthropic}.py`, `tests/test_model_{openai,anthropic}.py` | Qwen, 1 раунд доробки (тіло не обрізалося до 4 КіБ; невалідний JSON у двох тестах); добивка Claude (зайвий імпорт, docstring) | ПРИЙНЯТИ | чекає |
| A4-5 `detail.server_error` у журналі | `f97ad02` | наступний коміт | `src/agent_runner/orchestrator.py`, `tests/test_orchestrator.py`, `docs/{runner-api-contract,specification}.md` | Qwen, без доробки | ПРИЙНЯТИ | чекає |
| A4-6 перевірки в коді: не-ліцензії, слабке перше джерело, застарілі джерела | `50255c2` | наступний коміт | `src/agent_runner/{answer,domain,render,agent_loop,orchestrator}.py`, `tests/test_{answer,agent_loop}.py`, `docs/{runner-api-contract,specification}.md` | Qwen4 (перша задача на qwen4-35b-a3b), без доробки; добивка Claude (місце `window_days_for`) | ПРИЙНЯТИ | чекає |
| A4-7 варіанти промпту для пробних запусків | `02c713b` | наступний коміт | `src/agent_runner/{errors,prompts,orchestrator,server,cli}.py`, `tests/test_{prompts,orchestrator,server,cli}.py`, `docs/{runner-api-contract,specification}.md` | Qwen4, 1 раунд доробки (назва варіанта бралася з `.md`, перелік був завжди порожній; тест очікував перевірку вмісту в переліку); добивка Claude (помилки `UnknownPrompt`/`InvalidRequest` у `_open`, порядок імпортів, документація, заглушка шляху Vault) | ПРИЙНЯТИ | чекає |
| A4-8 звіт порівняння варіантів промпту (`report`, `GET /report`) | `84ee99b` | наступний коміт | `src/agent_runner/{report,cli,server}.py`, `tests/test_{report,scaffold}.py`, `docs/deferred-review.md` | Qwen4, 1 раунд доробки (тест на поля неправильного типу успадковував значення за замовчуванням); добивка Claude (`report` у переліку команд `test_scaffold`) | ПРИЙНЯТИ | чекає |
| A4-9 пауза між пошуками й статус `search_unavailable` | `d6dc678` | `652c02c` | `src/agent_runner/{agent_loop,config,domain,errors}.py`, `src/agent_runner/schemas/task.schema.json`, `examples/tasks/{tech-radar,jobs}.yaml`, `tests/test_{search_pacing,agent_loop}.py`, `docs/{specification,roadmap,deferred-review}.md` | Qwen4, без доробки; добивка Claude (наявний тест `test_errors_become_tool_messages` очікує тепер `SearchUnavailable`, усі його перевірки збережено; документація) | ПРИЙНЯТИ | чекає |
| A4-11 хід запуску й хронологія кроків (`progress`, `detail.timeline`) | `b15f685` | `ec9976f` | `src/agent_runner/{progress,agent_loop,orchestrator}.py`, `tests/test_progress.py`, `docs/{runner-api-contract,specification,roadmap,deferred-review}.md` | Qwen4, без доробки; добивка Claude (у трьох тестах виправлено підготовку: конструктор `ToolCallError`, джерело відповіді з пошуку цього запуску, лічильник `on_change`; перевірки не послаблено; документація) | ПРИЙНЯТИ | чекає |
| A4-10a файли промптів: читання з метаданими, запис варіанта з історією | `9227cba` | `64637ae` | `src/agent_runner/{prompts,errors,paths}.py`, `tests/test_prompt_files.py` | Qwen4, без доробки; добивка Claude (права 0700 для проміжної теки історії: `mkdir(parents=True)` ігнорує `mode`; `OSError` під час копії й читання як `prompt_write_failed`; ліміт суфікса `-99`; тест на незмінність основного промпту посилено) | ПРИЙНЯТИ | чекає |
| A4-10b HTTP-маршрути промптів (`GET`/`PUT /tasks/{task}/prompts…`) | `64637ae` | `6b78151` | `src/agent_runner/server.py`, `tests/test_prompt_routes.py`, `docs/{runner-api-contract,roadmap,deferred-review}.md` | Qwen4, 1 повторний прогін (перший раз модель попросила додати файли замість коду; у специфікацію додано розділ фактів); добивка Claude (docstring, зайвий імпорт, тест на порожній каталог після помилкових тіл посилено; документація) | ПРИЙНЯТИ | чекає |
| A5-1 шар зберігання Work Route (`workroute.py`: картка з пункту агента, перевірка за правилами застосунку, читання карток, `INSERT OR IGNORE` без перезапису) | `7e849eb` | `b9d33fb` | `src/agent_runner/{errors,workroute}.py`, `tests/test_workroute.py` | Qwen4: код і 19 тестів написано з першого разу, але aider не застосував відповідь (файли лишилися порожніми; ймовірно, через блоки коду в міркуваннях моделі), Claude переніс файли з `.aider.chat.history.md` без змін; добивка Claude (`BEGIN IMMEDIATE` під обробкою помилок, `published_at: None`, `from None`, відносні імпорти; у тесті шляхів виправлено підготовку — «відсутній» файл був тим самим, що й база; додано перевірки дати без джерела й бази без таблиці) | ПРИЙНЯТИ | чекає |
| A5-2a конфігурація: `output.sink` (`vault`/`workroute`) у файлі завдання, `workroute.db` у `runner.yaml` | `95cc37e` | `13fbc09` | `src/agent_runner/{config,domain,settings}.py`, `src/agent_runner/schemas/{task,runner}.schema.json`, `tests/test_workroute_config.py` | Qwen4 з першого разу; aider знову не застосував відповідь, файли перенесено з журналу без змін; добивка Claude (у тесті додано випадок `workroute: {}`, бо `workroute:` без значення перевіряв тип, а не обов’язковий `db`) | ПРИЙНЯТИ | чекає |
| A5-2b оркестратор: `output.sink: workroute` — історія з карток, дедуплікація з базою (id або компанія + посада), запис карток одним `INSERT OR IGNORE`, `positions` і `detail.cards` у журналі, `cards_created` | `c72db2d` | `7b41dbb` | `src/agent_runner/{orchestrator,cli,domain}.py`, `tests/test_orchestrator_workroute.py` | Qwen4: 4 відповіді в одній сесії (після першої попросив файли й сам виправив регрес у гілці зведення); aider застосував лише останню (тести), код перенесено з журналу — найновіша версія кожного файла; добивка Claude (заглушка «не указано» в компанії більше не робить вакансії однаковими; тест на це) | ПРИЙНЯТИ | чекає |
| A5-3a навички поза профілем у `skills_gap` для `output.sink: workroute` (`free_gaps` в `AnswerChecker`, правило `{skills_rule}` у системному повідомленні) | `f9e80df` | `333289a` | `src/agent_runner/{answer,agent_loop,context}.py`, `tests/test_free_gaps.py` | Qwen4: 4 відповіді, aider застосував лише зламаний `examples/tasks/tech-radar.yaml` (відновлено з git); код перенесено з журналу — найновіша версія кожного файла, без змін; Claude перевірив, що системне й користувацьке повідомлення завдання `vault` байт у байт збігаються з попередньою версією | ПРИЙНЯТИ | чекає |
| A5-3b `context.notes`: до трьох нотаток Vault про користувача в контексті моделі (перевірка особистих даних, 16 KiB, розділ «About the user» з правилом для пошукових запитів) | `d6a5c53` | `eb09d43` | `src/agent_runner/{config,profile,context,orchestrator}.py`, `tests/test_context_notes.py`; prep `d6a5c53`: `schemas/task.schema.json`, `domain.py` | Qwen4: 3 відповіді, aider застосував лише тести; код перенесено з журналу без змін | ПРИЙНЯТИ | чекає |
| A5c-P1 контракт профілю користувача `profile.json` (`profile.schema.json` версії 1, приклад без особистих даних, однакові копії в `work-route/docs/profile/`) | `7522c5f` | `5eb29f5` | `src/agent_runner/schemas/{__init__.py,profile.schema.json}`, `examples/profile.example.json`, `tests/test_profile_schema.py`, `tests/test_scaffold.py`; у `work-route` — `bf2f77c` | Claude (контракт між програмами, без aider) | ПРИЙНЯТИ: 626 тестів, кожен із 17 зламаних документів відхиляється з очікуваної причини, копії збігаються байт у байт | чекає |

Нові задачі A3 додаються в цю таблицю під час коміту. Для власних задач Claude, позначених «наступний коміт», кінець діапазону вписується разом із наступним рядком.

## Шаблон запиту

```text
Зроби рев’ю задачі <назва> в agent-runner: git diff <база>..<кінець>.
Специфікація: docs/specification.md, docs/roadmap.md (етап A3), схеми в src/agent_runner/schemas/.

Перевір:
1. Коректність щодо специфікації та схем.
2. Безпеку: чи може текст із Vault, вебу, файлів конфігурації або секрет потрапити в повідомлення, журнал чи трейсбек;
   чи можна обійти межі (шляхи, scope запису, бюджети).
3. Тести: чи перевіряє кожен тест саме своє правило, чого бракує.

Формат: список зауважень з позначкою [блокувальне] або [необов’язкове], посиланням файл:рядок і коротким обґрунтуванням.
Код не переписуй.
```
