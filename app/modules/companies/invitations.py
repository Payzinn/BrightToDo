import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from app.modules.companies.models import CompanyInvitation

INVITATION_TTL = timedelta(hours=24)
INVITATION_TOKEN_BYTES = 32
INVITATION_COOKIE_NAME = "brighttodo_invitation"
CREATED_INVITATION_COOKIE_NAME = "brighttodo_created_invitation"
MAX_INVITATION_TOKEN_LENGTH = 256


def generate_invitation_token() -> str:
    return secrets.token_urlsafe(INVITATION_TOKEN_BYTES)


def hash_invitation_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_invitation_active(invitation: CompanyInvitation, now: datetime | None = None) -> bool:
    current_time = now or datetime.now(UTC)
    return (
        invitation.used_at is None
        and invitation.revoked_at is None
        and invitation.expires_at > current_time
    )


def invitation_status(invitation: CompanyInvitation, now: datetime | None = None) -> str:
    current_time = now or datetime.now(UTC)
    if invitation.used_at is not None:
        return "used"
    if invitation.revoked_at is not None:
        return "revoked"
    if invitation.expires_at <= current_time:
        return "expired"
    return "active"


def mask_email(email: str) -> str:
    local_part, separator, domain = email.partition("@")
    if not separator:
        return "***"
    visible = local_part[:1]
    return f"{visible}***@{domain}"
