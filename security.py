from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from pathlib import Path


PBKDF2_ITERATIONS = 180_000


def load_session_secret(data_dir: Path, configured: str = "") -> str:
    if configured:
        if len(configured.strip().encode()) < 32:
            raise ValueError("会话密钥至少需要 32 字节")
        return configured
    data_dir.mkdir(parents=True, exist_ok=True)
    secret_path = data_dir / ".lucky_random_session_secret"
    if secret_path.exists():
        value = secret_path.read_text(encoding="utf-8").strip()
        if len(value.encode("utf-8")) >= 32:
            return value
    value = secrets.token_hex(32)
    temporary = data_dir / f".lucky_random_session_secret.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value + "\n")
        temporary.replace(secret_path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    try:
        secret_path.chmod(0o600)
    except OSError:
        pass
    return value


def hash_password(password: str) -> str:
    if not isinstance(password, str) or not password:
        raise ValueError("password must not be empty")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    encode = lambda value: base64.urlsafe_b64encode(value).decode("ascii")
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${encode(salt)}${encode(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations, salt_text, digest_text = stored.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        salt = base64.urlsafe_b64decode(salt_text.encode("ascii"))
        expected = base64.urlsafe_b64decode(digest_text.encode("ascii"))
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
        return hmac.compare_digest(actual, expected)
    except (TypeError, ValueError, UnicodeError):
        return False


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def valid_csrf(expected: str, supplied: str | None) -> bool:
    return bool(expected and supplied and supplied.isascii() and hmac.compare_digest(expected, supplied))


def password_signature(password_hash: str) -> str:
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:16]
