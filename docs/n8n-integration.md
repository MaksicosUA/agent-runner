# Інтеграція Agent Feeds з n8n · проєкт схеми v1

**Стан:** проєкт схеми, 10 грудня 2026. Реалізація: HTTP API раннера — етап A3 ([контракт](runner-api-contract.md)), workflow у n8n — етап A5. Документ замінює [ідею від 6 грудня](n8n-integration-idea.md).

n8n відповідає за запуск і спостереження: розклад, ручні запуски для налагодження, історію виконань, сповіщення. `agent-runner` виконує всю роботу: агента, перевірку відповіді, дедуплікацію, запис у Vault. Логіка конвеєра в n8n не переноситься. AI Agent-вузли n8n і прямий запис у Vault з n8n не використовуються.

## 1. Середовище

Перевірено 10 грудня 2026:

| Компонент | Стан |
| --- | --- |
| n8n | 3.4.4, Docker-образ `n8nio/n8n`, контейнер `n8n`, `restart: unless-stopped` |
| Порт інтерфейсу | `127.0.0.1:5678`, лише локально |
| Мережа контейнера | `n8n_default`, шлюз до хоста — `172.17.0.1` |
| Instance-level MCP | Увімкнено. Клієнт Claude Code підключено з токеном (`--scope local`). Жоден workflow не відкрито для MCP. |
| llama.cpp | Хост, `172.17.0.1:8342`. З контейнера досяжний. |
| SearXNG | Хост, `127.0.0.1:8888`. З контейнера недосяжний, і n8n він не потрібен. SearXNG використовує лише раннер. |
| Перевірка `AF · Ping` | 10 грудня 2026, виконання 4: контейнер отримав від `GET http://172.17.0.1:8342/v1/models` відповідь `200` з моделлю `qwen3.6-35b-a3b` за 55 мс. Workflow із Manual Trigger запускається через MCP у режимі `manual`. |

**Треба виправити в контейнері** (робить користувач):

- обмежити CPU: `docker update --cpus 2 n8n`;
- вимкнути телеметрію: `N8N_DIAGNOSTICS_ENABLED=false`, `N8N_VERSION_NOTIFICATIONS_ENABLED=false`;
- задати `GENERIC_TIMEZONE` і `TZ` як у хоста: `Europe/Berlin`;
- закріпити версію образу замість `latest`.

## 2. Мережа

```
n8n (контейнер 172.17.0.2) ──HTTP + Bearer──► 172.17.0.1:8765  agent-runner serve (хост)
                                                 │
                                                 ├─► llama.cpp 172.17.0.1:8342 / API моделей
                                                 ├─► seekrelay-mcp (STDIO) ─► SearXNG 127.0.0.1:8888
                                                 └─► knowledge-service --scoped-writer ─► Vault
Claude Code ──MCP + токен──► 127.0.0.1:5678/mcp-server/http (лише відкриті workflow)
```

