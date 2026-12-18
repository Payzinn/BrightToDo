import logging
import re


class InvitationTokenRedactionFilter(logging.Filter):
    _PATTERN = re.compile(r"(/invitations/)([^/?\s]+)")

    @classmethod
    def _redact(cls, value: object) -> object:
        if isinstance(value, str):
            return cls._PATTERN.sub(r"\1[redacted]", value)
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self._redact(item) for item in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: self._redact(value) for key, value in record.args.items()}
        if isinstance(record.msg, str):
            record.msg = self._redact(record.msg)
        return True


def install_invitation_token_logging_filter() -> None:
    for logger_name in ("uvicorn.access", "uvicorn.error"):
        logger = logging.getLogger(logger_name)
        if not any(
            isinstance(existing, InvitationTokenRedactionFilter) for existing in logger.filters
        ):
            logger.addFilter(InvitationTokenRedactionFilter())
