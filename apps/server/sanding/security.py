"""Password hashing, TOTP MFA and encryption of stored secrets."""

import secrets
import time as _time
from datetime import timedelta

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken

from .config import settings
from .scheduling import utcnow

MAX_FAILED_LOGINS = 5
MAX_PASSWORD = 1024  # the console accepts at most this many characters
LOCKOUT = timedelta(minutes=15)
_hasher = PasswordHasher()
# A real hash to compare against when the username is unknown, so both paths cost the same.
_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(16))


def hash_password(password: str) -> str:
    if not 12 <= len(password) <= MAX_PASSWORD:
        raise ValueError(f"Password must be 12-{MAX_PASSWORD} characters.")
    return _hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    try:
        return _hasher.verify(password_hash or _DUMMY_HASH, password) and password_hash is not None
    except (VerificationError, InvalidHashError):
        return False


def _fernet() -> Fernet:
    key = settings().data_key
    if not key:
        raise RuntimeError("SANDING_DATA_KEY is not configured.")
    return Fernet(key.encode())


def encrypt_secret(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt_secret(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as error:
        raise RuntimeError("Stored secret cannot be decrypted with SANDING_DATA_KEY.") from error


def new_totp_secret() -> str:
    return pyotp.random_base32()


def provisioning_uri(secret: str, username: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name="Sanding")


def verify_totp(owner, code: str, now: float | None = None) -> bool:
    """Accept the current or adjacent 30 s step once; reject reuse of an accepted step."""
    code = (code or "").strip().replace(" ", "")
    if not (code.isascii() and code.isdigit() and len(code) == 6):
        return False
    totp = pyotp.TOTP(decrypt_secret(owner.totp_secret_enc))
    now = _time.time() if now is None else now
    current = int(now // 30)
    for step in (current - 1, current, current + 1):
        if step > owner.totp_last_step and secrets.compare_digest(totp.at(step * 30), code):
            owner.totp_last_step = step
            return True
    return False


def is_locked(owner) -> bool:
    return bool(owner.locked_until and owner.locked_until > utcnow())


def record_failure(owner) -> None:
    owner.failed_logins += 1
    if owner.failed_logins >= MAX_FAILED_LOGINS:
        owner.locked_until = utcnow() + LOCKOUT
        owner.failed_logins = 0


def record_success(owner) -> None:
    owner.failed_logins = 0
    owner.locked_until = None


def revoke_sessions(owner) -> None:
    """Invalidate every issued console session and pending MFA step for this owner."""
    owner.session_epoch += 1
