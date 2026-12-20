import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEST_CSRF_SECRET = "test-csrf-secret-for-e06-tests-32-chars-minimum"
TEST_PASSWORD = "Тестовый пароль BrightToDo 2026"


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class LiveServer:
    def __init__(
        self,
        database_url: str,
        *,
        port: int | None = None,
        revalidate_seconds: int = 2,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self.database_url = database_url
        self.port = port or find_free_port()
        self.revalidate_seconds = revalidate_seconds
        self.extra_env = extra_env or {}
        self.process: subprocess.Popen[bytes] | None = None
        self.log_path = (
            Path(tempfile.gettempdir())
            / f"brighttodo-test-server-{os.getpid()}-{self.port}-{time.time_ns()}.log"
        )
        self._log_handle = None
        self.log_text = ""

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "LiveServer":
        if self.process is not None and self.process.poll() is None:
            return self
        env = os.environ.copy()
        env.update(
            {
                "DATABASE_URL": self.database_url,
                "APP_ENV": "testing",
                "APP_DEBUG": "false",
                "SESSION_COOKIE_SECURE": "false",
                "CSRF_SECRET": TEST_CSRF_SECRET,
                "SESSION_COOKIE_NAME": "brighttodo_session",
                "CSRF_COOKIE_NAME": "brighttodo_csrf",
                "SESSION_TTL_SECONDS": "604800",
                "LOGIN_RATE_LIMIT_MAX_ATTEMPTS": "100",
                "LOGIN_RATE_LIMIT_WINDOW_SECONDS": "900",
                "LOGIN_IP_RATE_LIMIT_ATTEMPTS": "1000",
                "LOGIN_IP_RATE_LIMIT_WINDOW_SECONDS": "900",
                "REGISTER_RATE_LIMIT_ATTEMPTS": "1000",
                "REGISTER_RATE_LIMIT_WINDOW_SECONDS": "1800",
                "INVITATION_RATE_LIMIT_ATTEMPTS": "1000",
                "INVITATION_RATE_LIMIT_WINDOW_SECONDS": "600",
                "REALTIME_REVALIDATE_SECONDS": str(self.revalidate_seconds),
                "PYTHONUNBUFFERED": "1",
                "ALLOWED_ORIGINS": "",
            }
        )
        env.update(self.extra_env)
        self._log_handle = self.log_path.open("wb")
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--loop",
                "app.core.event_loop:create_event_loop",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
            ],
            cwd=PROJECT_ROOT,
            env=env,
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
        self._wait_until_ready()
        return self

    def _read_log(self) -> str:
        if self._log_handle is not None:
            self._log_handle.flush()
        if self.log_path.exists():
            self.log_text = self.log_path.read_text(encoding="utf-8", errors="replace")
        return self.log_text

    def _wait_until_ready(self, timeout: float = 15.0) -> None:
        deadline = time.monotonic() + timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            if self.process is not None and self.process.poll() is not None:
                raise RuntimeError(
                    f"Uvicorn завершился до готовности (код {self.process.returncode}):\n"
                    f"{self._read_log()}"
                )
            try:
                with urllib.request.urlopen(f"{self.base_url}/health", timeout=1) as response:
                    if response.status == 200:
                        return
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                last_error = exc
            time.sleep(0.1)
        raise RuntimeError(
            f"Uvicorn не стал готов за {timeout}с ({last_error}):\n{self._read_log()}"
        )

    def stop(self) -> None:
        process = self.process
        self.process = None
        if process is not None:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        self._read_log()
        if self._log_handle is not None:
            self._log_handle.close()
            self._log_handle = None
        try:
            self.log_path.unlink(missing_ok=True)
        except OSError:
            pass

    def restart(self) -> None:
        self.stop()
        self.start()
