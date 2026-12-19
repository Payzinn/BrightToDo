# Развёртывание BrightToDo на Linux VPS

Инструкция описывает production-запуск BrightToDo через Docker Compose: PostgreSQL, автоматические миграции Alembic, приложение Uvicorn и reverse proxy Caddy с HTTPS и WebSocket. Конфигурация рассчитана на один сервер и один worker приложения: ограничитель попыток входа хранится в памяти процесса.

## 1. Требования к серверу

- Linux VPS (рекомендуется Ubuntu 24.04 LTS, x86_64 или arm64);
- Docker Engine с плагином Docker Compose v2 (`docker compose version`);
- не менее 2 ГБ оперативной памяти и 2 ГБ свободного диска для образов, PostgreSQL и резервных копий (для небольшой команды достаточно 2 vCPU / 2–4 ГБ RAM; Argon2id и PostgreSQL требуют запаса памяти);
- открытые входящие порты `80/tcp`, `443/tcp` и `443/udp` (HTTP/3) в firewall/security group VPS;
- домен, A/AAAA-запись которого указывает на IP сервера (для автоматического получения сертификата Let's Encrypt по HTTP-01);
- Git для получения исходного кода и место для хранения резервных копий вне основного диска VPS.

Скрипты этого репозитория не изменяют firewall и не настраивают DNS.

## 2. Необходимые зависимости

- `docker` и `docker compose` (Compose v2);
- `git`;
- `python3` или `openssl` для генерации случайных секретов;
- для резервного копирования и восстановления используется образ `postgres:17.12-alpine` (в нём есть `pg_dump`, `pg_restore`, `psql`); устанавливать PostgreSQL-клиент на хост не обязательно.
- Для запуска скриптов backup/restore на хосте без контейнера понадобятся PostgreSQL-клиент версии 17 и `bash`/`sh`, но в инструкции ниже используется запуск через временный контейнер.

## 3. Получение исходного кода

```bash
git clone https://github.com/Payzinn/BrightToDo.git brighttodo
cd brighttodo
git checkout <одобренный_коммит_или_тег>
```

Для production публикуется ветка/коммит после успешных проверок CI; не используйте незакоммиченные изменения и не храните секреты в репозитории.

## 4. Настройка окружения

Скопируйте пример и ограничьте права на файл:

```bash
cp .env.production.example .env.production
chmod 600 .env.production
```

Заполните обязательные значения:

- `DOMAIN` — реальный домен, например `tasks.example.com`;
- `ACME_EMAIL` — рабочий email для уведомлений Let's Encrypt;
- `POSTGRES_DB`, `POSTGRES_USER` — имена базы и пользователя;
- `POSTGRES_PASSWORD` — длинный случайный URL-безопасный пароль (например, `python3 -c "import secrets; print(secrets.token_hex(24))"`). Пароль подставляется в `DATABASE_URL` внутри `compose.prod.yaml`, поэтому спецсимволы `@`, `:`, `/`, `#` в пароле нежелательны без URL-кодирования;
- `CSRF_SECRET` — не менее 32 байт случайных данных (`python3 -c "import secrets; print(secrets.token_hex(32))"`). В production отсутствие секрета приводит к ошибке запуска;
- `ALLOWED_ORIGINS` — явный публичный origin(ы) через запятую, например `https://tasks.example.com`;
- `FORWARDED_ALLOW_IPS` — оставьте `172.30.0.10`: это фиксированный адрес Caddy в сети `proxy`, только ему Uvicorn доверяет `X-Forwarded-*`;
- при необходимости измените `SESSION_TTL_SECONDS`, `REALTIME_REVALIDATE_SECONDS`, параметры `LOGIN_RATE_LIMIT_*`, `LOG_MAX_SIZE`, `LOG_MAX_FILE`.

Не коммитьте `.env.production` в Git. `compose.prod.yaml` намеренно падает с понятной ошибкой, если не заданы `POSTGRES_PASSWORD`, `CSRF_SECRET`, `ALLOWED_ORIGINS`, `DOMAIN` или `ACME_EMAIL`.

Production-значения `APP_ENV=production`, `APP_DEBUG=false` и `SESSION_COOKIE_SECURE=true` принудительно задаются в `compose.prod.yaml`; не ослабляйте их.

## 5. Настройка домена и HTTPS

1. Направьте A-запись (и AAAA, если используется IPv6) домена `DOMAIN` на IP VPS.
2. Убедитесь, что порты 80 и 443 доступны из интернета.
3. Caddy в `deploy/Caddyfile` автоматически получит и обновит сертификат Let's Encrypt, выполнит HTTP→HTTPS редирект, проксирует HTTP и WebSocket (`wss://`), сжимает ответы `zstd`/`gzip`, отдаёт security-заголовки (`Strict-Transport-Security`, `X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options`, `Permissions-Policy`) и не добавляет строгий CSP.
4. Сертификаты и ключи Caddy хранятся в именованном volume `caddy_data` (и `caddy_config`). Не публикуйте их содержимое.
5. Access-логи Caddy намеренно не включены: URL приглашений содержат одноразовые токены. Логи приложения (Uvicorn) пишутся в stdout/stderr с фильтром, скрывающим токены приглашений.

## 6. Запуск Docker Compose

Используйте отдельное имя Compose-проекта, например `brighttodo-prod`:

```bash
docker compose --env-file .env.production -f compose.prod.yaml -p brighttodo-prod config --quiet
docker compose --env-file .env.production -f compose.prod.yaml -p brighttodo-prod up -d --build
```

Сервисы:

- `postgres` — PostgreSQL 17.12 с volume `postgres_data`; порт 5432 не публикуется на хосте;
- `migrate` — одноразовый запуск `python -m alembic upgrade head` тем же образом приложения; при ошибке приложение не стартует;
- `app` — Uvicorn на внутреннем порту 8000, один worker, без `--reload`, от пользователя UID 10001; healthcheck проверяет `/ready`;
- `caddy` — публикует только 80/443 и проксирует запросы к `app:8000`.

После первого запуска миграции применяются автоматически; отдельный ручной запуск миграций не требуется (при необходимости: `docker compose ... run --rm migrate`).

## 7. Проверка состояния контейнеров

```bash
docker compose --env-file .env.production -f compose.prod.yaml -p brighttodo-prod ps
```

Ожидается: `postgres` — `healthy`, `migrate` — `exited (0)`, `app` — `healthy`, `caddy` — `running`. Проверка с хоста:

```bash
curl -fsS https://tasks.example.com/health
curl -fsS https://tasks.example.com/ready
```

- `/health` — жизнеспособность процесса, всегда `200 {"status":"ok"}`;
- `/ready` — готовность приложения и доступность PostgreSQL (`SELECT 1`), `200 {"status":"ready"}` или `503 {"status":"unavailable"}` без утечки деталей подключения.

## 8. Логи

```bash
docker compose --env-file .env.production -f compose.prod.yaml -p brighttodo-prod logs -f app caddy postgres
```

Docker-логи ограничены ротацией `LOG_MAX_SIZE` (по умолчанию `10m`) и `LOG_MAX_FILE` (по умолчанию `3`) для всех сервисов. Приложение пишет в stdout/stderr; в логах не должно быть паролей, cookie и URL приглашений (токены приглашений редактируются фильтром приложения). Не включайте отладочные режимы и не логируйте переменные окружения.

## 9. Обновление приложения

Безопасный порядок:

1. Сделайте резервную копию базы (см. раздел 10) и проверьте свободное место.
2. Зафиксируйте предыдущий образ для возможного отката: `docker tag <APP_IMAGE> brighttodo-rollback:previous`.
3. Получите одобренный коммит: `git fetch origin && git checkout <новый_коммит>`.
4. Соберите образ и поднимите сервисы: `docker compose --env-file .env.production -f compose.prod.yaml -p brighttodo-prod up -d --build`.
5. Проверьте `ps`, `logs migrate`, `/health`, `/ready`, HTTPS/WSS и основные действия в браузере.
6. `migrate` применяет новые миграции один раз перед запуском `app`; не запускайте миграции отдельно внутри `app`.

## 10. Резервное копирование

Скрипт `scripts/backup/backup.sh` создаёт custom-дамп `pg_dump` с именем `brighttodo_backup_<UTC-время>.dump`, проверяет формат через `pg_restore --list`, выставляет файлу права `600`, не перезаписывает существующие файлы и не принимает пароль в аргументах команд. Каталог задаётся `BACKUP_DIR`, срок хранения — `BACKUP_RETENTION_DAYS` (по умолчанию `0` — автоматическое удаление отключено; при значении больше нуля удаляются только старые файлы `*.dump` этого скрипта в каталоге резервных копий).

Пример запуска из временного контейнера в сети backend (каталог на хосте должен быть доступен пользователю, от которого запускается контейнер):

```bash
export BACKUP_DIR=/srv/brighttodo/backups
mkdir -p "$BACKUP_DIR" && chmod 700 "$BACKUP_DIR"
# Подставьте проект и файл окружения:
PROJECT=brighttodo-prod
ENV_FILE=.env.production
docker run --rm --user "$(id -u):$(id -g)" --network "${PROJECT}_backend" \
  --env-file "$ENV_FILE" \
  -e POSTGRES_HOST=postgres -e POSTGRES_PORT=5432 \
  -e BACKUP_DIR=/backups -e BACKUP_RETENTION_DAYS=14 \
  -v "$PWD/scripts/backup:/scripts:ro" -v "$BACKUP_DIR:/backups" \
  --entrypoint sh postgres:17.12-alpine /scripts/backup.sh
```

Резервные копии необходимо регулярно копировать за пределы VPS (в другое хранилище или на другую машину): локальный диск не защищает от потери сервера. Платные внешние хранилища в проекте не подключаются.

## 11. Восстановление

Скрипт `scripts/backup/restore.sh <файл-дампа> <целевая-база>`:

- требует явного указания файла и имени целевой базы;
- проверяет существование, непустоту и формат custom-дампа;
- отказывается восстанавливать поверх базы `POSTGRES_DB` (production) и системных баз;
- создаёт отдельную базу, если её нет, либо разрешает только пустую существующую базу;
- при ошибке `pg_restore` удаляет созданную им базу;
- не использует пароль в аргументах команд.

Пример восстановления в отдельную базу `brighttodo_restore`:

```bash
docker run --rm --user "$(id -u):$(id -g)" --network "${PROJECT}_backend" \
  --env-file "$ENV_FILE" \
  -e POSTGRES_HOST=postgres -e POSTGRES_PORT=5432 -e RESTORE_MAINTENANCE_DB=postgres \
  -v "$PWD/scripts/backup:/scripts:ro" -v "$BACKUP_DIR:/backups:ro" \
  --entrypoint sh postgres:17.12-alpine \
  /scripts/restore.sh "/backups/<имя_файла>.dump" brighttodo_restore
```

Проверьте восстановленную базу (ревизию `alembic_version`, количество строк, открытие доски) и только после проверки принимайте решение о переключении. Destructive restore поверх действующей production-базы не предусмотрен и не выполняйте его вручную. Для проверки используйте отдельную пустую базу.

## 12. Безопасный порядок отката версии

1. Не откатывайте базу разрушительно «на месте». Сначала сохраните текущую резервную копию.
2. Если новая версия приложения не прошла проверку, верните предыдущий одобренный коммит и пересоберите образ (`up -d --build`); миграции назад автоматически не откатываются.
3. Если новая миграция несовместима со старой версией приложения, восстановите последнюю резервную копию в отдельную базу, проверьте её и переключите `DATABASE_URL`/сервис на проверенную базу по согласованному плану; не запускайте `alembic downgrade` на рабочей базе без отдельного подтверждения.
4. После отката проверьте `/health`, `/ready`, HTTPS, WebSocket и логи.

## 13. Проверка WebSocket и поведения при сбоях

- Клиент автоматически использует `wss://` на HTTPS-страницах; WebSocket проходит через Caddy (`/api/v1/projects/{project_id}/board/ws`).
- Caddy передаёт `Host` и `X-Forwarded-Proto`; Uvicorn доверяет этим заголовкам только от адреса Caddy `172.30.0.10` (`FORWARDED_ALLOW_IPS`). Не задавайте `*` и не доверяйте заголовкам от произвольных источников.
- `ALLOWED_ORIGINS` должен содержать публичный HTTPS-origin; посторонние Origin отклоняются. Cookie остаются `HttpOnly`, `Secure`, `SameSite=Lax`; CSRF-защита HTTP-мутаций сохраняется.
- После перезапуска `app` клиент переподключается и сверяет состояние через `GET /api/v1/projects/{id}/board`; PostgreSQL listener также переподключается с backoff и рассылает `sync.required` (`listener_reconnected`).
- При временной недоступности PostgreSQL `/health` отвечает 200, `/ready` — 503, приложение не теряет соединение с Caddy; после восстановления базы `/ready` снова 200, listener восстанавливается, клиенты получают сигнал сверки и применяют актуальное состояние (в E06 предусмотрен fallback-таймер 30 с при недоступном WebSocket).
- Проверка в браузере: откройте проект в двух окнах под разными пользователями, измените задачу в одном — второй должен получить обновление без перезагрузки; в DevTools → Network → WS должен быть кадр `board.changed`/`sync.required` через `wss://`.

## 14. Ресурсы и логи

Жёсткие лимиты памяти в `compose.prod.yaml` не заданы намеренно: Argon2id и PostgreSQL чувствительны к нехватке памяти. При необходимости ограничения можно добавить в локальный override-файл Compose (например, `compose.resources.yaml` с `mem_limit`/`cpus` для `app`, `postgres`, `caddy`) под характеристики VPS, не изменяя базовую конфигурацию. Ротация логов настраивается через `LOG_MAX_SIZE` и `LOG_MAX_FILE`.

Сетевые подсети `172.30.0.0/24` (proxy) и `172.31.0.0/24` (backend) выбраны для изоляции; если на VPS они уже заняты, измените подсети в `compose.prod.yaml` и адрес `FORWARDED_ALLOW_IPS`/`ipv4_address` Caddy согласованно.

## 15. Полезные команды

```bash
# Статус и health
docker compose --env-file .env.production -f compose.prod.yaml -p brighttodo-prod ps

# Логи приложения и reverse proxy
docker compose --env-file .env.production -f compose.prod.yaml -p brighttodo-prod logs -f app caddy

# Перезапуск только приложения
docker compose --env-file .env.production -f compose.prod.yaml -p brighttodo-prod restart app

# Проверка конфигурации без запуска
docker compose --env-file .env.production -f compose.prod.yaml -p brighttodo-prod config --quiet
```
