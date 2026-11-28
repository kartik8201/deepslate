"""Security helpers for password hashing and verification."""

from pwdlib import PasswordHash
from pwdlib.hashers.bcrypt import BcryptHasher

_password_hasher = PasswordHash((BcryptHasher(),))


def hash_password(password: str) -> str:
    """Hash a plaintext password using bcrypt."""
    if not password:
        raise ValueError("Password must not be empty")
    return _password_hasher.hash(password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verify a plaintext password against a stored bcrypt hash."""
    if not plain_password or not password_hash:
        return False
    return _password_hasher.verify(plain_password, password_hash)
