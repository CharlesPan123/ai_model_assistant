"""密码哈希与随机令牌工具（仅使用标准库）。"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

PBKDF2_ITERATIONS = 200_000
_ALGORITHM = "pbkdf2_sha256"
_DEFAULT_SECRET_KEY_FILE = Path(__file__).resolve().parents[2] / "data" / "secret.key"
_FERNET_CACHE: dict[str, Fernet] = {}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"{_ALGORITHM}${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations_text, salt_hex, digest_hex = stored.split("$", 3)
        if algorithm != _ALGORITHM:
            return False
        iterations = int(iterations_text)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except (ValueError, AttributeError):
        return False

    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def generate_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


# ---------- 厂商 API Key 等敏感配置的对称加密（Fernet） ----------


def _secret_key_path() -> Path:
    configured = (os.environ.get("AI_SECRET_KEY_FILE") or "").strip()
    return Path(configured) if configured else _DEFAULT_SECRET_KEY_FILE


def _load_fernet() -> Fernet:
    path = _secret_key_path()
    cache_key = str(path.resolve())
    cached = _FERNET_CACHE.get(cache_key)
    if cached is not None:
        return cached

    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.is_file():
        key = Fernet.generate_key()
        path.write_bytes(key)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    raw_key = path.read_bytes().strip()
    fernet = Fernet(raw_key)
    _FERNET_CACHE[cache_key] = fernet
    return fernet


def encrypt_secret(plaintext: str) -> str:
    return _load_fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(token: str) -> str:
    try:
        return _load_fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError) as exc:
        raise ValueError("密钥密文无法解密（可能是 data/secret.key 已变更）") from exc