Раннер слухає на адресі шлюзу bridge `172.17.0.1`, а не на `127.0.0.1`. Для контейнера `127.0.0.1` означає сам контейнер. Адреса шлюзу досяжна з хоста й контейнерів, але не з локальної мережі. Так уже працює llama.cpp. Доступ захищає токен, правила — у [контракті API](runner-api-contract.md#2-захист-запитів).

## 3. Workflow

Усі workflow мають префікс `AF ·` і тег `agent-feeds`.

### 3.1 Workflow завдань: `AF · Tech radar`, `AF · Jobs`

Рішення користувача від 10 грудня 2026: кожне завдання має власний workflow із Schedule Trigger. Час і дні змінюються в UI n8n.

```
Schedule Trigger (час завдання, часовий пояс workflow Europe/Berlin)
 └─► HTTP POST /runs {task, dry_run: false, reason: "schedule"}
      └─► HTTP GET /runs/{id}?wait=60 (повтор до завершення, до 30 разів)
           └─► Execute Workflow «AF · Notify» {task, run_id, status, summary, error}
```

- Розклад живе в n8n. Поле `schedule` у файлі завдання потрібне лише резервному таймеру systemd. Якщо systemd не використовується, поле можна не заповнювати.
- Новий щоденний workflow — копія наявного зі зміненими `task` і часом.
- Якщо раннер відповідає `409 runner_busy`, workflow чекає 5 хвилин і повторює запит. Таких повторів не більше трьох.

### 3.2 `AF · Catch-up` — пропущені запуски

Schedule Trigger у n8n не наздоганяє слоти, коли ПК був вимкнений. Тому окремий workflow запускається при старті n8n:

```
n8n Trigger (Instance Started) ─┐
Manual Trigger                 ─┴─► Set: перелік {task, max_age_h} ─► Split Out
                                    └─► HTTP POST /runs {task, dry_run: false, reason: "catch_up", if_older_than_h: max_age_h}
                                         └─► IF started ─► очікування й «AF · Notify», як у 3.1
```

`if_older_than_h` змушує раннер пропустити завдання, якщо за останні N годин уже був успішний запуск із `reason` `schedule` або `catch_up`. Для щоденних завдань N = 20. Так після ввімкнення ПК виконується щонайбільше один пропущений запуск кожного завдання, а при звичайному перезапуску n8n нічого не дублюється. Перелік завдань і `max_age_h` редагуються в одному вузлі Set.

### 3.3 `AF · Debug` — ручний запуск і налагодження

```
Form Trigger {task, model, dry_run = true} ─┐
Manual Trigger (типові значення)           ─┴─► HTTP POST /runs {task, dry_run, model, reason}
                                                 └─► HTTP GET /runs/{id}?wait=60 (повтор) ─► HTTP GET /runs/{id}?detail=full
                                                                                              └─► Set: summary, accepted, rejected, drafts
```

- Список завдань форми береться з `GET /tasks`.
- `dry_run` типово ввімкнено. Для запису у Vault прапорець треба зняти явно.
- Результат у n8n показує прийняті й відхилені пункти з причинами та готовий Markdown нотаток. Так зручно підбирати промпти й порівнювати моделі.
- Це єдиний робочий workflow, відкритий для MCP. Claude запускає його з `dry_run: true` і `reason: "mcp_debug"`.

### 3.4 `AF · Notify` — сповіщення в Telegram

Рішення користувача від 10 грудня 2026: канал сповіщень — Telegram.

```
Execute Workflow Trigger {task, run_id, status, summary, error}
 └─► Set: текст повідомлення ─► Telegram (Send Message, credential «AF Telegram bot», chat_id користувача)
```

- **Що надсилається.** Статус, назва завдання, кількість нових нотаток, назви до п’яти нотаток, код і коротке повідомлення помилки.
- **Що не надсилається.** Текст профілю, резюме, тіла нотаток, шляхи Vault і журнали. Telegram — зовнішній сервіс, тож туди йде лише цей мінімум.
- **Коли.** Успішні запуски дають одне коротке зведення. Помилки й `partial` надсилаються завжди. Тихий режим для успіхів вмикається в тому самому вузлі Set.
- **Бот.** Користувач створює його через BotFather. Токен бота зберігається лише в credential n8n.

Викликають `AF · Notify` workflow завдань, `AF · Catch-up` і `AF · Errors`.

### 3.5 `AF · Errors` — збої самого n8n

`Error Trigger` ─► `AF · Notify`. Призначається як Error Workflow для workflow завдань, `AF · Catch-up` і `AF · Debug`.

### 3.6 `AF · Ping` — перевірка ланцюга до A3

```
Manual Trigger ─► HTTP GET http://172.17.0.1:8342/v1/models ─► Set {reachable, status, models}
```

Перевіряє, що контейнер досягає хоста за адресою шлюзу і що MCP-клієнт може запустити відкритий workflow та прочитати результат. Після A3 запит змінюється на `GET http://172.17.0.1:8765/health`.

## 4. Облікові дані в n8n

Один credential типу Header Auth `agent-runner API` із заголовком `Authorization: Bearer <токен>`. Той самий токен лежить у файлі раннера `api-token`. Ключі моделей, SeekRelay і Vault у n8n не зберігаються. Заміна токена:

1. `agent-runner token create`;
2. оновити credential у n8n;
3. перезапустити `serve`.

## 5. MCP-доступ

- **MCP access for new workflows** вимкнено. Доступ відкривається вручну для кожного workflow. Workflow, створений самим MCP-клієнтом, отримує доступ автоматично: так було з `AF · Ping`.
- Для MCP відкриті лише `AF · Debug` і `AF · Ping`. Workflow завдань і `AF · Catch-up` закриті, бо запускають запис у Vault.
- Claude через MCP читає відкриті workflow та їхні виконання й запускає `AF · Debug` з `dry_run: true`. Створення, зміна, публікація й архівування workflow, а також запуски із записом відбуваються лише за прямою згодою користувача на конкретну дію.
- Токен MCP зберігається лише в `~/.claude.json` (права `600`). Він не потрапляє у файли проєкту, Vault і чат.

## 6. Зміни в дорожній карті

| Етап | Зміна |
| --- | --- |
| A3 | `agent-runner serve` за [контрактом](runner-api-contract.md) разом із ядром і `tick`. `AF · Ping` уже створено й перевірено. |
| A5 | Workflow завдань, `AF · Catch-up`, `AF · Debug`, `AF · Notify` (Telegram), `AF · Errors`. Таймер systemd лишається резервним варіантом через `tick`. |

## 7. Рішення та відкриті питання

**Вирішено 10 грудня 2026:**

- Розклад — окремий Schedule Trigger у кожному workflow завдання. Пропущені запуски обробляє `AF · Catch-up`.
- Сповіщення надсилаються в Telegram.
- Через MCP запускаються workflow з Manual Trigger у режимі `manual`. Webhook, Form і Chat приймають вхідні дані через `execute_workflow`.
- Вузол n8n Trigger у 3.4.4 має подію `Instance Started`.

**Відкрито:**

1. **Telegram-бот.** Користувач створює бота й дає chat_id. Credential створюється в n8n вручну.
2. **Тихий режим.** Чи надсилати зведення успішних запусків щодня, чи лише помилки.
