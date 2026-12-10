# Контракт seekrelay-mcp · v1

**Призначення.** Етап A1: MCP-обгортка над SeekRelay, яку реалізує користувач. Реалізація — окремий репозиторій і пакет `seekrelay-mcp` (github.com/MaksicosUA/seekrelay-mcp), версія 0.1.1. Раннер Agent Feeds (етап A3) спирається саме на цей контракт: імена інструментів, поля, коди помилок. Звірено з SeekRelay 0.4.1, коміт `39aab8f`.

## 1. Пакет і запуск

| Що | Значення |
| --- | --- |
| Пакет | `seekrelay-mcp`, модулі `seekrelay_mcp.server` і `seekrelay_mcp.tools` |
| Консольна команда | `seekrelay-mcp = "seekrelay_mcp.server:main"` |
| Залежності | `seekrelay>=0.4.1,<0.5`, `mcp==2.3.0` (та сама версія SDK, що в `knowledge-service`), `jsonschema`. Ядро SeekRelay і далі залежить лише від `httpx`. |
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

Решта конфігурації береться зі змінних SeekRelay: `SEARXNG_BASE_URL`, `TAVILY_API_KEY`, `SEEKRELAY_PROVIDERS`, `SEEKRELAY_CACHE_PATH`, `SEEKRELAY_QUOTA_<NAME>` тощо. Окремих змінних сервер не вводить.

**Життєвий цикл.**

- Один `SeekRelay` створюється на старті й закривається через `aclose()` під час завершення.
- Помилка конфігурації дає код 2 і одне повідомлення в stderr. Це стосується й випадку, коли не налаштовано жодного провайдера (`NoProviderConfiguredError`).
- EOF на stdin і SIGINT завершують сервер з кодом 0 без traceback.

## 2. Інструмент `web_search`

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

Реєструється лише тоді, коли хоча б один налаштований провайдер має `supports_extract` (у 0.4.1 це тільки Tavily). Без такого провайдера інструмента немає в `tools/list`: модель не бачить інструмента, який на кожен виклик повертав би `not_configured`.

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
  "required": ["provider", "pages", "failed"],
  "properties": {
    "provider": {"type": "string"},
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

Текст сторінок у `structuredContent` не дублюється. Текст помилки провайдера з `FailedExtraction.error` теж не передається, бо це слова стороннього сервісу.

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
- PII-захист увімкнено обов’язково, див. `--allow-no-pii-guard`.
- Розмір одного результату інструмента не перевищує 64 KiB. Межі `max_results ≤ 20`, `1200` символів на результат пошуку й `max_chars_per_page ≤ 8000` при 5 сторінках це забезпечують. Якщо ці межі зміняться, сервер обрізає `content` до 64 KiB.

## 6. Власний завантажувач сторінок (окремо від обгортки)

Щоб `web_extract` працював без Tavily, завантажувач додається в SeekRelay як провайдер із `supports_extract = True`, наприклад `HttpFetchProvider`. Тоді обгортку змінювати не треба. Мінімальні вимоги:

- лише `http` і `https`, порти 80 і 443;
- DNS-розв’язання до з’єднання й заборона непублічних адрес: `ipaddress.is_global == False`, IPv4 і IPv6, включно з `127.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `::1`, `fc00::/7`, `fe80::/10`;
- з’єднання саме з перевіреною адресою, без повторного розв’язання;
- переадресації обробляються вручну, до 3, з тією самою перевіркою на кожному кроці;
- межі: 2 MiB тіла, 15 с, лише `text/html` і `text/plain`;
- вилучення тексту без виконання JavaScript, а результат обрізається.

## 7. Приймання

1. Тести з підміненим HTTP, без мережі.
2. `tools/list` містить рівно `web_search` і `web_extract` з указаними схемами. Без Tavily там лише `web_search`.
3. Smoke-тест через клієнт MCP SDK 2.3.0 у протоколах `2025-11-25` і `2026-07-28` на SearXNG без жодного ключа.
4. `structuredContent` проходить `outputSchema`, а `results[i].url` збігаються з `url` у `content`.
5. Кожен рядок таблиці помилок має тест: код, `isError: true`, сеанс продовжується.
6. Запит з e-mail дає `query_rejected: query contains email; …`, а e-mail не з’являється ні у відповіді, ні в stderr.
7. Невідоме поле у вхідних даних відхиляється.
8. EOF і SIGINT завершують сервер з кодом 0, stdout не містить нічого, крім протоколу.
9. `ruff` і `mypy --strict` проходять, як для решти `src`.

Для завантажувача з розділу 6 додатково потрібні тести: `http://127.0.0.1`, `http://[::1]`, `http://10.1.2.3`, домен, що розв’язується в приватну адресу, і переадресація на приватну адресу відхиляються.
