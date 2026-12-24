"""Transfer PIN and Step-Up (Biometrics / TOTP / PIN) enforcement helpers."""

from datetime import datetime
from decimal import Decimal
import json
import re
from typing import Any, Dict, Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import auth_utils
from models import UserSettings
from otp_service import otp_service as _otp_svc
import webauthn_service as _wa

_PIN_RX = re.compile(r"^\d{4,6}$")
_WEAK_PINS = frozenset({
    "0000", "1111", "2222", "3333", "4444", "5555", "6666", "7777", "8888", "9999",
    "1234", "4321", "0123", "3210", "1122", "1212", "2024", "2025", "2026",
    "12345", "54321", "01234", "123456", "654321", "012345",
})
_MAX_PIN_ATTEMPTS = 5
_PIN_LOCKOUT_TTL = 900  # 15 minutes


async def _load_prefs(db: Any, user_id: int) -> tuple[Optional[UserSettings], Dict[str, Any]]:
    stmt = select(UserSettings).where(UserSettings.user_id == user_id)
    res = await db.execute(stmt) if isinstance(db, AsyncSession) else db.execute(stmt)
    us = res.scalar_one_or_none()
    prefs: Dict[str, Any] = {}
    if us and us.preferences:
        try:
            loaded = json.loads(us.preferences)
            if isinstance(loaded, dict):
                prefs = loaded
        except Exception:
            prefs = {}
    return us, prefs


def validate_transfer_pin_strength(pin: str) -> None:
    if not _PIN_RX.match(pin or ""):
        raise HTTPException(status_code=400, detail="Transfer PIN must be 4 to 6 numeric digits.")
    if len(set(pin)) <= 1 or pin in _WEAK_PINS:
        raise HTTPException(status_code=400, detail="Choose a stronger Transfer PIN (avoid repeated or sequential digits).")


def is_pin_locked_out(user_id: int) -> bool:
    raw = _otp_svc._get(f"finanza:pin_fail:{user_id}")
    try:
        return int(raw or 0) >= _MAX_PIN_ATTEMPTS
    except (TypeError, ValueError):
        return False


def _record_pin_failure(user_id: int) -> int:
    key = f"finanza:pin_fail:{user_id}"
    try:
        count = int(_otp_svc._get(key) or 0) + 1
    except (TypeError, ValueError):
        count = 1
    _otp_svc._set(key, str(count), _PIN_LOCKOUT_TTL)
    return count


def _clear_pin_failures(user_id: int) -> None:
    _otp_svc._delete(f"finanza:pin_fail:{user_id}")


async def get_user_security_factors(db: Any, user: Any) -> Dict[str, bool]:
    _, prefs = await _load_prefs(db, user.id)
    creds = prefs.get("webauthn_credentials") or []
    has_biometrics = any(isinstance(c, dict) and c.get("public_key_pem") for c in creds)
    has_transfer_pin = bool(prefs.get("transfer_pin_hash"))
    mfa_enabled = bool(getattr(user, "mfa_enabled", False))
    has_totp = bool(mfa_enabled and getattr(user, "mfa_secret", None))
    return {
        "has_transfer_pin": has_transfer_pin,
        "has_biometrics": has_biometrics,
        "has_totp": has_totp,
        "mfa_enabled": mfa_enabled,
        "pin_locked_out": is_pin_locked_out(user.id),
    }


async def set_transfer_pin(db: Any, user_id: int, new_pin: str) -> None:
    validate_transfer_pin_strength(new_pin)
    us, prefs = await _load_prefs(db, user_id)
    prefs["transfer_pin_hash"] = auth_utils.get_password_hash(new_pin)
    prefs["transfer_pin_updated_at"] = datetime.utcnow().isoformat() + "Z"
    if not us:
        us = UserSettings(user_id=user_id, preferences=json.dumps(prefs))
    else:
        us.preferences = json.dumps(prefs)
    db.add(us)
    if isinstance(db, AsyncSession):
        await db.commit()
    else:
        db.commit()
    _clear_pin_failures(user_id)


async def verify_transfer_pin(db: Any, user_id: int, pin: str) -> bool:
    if is_pin_locked_out(user_id):
        raise HTTPException(status_code=429, detail="Transfer PIN temporarily locked due to too many failed attempts. Try again in 15 minutes.")
    _, prefs = await _load_prefs(db, user_id)
    pin_hash = prefs.get("transfer_pin_hash")
    if not pin_hash:
        raise HTTPException(status_code=400, detail="Transfer PIN is not configured for this account.")
    if not pin or not auth_utils.verify_password(pin, pin_hash):
        fails = _record_pin_failure(user_id)
        if fails >= _MAX_PIN_ATTEMPTS:
            raise HTTPException(status_code=429, detail="Transfer PIN locked for 15 minutes after 5 failed attempts.")
        raise HTTPException(status_code=401, detail="Invalid Transfer PIN.")
    _clear_pin_failures(user_id)
    return True


async def enforce_transfer_step_up(
    db: Any,
    user: Any,
    *,
    amount_dec: Decimal,
    sca_threshold: Decimal,
    x_step_up_token: Optional[str],
    action: str = "transfer",
    country_code: str = "US",
) -> None:
    """Enforce Transfer PIN (always when set) or Device Biometrics / TOTP (above regional SCA threshold)."""
    factors = await get_user_security_factors(db, user)
    needs_pin = factors["has_transfer_pin"] and amount_dec > Decimal("0.00")
    needs_sca = (factors["has_biometrics"] or factors["mfa_enabled"]) and amount_dec >= sca_threshold

    if not (needs_pin or needs_sca):
        return

    if not x_step_up_token or not _wa.consume_step_up_token(x_step_up_token, user.id, action):
        if needs_pin and not needs_sca:
            raise HTTPException(
                status_code=403,
                detail="Transfer PIN or biometric step-up verification required to authorize this transfer.",
            )
        raise HTTPException(
            status_code=403,
            detail=(
                f"Step-up Transfer PIN, device biometric, or MFA verification required for transfers "
                f"of ${sca_threshold:,.2f} or more in {country_code}."
            ),
        )
