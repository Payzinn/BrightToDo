import base64
import hashlib
import hmac
import secrets

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError

_password_hasher = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)

SESSION_TOKEN_BYTES = 32
CSRF_TOKEN_BYTES = 32
MAX_SESSION_TOKEN_LENGTH = 256
CSRF_TOKEN_SCOPE_PREFIX = "brighttodo-csrf"


def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    return _password_hasher.check_needs_rehash(password_hash)


def generate_session_token() -> str:
    return secrets.token_urlsafe(SESSION_TOKEN_BYTES)


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(CSRF_TOKEN_BYTES)


def sign_csrf_token(token: str, secret: bytes, *, scope: str = "guest") -> str:
    message = f"{CSRF_TOKEN_SCOPE_PREFIX}:{scope}:{token}".encode()
    signature = hmac.new(secret, message, hashlib.sha256).digest()
    encoded = base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")
    return f"{token}.{encoded}"


def verify_signed_csrf_token(
    value: str,
    secret: bytes,
    *,
    scope: str = "guest",
) -> str | None:
    if not value or len(value) > 256 or value.count(".") != 1:
        return None
    token, _signature = value.split(".", 1)
    if not token:
        return None
    expected = sign_csrf_token(token, secret, scope=scope)
    if not hmac.compare_digest(expected.encode("ascii"), value.encode("utf-8")):
        return None
    return token


def constant_time_equals(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
