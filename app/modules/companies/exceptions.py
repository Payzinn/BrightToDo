class CompanyError(Exception):
    def __init__(
        self,
        message: str,
        status_code: int = 400,
        details: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.details = details or {}
        self.headers = headers or {}


class CompanyNotFoundError(CompanyError):
    def __init__(self, message: str = "Компания не найдена") -> None:
        super().__init__(message, status_code=404)


class PermissionDeniedError(CompanyError):
    def __init__(self, message: str = "Недостаточно прав для выполнения действия") -> None:
        super().__init__(message, status_code=403)


class UnknownPermissionError(ValueError):
    pass
