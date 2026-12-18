# BrightToDo

BrightToDo — веб-приложение для совместного управления задачами. В дальнейшем оно позволит командам создавать компании и приглашать участников, вести проекты и доски, управлять задачами и синхронизировать изменения в реальном времени.

Сейчас проект находится на этапе подготовки базы данных: доступны стартовая страница, служебный маршрут проверки состояния `/health`, модель пользователя и миграции Alembic. Регистрация, авторизация, компании, задачи и WebSocket ещё не реализованы.

## Технологии

- Python 3.11+ и FastAPI;
- Uvicorn;
- PostgreSQL 17, SQLAlchemy 2, Alembic и psycopg 3;
- Jinja2, HTML, CSS и JavaScript без фреймворков;
- Pytest и HTTPX для тестирования;
- Ruff для проверки кода и форматирования;
- Docker Compose для локального PostgreSQL.

В дальнейшем планируется добавить WebSocket и остальные предметные модули.

## Установка зависимостей

Создайте виртуальное окружение и установите зависимости из `pyproject.toml`:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

В Linux или macOS активация окружения выполняется командой:

```bash
source .venv/bin/activate
```

## PostgreSQL

Скопируйте `.env.example` в `.env` и замените `change_me` на локальный пароль:

```powershell
Copy-Item .env.example .env
```

Docker Compose читает `.env` автоматически. Запустите PostgreSQL:

```powershell
docker compose up -d
docker compose ps
```

Сервис доступен только на `127.0.0.1`. При первом создании volume создаются основная база `brighttodo` и отдельная тестовая база `brighttodo_test`. Данные хранятся в именованном volume `postgres_data`. Остановить контейнер можно командой:

```powershell
docker compose down
```

Приложение, Alembic и тесты не загружают `.env` автоматически. Укажите строки подключения в переменных окружения процесса. Например, в PowerShell (замените пароль на значение из `.env`):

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

```powershell
python -m uvicorn app.main:app --loop app.core.event_loop:create_event_loop --reload
```

Параметр `--loop app.core.event_loop:create_event_loop` выбирает `SelectorEventLoop`, совместимый с асинхронным `psycopg` в Windows; та же команда работает в Linux и Docker-контейнере.

После запуска откройте:

- <http://127.0.0.1:8000/> — стартовая страница;
- <http://127.0.0.1:8000/health> — проверка состояния (`{"status": "ok"}`).

## Тесты и проверки

Убедитесь, что PostgreSQL запущен и явно заданы переменные окружения. `TEST_DATABASE_URL` обязателен: тесты не используют адрес по умолчанию и работают только с отдельной локальной базой, имя которой оканчивается на `_test`. Переменная `TEST_DATABASE_ALLOW_RESET=1` явно разрешает пересоздание схемы `public` в этой тестовой базе:

```powershell
$env:TEST_DATABASE_URL = "postgresql+psycopg://brighttodo:change_me@127.0.0.1:5432/brighttodo_test"
$env:TEST_DATABASE_ALLOW_RESET = "1"
python -m pytest -q
ruff check .
ruff format --check .
```
