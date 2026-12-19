# Инструменты нагрузочных измерений BrightToDo

Инструменты предназначены только для локального изолированного стенда и
изолированной тестовой PostgreSQL с именем базы, оканчивающимся на `_test`.
Они не используют production-базы, внешние адреса и не ослабляют `tests/db_guard.py`.
Состояние с сессиями и результаты измерений храните во временном каталоге вне Git.

## Безопасность и подготовка

- `seed.py` требует `PERFORMANCE_ALLOW_SEED=1`, базу `*_test` и локальный хост
  (или сервис `postgres` внутри изолированной сети Compose), а также `CSRF_SECRET`
  не короче 32 байт.
- `benchmark.py`, `browser_benchmark.py`, `stability.py`, `profiles_benchmark.py`,
  `concurrency_fix01.py`, `production_benchmark.py` и `production_profiles.py`
  принимают только `localhost`/`127.0.0.1`.
- Файл состояния содержит тестовые сессии и cookie: создавайте его с правами `600`
  во временном каталоге, не добавляйте в Git и не печатайте.
- Нагрузка идёт на отдельную базу и отдельный процесс Uvicorn; во время
  `stability.py --spawn-server` не запускайте второй сервер на той же базе.

Пример для PowerShell (замените путь и тестовый секрет на собственные):

```powershell
$env:DATABASE_URL = "postgresql+psycopg://brighttodo@127.0.0.1:55432/brighttodo_perf_test"
$env:PERFORMANCE_DATABASE_URL = $env:DATABASE_URL
$env:PERFORMANCE_ALLOW_SEED = "1"
$env:APP_ENV = "testing"
$env:SESSION_COOKIE_SECURE = "false"
$env:CSRF_SECRET = "change_me_local_test_csrf_secret_32"
$temp = Join-Path $env:TEMP "opencode"
New-Item -ItemType Directory -Force $temp | Out-Null
python -m alembic upgrade head
python scripts/performance/seed.py --output "$temp\perf_state.json"
```

Запуск локального сервера для измерений (отдельный терминал):

```powershell
python -m uvicorn app.main:app --loop app.core.event_loop:create_event_loop `
  --host 127.0.0.1 --port 8010
```

## HTTP, WebSocket, трафик и конкурентность

```powershell
# HTTP API: доски 25/100/500/1000/3000
python scripts/performance/benchmark.py --base-url http://127.0.0.1:8010 `
  --state-file "$temp\perf_state.json" --suite http `
  --sizes 25,100,500,1000,3000 --output "$temp\http.json"

# Realtime: 1/5/10/25/50/100 WebSocket-подключений
python scripts/performance/benchmark.py --base-url http://127.0.0.1:8010 `
  --state-file "$temp\perf_state.json" --suite realtime `
  --realtime-tiers 1,5,10,25,50,100 --realtime-rounds 5 --output "$temp\realtime.json"

# Трафик: 100/500/1000 задач × 10/25/50 наблюдателей, одно и 10 быстрых перемещений
python scripts/performance/benchmark.py --base-url http://127.0.0.1:8010 `
  --state-file "$temp\perf_state.json" --suite traffic `
  --traffic-sizes 100,500,1000 --traffic-observers 10,25,50 --output "$temp\traffic.json"

# Конкурентные изменения, 409 и инварианты БД (повтор сценария E07-B)
$env:PERFORMANCE_DATABASE_URL = $env:DATABASE_URL
python scripts/performance/benchmark.py --base-url http://127.0.0.1:8010 `
  --state-file "$temp\perf_state.json" --suite concurrency `
  --concurrency-rounds 6 --output "$temp\concurrency.json"

# Категории A-G FIX01 (не менее 30 пар независимых перемещений в категории B)
python scripts/performance/concurrency_fix01.py --base-url http://127.0.0.1:8010 `
  --state-file "$temp\perf_state.json" --rounds 30 --output "$temp\concurrency_fix01.json"
```

Совмещённые профили A (100 задач / 10 подключений) и B (1000 задач / 25
подключений) с реальным UI Playwright, двумя независимыми браузерными
контекстами, действиями перемещения/редактирования и проверкой не менее 50
сопоставленных обновлений DOM на каждый контекст:

```powershell
python scripts/performance/profiles_benchmark.py --base-url http://127.0.0.1:8010 `
  --state-file "$temp\perf_state.json" --profile all --duration 65 --warmup 5 `
  --output "$temp\profiles_fix01.json"
```

Перед чистой серией замеров перезапускайте `seed.py`: он пересоздаёт данные,
сессии и начальные версии досок. `benchmark.py` выводит JSON с p50/p95/p99,
размерами ответов и ошибками.

## SQL, PostgreSQL и стоимость ревалидации

```powershell
# SQL-запросы на операции и EXPLAIN (ANALYZE, BUFFERS)
python scripts/performance/sql_audit.py --state-file "$temp\perf_state.json" `
  --output "$temp\sql_audit.json"

# SQL-стоимость периодической проверки прав WebSocket
$env:REALTIME_REVALIDATE_SECONDS = "15"
python scripts/performance/revalidate_benchmark.py --state-file "$temp\perf_state.json" `
  --output "$temp\revalidate.json"
```

## Браузерные измерения и стабильность

```powershell
# Playwright: загрузка, DOM, realtime-перемещения, drag-and-drop
python scripts/performance/browser_benchmark.py --base-url http://127.0.0.1:8010 `
  --state-file "$temp\perf_state.json" --sizes 25,100,500,1000,3000 `
  --samples 3 --moves 3 --output "$temp\browser.json"
```

`stability.py` запускает probe-обёртку Uvicorn (`probe_server.py`) на отдельном
порту и снимает RSS/CPU процесса, соединения и блокировки PostgreSQL, `/health`,
`/ready`, число asyncio-задач и WebSocket-соединений. Во время запуска не должен
работать другой сервер на той же тестовой базе.

```powershell
python scripts/performance/stability.py --spawn-server `
  --base-url http://127.0.0.1:8011 --state-file "$temp\perf_state.json" `
  --duration 300 --sample-interval 15 --ws-clients 25 --active-workers 5 `
  --output "$temp\stability.json"
```

## Production Compose в GitHub Actions

Workflow `.github/workflows/performance.yml` (`Performance benchmark`) запускается
вручную (`workflow_dispatch`) или push только в ветку `feat/e07b-performance`.
Он собирает существующий `compose.prod.yaml`, поднимает изолированную PostgreSQL
с базой `brighttodo_perf_test`, заполняет её `seed.py`, проверяет HTTPS/WSS/gzip/
Secure Cookie через Caddy и запускает `production_profiles.py`. Скрипт последовательно
измеряет оба профиля E07-B-FIX01: A (100 задач / 10 подключений) и B (1000 задач /
25 подключений) с реальными `board.changed` и объединёнными GET доски, проверяет
ошибки, 409, `/health`, `/ready`, соединения и транзитные транзакции PostgreSQL,
размеры JSON/gzip, а также снимает `docker stats` контейнеров `postgres`, `app` и
`caddy` в простое, во время каждого профиля и после нагрузки. Итоговые таблицы
публикуются в GitHub Actions Job Summary; временные файлы с сессиями удаляются
вместе с isolated stack.
