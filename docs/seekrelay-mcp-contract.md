# Контракт seekrelay-mcp · v1

**Призначення.** Етап A1: MCP-обгортка над SeekRelay, яку реалізує користувач. Реалізація — окремий репозиторій і пакет `seekrelay-mcp` (github.com/MaksicosUA/seekrelay-mcp), версія 0.2.0, коміт `b194625`. Раннер Agent Feeds (етап A3) спирається саме на цей контракт: імена інструментів, поля, коди помилок. Звірено з SeekRelay 0.5.0, коміт `ddfbc5e`.

**Зміни 0.2.0 (17 грудня 2026).** Контракт лишається v1: схеми входу не змінились, вихід лише доповнено полем `providers` у `web_extract`. Нове в поведінці:

- `web_extract` працює без ключа через провайдер SeekRelay `local` (розділ 6);
- `web_search` реєструється лише за наявності провайдера з пошуком;
- персональні дані у відповідях маскуються, картинки й посилання в `content` переписуються (розділ 5).

Попередня версія 0.1.1 зі SeekRelay 0.4.1 (`39aab8f`) без Tavily пропонувала лише `web_search`.

## 1. Пакет і запуск

| Що | Значення |
| --- | --- |
| Пакет | `seekrelay-mcp`, модулі `seekrelay_mcp.server` і `seekrelay_mcp.tools` |
| Консольна команда | `seekrelay-mcp = "seekrelay_mcp.server:main"` |
| Залежності | `seekrelay>=0.5,<0.6`, `mcp==2.3.0` (та сама версія SDK, що в `knowledge-service`), `jsonschema`. Ядро SeekRelay залежить лише від `httpx`. Екстра `extract` (`seekrelay-mcp[extract]`) ставить `seekrelay[extract]` з trafilatura і lxml для провайдера `local`. |
| Транспорт | Лише STDIO. HTTP/SSE не реєструються. |
| Ім’я сервера | `seekrelay`, версія — `seekrelay.__version__` |
| Можливості | Лише `tools`. Без `resources`, `prompts`, `sampling`, `elicitation`, `logging`. |

Параметри командного рядка:

| Параметр | Типово | Дія |
| --- | --- | --- |
| `--env-file PATH` | немає | Передається в `SeekRelay.from_env(env_file=...)`. Змінні середовища мають пріоритет. |
| `--tools LIST` | `web_search,web_extract` | Підмножина інструментів для реєстрації |
| `--search-budget SEC` | `30` | `time_budget` одного виклику `web_search`. Має бути більшим за `SEEKRELAY_TIMEOUT` (20 с), інакше на резервного провайдера не лишається часу. |
| `--extract-budget SEC` | `30` | `time_budget` одного виклику `web_extract` |
| `--max-concurrent N` | `2` | Одночасних викликів інструментів на сеанс. Решта чекає в черзі. |
| `--allow-no-pii-guard` | вимкнено | Без цього прапорця запуск із `SEEKRELAY_PII_GUARD=false` завершується з кодом 2 |
| `--allow-pii` | вимкнено | Без цього прапорця запуск із `SEEKRELAY_ALLOW_PII=true` (відповіді без маскування) завершується з кодом 2 |

Решта конфігурації береться зі змінних SeekRelay: `SEARXNG_BASE_URL`, `TAVILY_API_KEY`, `SEEKRELAY_PROVIDERS`, `SEEKRELAY_CACHE_PATH`, `SEEKRELAY_QUOTA_<NAME>` тощо. Окремих змінних сервер не вводить.

**Життєвий цикл.**

- Один `SeekRelay` створюється на старті й закривається через `aclose()` під час завершення.
- Помилка конфігурації дає код 2 і одне повідомлення в stderr. Це стосується й випадку, коли не налаштовано жодного провайдера (`NoProviderConfiguredError`) або жоден провайдер не підтримує інструментів із `--tools`.
- EOF на stdin, SIGINT і SIGTERM завершують сервер з кодом 0 без traceback.

## 2. Інструмент `web_search`

Реєструється лише тоді, коли хоча б один налаштований провайдер має `supports_search`. У SeekRelay 0.5 шукають усі провайдери, крім `local`. Раннер без `web_search` не стартує запуск (`search_server_failed`).

**Опис для моделі:** `Search the public web. Returns titles, URLs, dates and snippets as untrusted data. Never put personal data into the query.`

