"""Shared 24-hour idempotency cache helper backed by otp_service (Redis or memory)."""

import hashlib
import json
from typing import Any, Optional, Tuple

from fastapi import HTTPException

from otp_service import otp_service as _otp_svc

_TTL_SECONDS = 86400


def check_idempotency(
    namespace: str,
    user_id: int,
    idempotency_key: Optional[str],
    payload_fingerprint: str,
) -> Tuple[Optional[str], Optional[Any]]:
    """Return `(store_key, cached_response)` or raise 409 if reused with different parameters."""
    if not idempotency_key or not idempotency_key.strip():
        return None, None
    clean_key = idempotency_key.strip()[:128]
    store_key = f"finanza:idem:{namespace}:{user_id}:{clean_key}"
    req_hash = hashlib.sha256(payload_fingerprint.encode("utf-8")).hexdigest()
    raw = _otp_svc._get(store_key)
    if raw:
        cached = json.loads(raw)
        if cached.get("req_hash") != req_hash:
            raise HTTPException(
                status_code=409,
                detail="Idempotency-Key reused with different request parameters.",
            )
        return store_key, cached.get("response")
    return store_key, None


def save_idempotency(
    store_key: Optional[str],
    payload_fingerprint: str,
    response: Any,
) -> None:
    if not store_key:
        return
    req_hash = hashlib.sha256(payload_fingerprint.encode("utf-8")).hexdigest()
    _otp_svc._set(
        store_key,
        json.dumps({"req_hash": req_hash, "response": response}),
        _TTL_SECONDS,
    )
