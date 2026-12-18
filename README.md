# BrightToDo

BrightToDo — веб-приложение для совместного управления задачами. В дальнейшем оно позволит командам создавать компании и приглашать участников, вести проекты и доски, управлять задачами и синхронизировать изменения в реальном времени.

Сейчас реализованы регистрация и вход в аккаунт, выход из аккаунта, личный кабинет и серверные сессии с хранением в PostgreSQL. Компании, проекты, задачи и WebSocket появятся позже.

## Возможности

- регистрация по email и паролю с проверкой корректности адреса, длины пароля (от 15 до 128 символов) и совпадения паролей;
- хеширование паролей через Argon2id и обновление устаревшего хеша при входе;
- вход и выход из аккаунта, личный кабинет с email текущего пользователя;
- серверные сессии в таблице `user_sessions` со сроком жизни по умолчанию 7 дней; в браузере хранится только случайный токен в HttpOnly Cookie;
- CSRF-защита форм регистрации, входа и выхода;
- ограничение частоты попыток входа;
- API-маршрут `GET /api/v1/users/me` для получения данных текущего пользователя;
- стартовая страница и служебная проверка состояния `GET /health`.

## Технологии и зависимости

- Python 3.11+ и FastAPI;
- Uvicorn;
- PostgreSQL 17, SQLAlchemy 2, Alembic и psycopg 3;
- argon2-cffi для хеширования паролей;
- email-validator для проверки email;
- python-multipart для обработки HTML-форм;
- Jinja2, HTML, CSS и JavaScript без фреймворков;
- Pytest и HTTPX для тестирования;
- Ruff для проверки кода и форматирования;
- Docker Compose для локального PostgreSQL.

Точные версии прямых зависимостей зафиксированы в `pyproject.toml`.

## Установка зависимостей

Создайте виртуальное окружение и установите зависимости:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

В Linux или macOS активация окружения выполняется командой:

```bash
source .venv/bin/activate
```

## Настройка окружения

Скопируйте `.env.example` в `.env` и замените `change_me` на локальный пароль:

```powershell
Copy-Item .env.example .env
```

Приложение, Alembic и тесты не загружают `.env` автоматически: переменные нужно задать в окружении процесса. Основные переменные:

- `APP_ENV` — `development`, `testing` или `production`;
- `APP_DEBUG` — отладочный режим FastAPI (в `production` всегда выключен);
- `DATABASE_URL` — строка подключения к основной базе;
- `TEST_DATABASE_URL` — строка подключения к отдельной локальной тестовой базе (имя оканчивается на `_test`);
- `SESSION_TTL_SECONDS` — срок жизни сессии в секундах (по умолчанию `604800`, 7 дней);
- `SESSION_COOKIE_NAME`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_NAME`;
- `CSRF_SECRET` — секрет подписи CSRF-токенов, не менее 32 байт; в `production` обязателен, в разработке при отсутствии создаётся временный секрет на время работы процесса;
- `LOGIN_RATE_LIMIT_MAX_ATTEMPTS`, `LOGIN_RATE_LIMIT_WINDOW_SECONDS` — параметры ограничения попыток входа.

Для локальной разработки по HTTP в `.env.example` явно указано `SESSION_COOKIE_SECURE=false`. В `production` флаг `Secure` у Cookie всегда включён. Сгенерировать секрет для `CSRF_SECRET` можно командой:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

## PostgreSQL

Docker Compose читает `.env` автоматически. Запустите PostgreSQL:

```powershell
docker compose up -d
docker compose ps
```

Сервис доступен только на `127.0.0.1`. При первом создании volume создаются основная база `brighttodo` и отдельная тестовая база `brighttodo_test`. Данные хранятся в именованном volume `postgres_data`. Остановить контейнер можно командой:

```powershell
docker compose down
```

Укажите строки подключения в переменных окружения процесса. Например, в PowerShell (замените пароль на значение из `.env`):

```powershell
$env:DATABASE_URL = "postgresql+psycopg://brighttodo:change_me@127.0.0.1:5432/brighttodo"
$env:TEST_DATABASE_URL = "postgresql+psycopg://brighttodo:change_me@127.0.0.1:5432/brighttodo_test"
```

## Миграции

Примените миграции к основной базе:

```powershell
python -m alembic upgrade head
```

Откатить последнюю миграцию:

```powershell
python -m alembic downgrade -1
```

## Локальный запуск

Для локальной работы по HTTP в окружении процесса задайте `APP_ENV=development` и `SESSION_COOKIE_SECURE=false`, затем запустите приложение:

```powershell
python -m uvicorn app.main:app --loop app.core.event_loop:create_event_loop --reload
```

Параметр `--loop app.core.event_loop:create_event_loop` выбирает `SelectorEventLoop`, совместимый с асинхронным `psycopg` в Windows; та же команда работает в Linux и Docker-контейнере.

После запуска откройте:

- <http://127.0.0.1:8000/> — стартовая страница;
- <http://127.0.0.1:8000/register> — регистрация;
- <http://127.0.0.1:8000/login> — вход;
- <http://127.0.0.1:8000/dashboard> — личный кабинет (требует входа);
- <http://127.0.0.1:8000/api/v1/users/me> — данные текущего пользователя (JSON, требует входа);
- <http://127.0.0.1:8000/health> — проверка состояния (`{"status": "ok"}`).

## Обслуживание сессий

Просроченные сессии можно удалить вручную, без фоновых сервисов:

```powershell
python -m app.modules.auth.cleanup
```

Команда удаляет записи `user_sessions` с истекшим `expires_at` и выводит их количество. Ограничение частоты попыток входа хранится в памяти процесса: оно действует в пределах одного процесса и ограничено по числу записей с очисткой устаревших. Для нескольких процессов потребуется общее хранилище.

## Тесты и проверки

Убедитесь, что PostgreSQL запущен и явно заданы переменные окружения. `TEST_DATABASE_URL` обязателен: тесты не используют адрес по умолчанию и работают только с отдельной локальной базой, имя которой оканчивается на `_test`. Переменная `TEST_DATABASE_ALLOW_RESET=1` явно разрешает пересоздание схемы `public` в этой тестовой базе. Для проверок интерфейса и главной страницы также задайте `DATABASE_URL`:

```powershell
$env:DATABASE_URL = "postgresql+psycopg://brighttodo:change_me@127.0.0.1:5432/brighttodo"
$env:TEST_DATABASE_URL = "postgresql+psycopg://brighttodo:change_me@127.0.0.1:5432/brighttodo_test"
$env:TEST_DATABASE_ALLOW_RESET = "1"
python -m pytest -q -W error
python -m ruff check .
python -m ruff format --check .
python -m pip check
python -m alembic check
```