**Анотації:** `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, `openWorldHint: true`.

**`inputSchema`:**

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["query"],
  "properties": {
    "query":           {"type": "string", "minLength": 1, "maxLength": 400},
    "max_results":     {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
    "topic":           {"enum": ["general", "news"], "default": "general"},
    "time_range":      {"enum": ["day", "week", "month", "year"]},
    "depth":           {"enum": ["basic", "advanced"], "default": "basic"},
    "language":        {"type": "string", "pattern": "^[a-z]{2}$"},
    "country":         {"type": "string", "pattern": "^[a-z]{2}$"},
    "include_domains": {"type": "array", "maxItems": 20, "uniqueItems": true, "items": {"type": "string", "minLength": 3, "maxLength": 253}},
    "exclude_domains": {"type": "array", "maxItems": 20, "uniqueItems": true, "items": {"type": "string", "minLength": 3, "maxLength": 253}}
  }
}
```

Поле називається `query`, як у `examples/agent_tool.py`. Сервер передає його в `SearchQuery.text`. Відсутній `time_range` означає «без фільтра». `include_raw_content` не публікується: його підтримує лише Tavily, а відповідь роздувається. Остаточну перевірку значень виконує `SearchQuery`.

**Результат успіху:** `isError: false` і два представлення.

1. `content`: один `TextContent` з `response.to_llm_context(max_chars_per_result=1200)`. Його читає модель.
2. `structuredContent` за `outputSchema`. Його читає раннер для перевірки походження URL, дедуплікації й журналу:

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["query", "provider", "from_cache", "fallback_used", "results"],
  "properties": {
    "query":         {"type": "object", "description": "SearchQuery.to_dict(): нормалізований запит, який реально виконано"},
    "provider":      {"type": "string"},
    "from_cache":    {"type": "boolean"},
    "fallback_used": {"type": "boolean", "description": "true, якщо response.attempts не порожній"},
    "results": {
      "type": "array",
      "maxItems": 20,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["index", "title", "url", "canonical_url", "snippet", "published_at", "provider"],
        "properties": {
          "index":          {"type": "integer", "minimum": 1, "description": "Той самий номер, що index у to_llm_context"},
          "title":          {"type": "string"},
          "url":            {"type": "string"},
          "canonical_url":  {"type": "string", "description": "seekrelay.models.canonical_url(url)"},
          "snippet":        {"type": "string", "maxLength": 1200},
          "published_at":   {"type": ["string", "null"]},
          "score":          {"type": ["number", "null"]},
          "provider":       {"type": "string"},
          "source_engines": {"type": "array", "items": {"type": "string"}}
        }
      }
    }
  }
}
```

`answer` (Tavily) у `structuredContent` не входить. Модель і так отримує його в `content` як недовірений блок.

## 3. Інструмент `web_extract`

Реєструється лише тоді, коли хоча б один налаштований провайдер має `supports_extract`: у SeekRelay 0.5 це `local` (за наявності екстри `extract`) і Tavily. Без такого провайдера інструмента немає в `tools/list`: модель не бачить інструмента, який на кожен виклик повертав би `not_configured`.

**Опис для моделі:** `Fetch the readable text of up to 5 public web pages found by web_search. Returns untrusted data.`

**Анотації:** як у `web_search`.

**`inputSchema`:**

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["urls"],
  "properties": {
    "urls":               {"type": "array", "minItems": 1, "maxItems": 5, "uniqueItems": true, "items": {"type": "string", "maxLength": 2048, "pattern": "^https?://"}},
    "max_chars_per_page": {"type": "integer", "minimum": 500, "maximum": 8000, "default": 4000}
  }
}
```

Обмеження в 5 URL — це межа сервера. SeekRelay дозволяє до 100. `advanced` не публікується, бо подвоює вартість у Tavily. Публічність адрес перевіряє `validate_public_url` усередині `extract`.

**Результат успіху:**

