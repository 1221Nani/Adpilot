"""Symmetric encryption helper for sensitive AppSetting values.

Uses Fernet (AES-128-CBC + HMAC-SHA256) with a key derived from
SETTINGS_ENCRYPTION_KEY (preferred) or SECRET_KEY (fallback).

Encrypted values are prefixed with ``enc:v1:`` so existing plaintext rows
in the database continue to read cleanly and are transparently encrypted
the next time they are written.
"""

from __future__ import annotations

import base64
import hashlib
import os
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

ENC_PREFIX = "enc:v1:"


def _derive_fernet_key(raw_secret: str) -> bytes:
    """Derive a valid URL-safe base64 32-byte Fernet key from an arbitrary string."""
    digest = hashlib.sha256(raw_secret.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _get_fernet() -> Fernet:
    key = os.getenv("SETTINGS_ENCRYPTION_KEY", "").strip()
    if key:
        try:
            return Fernet(key.encode("utf-8"))
        except (ValueError, TypeError):
            return Fernet(_derive_fernet_key(key))
    secret = os.getenv("SECRET_KEY", "change-me-in-production-use-a-long-random-string")
    return Fernet(_derive_fernet_key(secret))


def is_encrypted(value: str | None) -> bool:
    return bool(value and value.startswith(ENC_PREFIX))


def encrypt_secret(value: str | None) -> str | None:
    if value is None or value == "":
        return value
    if is_encrypted(value):
        return value
    token = _get_fernet().encrypt(value.encode("utf-8")).decode("utf-8")
    return f"{ENC_PREFIX}{token}"


def decrypt_secret(value: str | None) -> str | None:
    if value is None or value == "":
        return value
    if not is_encrypted(value):
        # Legacy plaintext row — return as-is so existing installs keep working.
        return value
    raw_token = value[len(ENC_PREFIX):].encode("utf-8")
    try:
        return _get_fernet().decrypt(raw_token).decode("utf-8")
    except InvalidToken:
        # Avoid silently crashing startup/UI if key rotated; return empty so caller prompts reconnect.
        return ""
