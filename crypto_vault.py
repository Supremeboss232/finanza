"""Field-level authenticated encryption (AES-256-GCM) and audit HMAC helpers.

Keys are derived via HKDF-SHA256 with distinct domain-separation labels so
JWT signing keys are never reused directly as AES or audit-HMAC keys.
If DATA_ENCRYPTION_KEY is set, it is used as the primary input key material
for field encryption; otherwise settings.SECRET_KEY is used as IKM.
"""

import base64
import hmac
import hashlib
import os
from functools import lru_cache
from typing import Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from config import settings

_PREFIX = "enc:v1:"


@lru_cache(maxsize=4)
def _derive_key(ikm: bytes, info: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"finanza-kms-v1",
        info=info,
    ).derive(ikm)


def _field_key() -> bytes:
    raw = os.environ.get("DATA_ENCRYPTION_KEY") or getattr(settings, "DATA_ENCRYPTION_KEY", None) or settings.SECRET_KEY
    return _derive_key(raw.encode("utf-8"), b"finanza:field-aes256gcm:v1")


def _audit_key() -> bytes:
    raw = os.environ.get("AUDIT_HMAC_KEY") or settings.SECRET_KEY
    return _derive_key(raw.encode("utf-8"), b"finanza:audit-hmac-sha256:v1")


def is_encrypted(value: Optional[str]) -> bool:
    return isinstance(value, str) and value.startswith(_PREFIX)


def encrypt_field(plaintext: Optional[str]) -> Optional[str]:
    """Encrypt a sensitive string with AES-256-GCM (`enc:v1:...`)."""
    if plaintext is None or plaintext == "":
        return plaintext
    if is_encrypted(plaintext):
        return plaintext
    nonce = os.urandom(12)
    ct = AESGCM(_field_key()).encrypt(nonce, plaintext.encode("utf-8"), b"v1")
    token = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
    return f"{_PREFIX}{token}"


def decrypt_field(value: Optional[str]) -> Optional[str]:
    """Decrypt an `enc:v1:...` string; pass legacy plaintext through untouched."""
    if value is None or value == "" or not is_encrypted(value):
        return value
    raw = base64.urlsafe_b64decode(value[len(_PREFIX):].encode("ascii"))
    nonce, ct = raw[:12], raw[12:]
    return AESGCM(_field_key()).decrypt(nonce, ct, b"v1").decode("utf-8")


def compute_audit_hmac(seq: int, prev_hmac: str, canonical_payload: str) -> str:
    """Compute a tamper-evident HMAC-SHA256 link for the audit log chain."""
    msg = f"{seq}|{prev_hmac}|{canonical_payload}".encode("utf-8")
    return hmac.new(_audit_key(), msg, hashlib.sha256).hexdigest()


def verify_audit_hmac(seq: int, prev_hmac: str, canonical_payload: str, expected_hmac: str) -> bool:
    actual = compute_audit_hmac(seq, prev_hmac, canonical_payload)
    return hmac.compare_digest(actual, expected_hmac or "")