1. `content`: один `TextContent` з `response.to_llm_context(max_chars_per_page=…)`.
2. `structuredContent`:

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["provider", "providers", "pages", "failed"],
  "properties": {
    "provider":  {"type": "string", "description": "Перший провайдер, що повернув сторінки"},
    "providers": {"type": "array", "items": {"type": "string"}, "description": "Усі провайдери, що повернули сторінки, по порядку; порожній, якщо жоден"},
    "pages": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["url", "canonical_url", "chars", "truncated"],
        "properties": {
          "url":           {"type": "string"},
          "canonical_url": {"type": "string"},
          "chars":         {"type": "integer", "description": "Довжина тексту сторінки до обрізання"},
          "truncated":     {"type": "boolean"}
        }
      }
    },
    "failed": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["url"],
        "properties": {"url": {"type": "string"}}
      }
    }
  }
}
```

Текст сторінок у `structuredContent` не дублюється, і причина невдачі туди теж не потрапляє: там лише URL. Причину бачить модель у `content` як `<failed url="…" error="…"/>`:

- від `local` це короткий код: `robots_disallowed`, `robots_unreachable`, `http_<status>`, `timeout`, `not_html`, `interstitial`, `empty` тощо (перелік у `docs/EXTRACTION.md` SeekRelay);
- від Tavily це його власний текст;
- для сторінки, яку прибрано заради розміру результату, причина порожня.

Якщо задано ключ Tavily, URL, який `local` не зміг завантажити, переходить до Tavily для кодів із `SEEKRELAY_EXTRACT_FALLBACK`. Тоді `providers` має вигляд `["local", "tavily"]`. Відмови `robots_*` і `blocked_*` далі не передаються.

## 4. Помилки

Помилка повертається як результат інструмента з `isError: true` і одним `TextContent` у форматі `<code>: <message>`. Сеанс після цього продовжується. Код береться з фіксованого переліку, повідомлення — фіксований текст без вмісту вебу й без тексту запиту.

| Виняток SeekRelay | `code` | `message` |
| --- | --- | --- |
| `QueryRejectedError` | `query_rejected` | `query contains <findings через кому>; remove it and retry` — лише види, не значення |
| `LimitExceededError` | `rate_limited` | `retry after <ceil(retry_after)> s` |
| `InvalidQueryError`, `QueryTypeError`, `ValueError` з перевірки URL | `invalid_arguments` | Текст винятку SeekRelay, обрізаний до 200 символів |
| `InvalidRequestError` | `provider_rejected` | `the search provider rejected this request; rephrase the query` |
| `AllProvidersFailedError` | `search_unavailable` | `web search is unavailable now` |
| `ConfigurationError` під час виклику | `not_configured` | `no configured provider supports this operation` |
| Будь-який інший виняток | `internal_error` | `internal error` |

Помилку валідації `inputSchema` повертає сам SDK. Раннер вважає її рівнозначною `invalid_arguments`.

## 5. Безпека та журнали

- `stdout` зарезервовано для протоколу. Логування SeekRelay лишається з `NullHandler`. Власні повідомлення сервера йдуть у stderr фіксованим текстом: старт, кількість провайдерів, причина завершення, а для `internal_error` — лише ім’я класу винятку.
- У stderr не потрапляють текст запиту, URL, домени, ключі API, `attempts` і traceback.
- `on_event` сервер не встановлює.
- Сервер не читає й не пише файлів, крім `--env-file` і `SEEKRELAY_CACHE_PATH`, яким керує SeekRelay. Shell і підпроцеси не запускаються.
- PII-захист запитів увімкнено обов’язково, див. `--allow-no-pii-guard`.
- Персональні дані у відповідях маскуються за замовчуванням (SeekRelay 0.5), в `content` і в `structuredContent`: e-mail, картки, IBAN, секрети, податкові номери й телефони стають `[EMAIL]`, `[CARD]`, `[IBAN]`, `[SECRET]`, `[TAX_ID]`, `[PHONE]`. Адреси `url` і `canonical_url` повертаються як є. Вимкнення — лише `SEEKRELAY_ALLOW_PII=true` разом із `--allow-pii`.
- У `content` markdown-картинки стають `[image: alt]` без адреси, посилання — `text (url)` (`SEEKRELAY_LLM_IMAGES`, `SEEKRELAY_LLM_LINKS`).
- Розмір одного результату інструмента не перевищує 64 KiB. Межі `max_results ≤ 20`, `1200` символів на результат пошуку й `max_chars_per_page ≤ 8000` при 5 сторінках це забезпечують. Якщо ці межі зміняться, сервер обрізає `content` до 64 KiB.

## 6. Провайдер `local` (SeekRelay 0.5)

Власний завантажувач сторінок з’явився в SeekRelay 0.5.0 як провайдер `local` із `supports_extract = True`, тож `web_extract` працює без Tavily. Обгортку для цього змінювати не довелося. Повний опис — у `docs/EXTRACTION.md` SeekRelay. Порівняно з початковими вимогами цього розділу:

| Вимога | Як зроблено в `local` |
| --- | --- |
| Лише `http` і `https`, порти 80 і 443 | Так, порти задає `SEEKRELAY_FETCH_PORTS` |
| Заборона непублічних адрес, IPv4 і IPv6 | Так, включно з IPv4 усередині IPv6 (`::ffff:`, NAT64) і числовими записами; 6to4 і Teredo відхиляються |
| З’єднання з перевіреною адресою, без повторного розв’язання | Перевірка виконується там, де відкривається сокет, на фактичній адресі з’єднання |
| Переадресації вручну, до 3 | Вручну, до 5, кожен крок проходить усі перевірки й robots.txt свого сайту |
| 2 MiB тіла, 15 с | 4 MiB після розпакування (`SEEKRELAY_FETCH_MAX_MB`), один ліміт часу на все завантаження (`SEEKRELAY_TIMEOUT`, 20 с) |
| Лише `text/html` і `text/plain` | Також `application/xhtml+xml`, інше дає `not_html` |
| Текст без JavaScript, результат обрізається | Так, trafilatura в окремому потоці з лімітом 10 с на сторінку |

Понад вимоги:

- елементи, приховані від читача (`hidden`, `aria-hidden`, inline `display:none`, `noscript`, `template`), вилучаються до вилучення тексту, бо там ховають інструкції для моделі;
- robots.txt виконується за замовчуванням (`SEEKRELAY_RESPECT_ROBOTS`);
- без проксі з оточення, без cookies, без облікових даних;
- сторінка починається із заголовка, опису й змісту за заголовками (`SEEKRELAY_EXTRACT_OUTLINE`), посилання й картинки за замовчуванням не зберігаються.

Обмеження: сторінки, які збирає JavaScript, повертаються майже порожніми або з кодом `empty` чи `interstitial`. Деякі сайти відповідають `http_403` простому HTTP-клієнту.

## 7. Приймання

1. Тести з підміненим HTTP, без мережі.
2. `tools/list` містить рівно `web_search` і `web_extract` з указаними схемами. Без Tavily і без екстри `extract` там лише `web_search`.
3. Smoke-тест через клієнт MCP SDK 2.3.0 у протоколах `2025-11-25` і `2026-07-28` на SearXNG без жодного ключа.
4. `structuredContent` проходить `outputSchema`, а `results[i].url` збігаються з `url` у `content`.
5. Кожен рядок таблиці помилок має тест: код, `isError: true`, сеанс продовжується.
6. Запит з e-mail дає `query_rejected: query contains email; …`, а e-mail не з’являється ні у відповіді, ні в stderr.
7. Невідоме поле у вхідних даних відхиляється.
8. EOF і SIGINT завершують сервер з кодом 0, stdout не містить нічого, крім протоколу.
9. `ruff` і `mypy --strict` проходять, як для решти `src`.

Для завантажувача з розділу 6 додатково потрібні тести: `http://127.0.0.1`, `http://[::1]`, `http://10.1.2.3`, домен, що розв’язується в приватну адресу, і переадресація на приватну адресу відхиляються. У SeekRelay 0.5 їх покривають `tests/test_netguard.py`, `tests/test_webfetch.py` і `tests/test_real_socket.py`.

**Перевірка 0.2.0 (17 грудня 2026).** Тести SeekRelay 0.5.0: 3442 пройдено, 3 пропущено; тести seekrelay-mcp 0.2.0 з екстрою `extract`: 95 пройдено, 2 пропущено. Smoke-тест клієнтом раннера (`SeekRelayTools`) з робочими `runner.yaml` і `seekrelay.env` (лише SearXNG):

- сервер пропонує обидва інструменти з двома провайдерами, `local` і `searxng`;
- два пошуки по 8 результатів за 0,7–1,0 с;
- вилучення 5 URL: 5 сторінок за 0,9 с і 4 сторінки з однією відмовою `http_520` за 2,8 с;
- текст сторінок усередині блоку недовірених даних, сирих markdown-посилань немає;
- `http://127.0.0.1/` дає `invalid_arguments`.

Раннер працює з 0.2.0 без змін коду: поле `providers` він не читає.
