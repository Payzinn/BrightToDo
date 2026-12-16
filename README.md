# BrightToDo

BrightToDo — веб-приложение для совместного управления задачами. В дальнейшем оно позволит командам создавать компании и приглашать участников, вести проекты и доски, управлять задачами и синхронизировать изменения в реальном времени.

Сейчас проект находится на этапе подготовки: доступны стартовая страница и служебный маршрут проверки состояния `/health`.

## Технологии

- Python 3.11+ и FastAPI;
- Uvicorn;
- Jinja2, HTML, CSS и JavaScript без фреймворков;
- Pytest и HTTPX для тестирования;
- Ruff для проверки кода и форматирования.

На следующих этапах планируется подключить PostgreSQL, SQLAlchemy 2, Alembic, WebSocket и Docker Compose.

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

Пример переменных окружения находится в `.env.example`. Приложение читает переменные `APP_ENV` и `APP_DEBUG` из окружения процесса; файл `.env` в Git не добавляется.

## Локальный запуск

```powershell
python -m uvicorn app.main:app --reload
```

После запуска откройте:

- <http://127.0.0.1:8000/> — стартовая страница;
- <http://127.0.0.1:8000/health> — проверка состояния (`{"status": "ok"}`).

## Запуск тестов и проверок

```powershell
python -m pytest -q
ruff check .
ruff format --check .
```
