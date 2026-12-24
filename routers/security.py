"""Security and authentication API routes."""

import json
from datetime import datetime
from typing import Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy import select

from auth_utils import get_password_hash, verify_password
from deps import get_current_user, SessionDep
from mfa_service import MFAService
from models import AuditLog, DeviceFingerprint, User, UserSettings
from security_validators import extract_client_ip, validate_banking_password
import webauthn_service

router = APIRouter(
    prefix="/api/security",
    tags=["security"],
    dependencies=[Depends(get_current_user)],
)


async def _get_or_create_settings(db_session, user_id: int) -> tuple[UserSettings, dict]:
    res = await db_session.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    settings_row = res.scalars().first()
    if not settings_row:
        settings_row = UserSettings(user_id=user_id, preferences="{}")
        db_session.add(settings_row)
        await db_session.flush()
    prefs = {}
    if settings_row.preferences:
        try:
            loaded = json.loads(settings_row.preferences)
            if isinstance(loaded, dict):
                prefs = loaded
        except Exception:
            prefs = {}
    return settings_row, prefs


@router.post("/change-password", status_code=status.HTTP_200_OK)
async def change_password(
    password_data: dict,
    request: Request,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """Change user password after verifying old password and enforcing banking password rules."""
    old_password = (password_data or {}).get("old_password") or (password_data or {}).get("current_password") or ""
    new_password = (password_data or {}).get("new_password") or ""
    confirm_password = (password_data or {}).get("confirm_password")

    if not old_password:
        raise HTTPException(status_code=400, detail="Current password is required")
    if not verify_password(old_password, current_user.hashed_password):
        raise HTTPException(status_code=401, detail="Current password is incorrect")
    if confirm_password is not None and new_password != confirm_password:
        raise HTTPException(status_code=400, detail="New passwords do not match")
    if verify_password(new_password, current_user.hashed_password):
        raise HTTPException(status_code=400, detail="New password must be different from your current password")

    ok, msg = validate_banking_password(new_password, email=current_user.email, full_name=current_user.full_name)
    if not ok:
        raise HTTPException(status_code=422, detail=msg)

    current_user.hashed_password = get_password_hash(new_password)
    db_session.add(current_user)
    db_session.add(
        AuditLog(
            admin_id=current_user.id,
            user_id=current_user.id,
            action_type="PASSWORD_CHANGED",
            status="success",
            details=json.dumps({"ip_address": extract_client_ip(request)}),
        )
    )
    await db_session.commit()
    return {
        "success": True,
        "message": "Password changed successfully",
        "timestamp": datetime.utcnow().isoformat(),
    }


@router.get("/password-strength")
async def check_password_strength(
    password: str,
    current_user: User = Depends(get_current_user),
):
    """Check password strength against banking criteria."""
    score = 0
    feedback = []
    if len(password) >= 10:
        score += 1
    else:
        feedback.append("Use at least 10 characters")
    if any(c.isupper() for c in password):
        score += 1
    else:
        feedback.append("Include uppercase letters")
    if any(c.islower() for c in password):
        score += 1
    else:
        feedback.append("Include lowercase letters")
    if any(c.isdigit() for c in password):
        score += 1
    else:
        feedback.append("Include numbers")
    if any(not c.isalnum() for c in password):
        score += 1
    else:
        feedback.append("Include special characters")

    ok, policy_msg = validate_banking_password(password, email=current_user.email, full_name=current_user.full_name)
    if not ok and policy_msg not in feedback:
        feedback.append(policy_msg)

    strength = "weak" if score < 3 else "fair" if score < 4 else "good" if score < 5 else "strong"
    return {
        "strength": strength,
        "score": score,
        "policy_compliant": ok,
        "feedback": feedback,
    }


@router.get("/login-history")
async def get_login_history(
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
    limit: int = 10,
):
    """Return recent login and security events for the current user."""
    result = await db_session.execute(
        select(AuditLog)
        .where(AuditLog.user_id == current_user.id)
        .where(
            AuditLog.action_type.in_(
                [
                    "login", "failed_login", "logout", "password_reset",
                    "PASSWORD_CHANGED", "BIOMETRIC_LOGIN", "BIOMETRIC_LOGIN_FAILED",
                    "BIOMETRIC_ENROLLED", "MFA_VERIFIED", "MFA_FAILED",
                ]
            )
        )
        .order_by(AuditLog.created_at.desc())
        .limit(min(max(limit, 1), 100))
    )
    events = []
    for entry in result.scalars().all():
        try:
            details = json.loads(entry.details) if entry.details else {}
        except Exception:
            details = {}
        events.append({
            "id": entry.id,
            "action": entry.action_type,
            "status": entry.status,
            "timestamp": entry.created_at.isoformat() if entry.created_at else None,
            "ip_address": details.get("ip_address"),
            "device": details.get("device") or details.get("device_name") or "Unknown device",
            "reason": entry.reason,
        })
    return events


@router.get("/devices")
async def get_trusted_devices(
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """Return the current user's tracked device fingerprints."""
    fp_res = await db_session.execute(
        select(DeviceFingerprint)
        .where(DeviceFingerprint.user_id == current_user.id)
        .order_by(DeviceFingerprint.last_used.desc())
        .limit(20)
    )
    fps = fp_res.scalars().all()
    if fps:
        return [
            {
                "id": fp.id,
                "device_id": fp.device_id,
                "name": fp.user_agent or "Browser Session",
                "ip_address": fp.ip_address,
                "last_seen": fp.last_used.isoformat() if fp.last_used else None,
                "trusted": bool(getattr(fp, "is_trusted", False)),
            }
            for fp in fps
        ]

    result = await db_session.execute(
        select(AuditLog)
        .where(AuditLog.user_id == current_user.id)
        .where(AuditLog.action_type.in_(["login", "device_trusted"]))
        .order_by(AuditLog.created_at.desc())
        .limit(10)
    )
    devices = []
    for entry in result.scalars().all():
        try:
            details = json.loads(entry.details) if entry.details else {}
        except Exception:
            details = {}
        devices.append({
            "id": entry.id,
            "name": details.get("device") or "Unknown device",
            "ip_address": details.get("ip_address"),
            "last_seen": entry.created_at.isoformat() if entry.created_at else None,
            "trusted": entry.action_type == "device_trusted",
        })
    return devices


@router.post("/devices/{device_id}/trust", status_code=status.HTTP_200_OK)
async def trust_device(
    device_id: int,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """Mark an owned DeviceFingerprint record as trusted."""
    fp_res = await db_session.execute(
        select(DeviceFingerprint).where(
            DeviceFingerprint.id == device_id,
            DeviceFingerprint.user_id == current_user.id,
        )
    )
    fp = fp_res.scalars().first()
    if not fp:
        raise HTTPException(status_code=404, detail="Device not found")
    fp.is_trusted = True
    db_session.add(fp)
    db_session.add(
        AuditLog(
            admin_id=current_user.id,
            user_id=current_user.id,
            action_type="device_trusted",
            status="success",
            details=json.dumps({"device_id": device_id, "ip_address": fp.ip_address}),
        )
    )
    await db_session.commit()
    return {"id": device_id, "message": "Device marked as trusted", "is_trusted": True}


@router.delete("/devices/{device_id}", status_code=status.HTTP_200_OK)
async def remove_device(
    device_id: int,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """Remove an owned DeviceFingerprint record."""
    fp_res = await db_session.execute(
        select(DeviceFingerprint).where(
            DeviceFingerprint.id == device_id,
            DeviceFingerprint.user_id == current_user.id,
        )
    )
    fp = fp_res.scalars().first()
    if not fp:
        raise HTTPException(status_code=404, detail="Device not found")
    await db_session.delete(fp)
    db_session.add(
        AuditLog(
            admin_id=current_user.id,
            user_id=current_user.id,
            action_type="device_removed",
            status="success",
            details=json.dumps({"device_id": device_id}),
        )
    )
    await db_session.commit()
    return {"id": device_id, "message": "Device removed successfully"}


# Two-Factor Authentication endpoints
@router.get("/2fa/setup")
async def get_2fa_setup(
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """Generate TOTP setup secret, QR code, and available 2FA methods."""
    secret = MFAService.decrypt_secret(current_user.mfa_secret) or MFAService.generate_secret()
    uri = MFAService.get_provisioning_uri(secret, current_user.email, app_name="Finanza Bank")
    qr_code = MFAService.generate_qr_code(uri)
    return {
        "mfa_enabled": bool(getattr(current_user, "mfa_enabled", False)),
        "secret": secret,
        "provisioning_uri": uri,
        "qr_code": qr_code,
        "methods": [
            {"id": "authenticator", "name": "Authenticator App (TOTP)", "enabled": bool(current_user.mfa_secret)},
            {"id": "webauthn", "name": "Device Biometrics / Passkey", "enabled": True},
        ],
    }


@router.post("/2fa/enable", status_code=status.HTTP_200_OK)
async def enable_2fa(
    method_data: dict,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """Enable two-factor authentication, verifying TOTP when secret+code are supplied, without overwriting WebAuthn keys."""
    payload = method_data or {}
    method = payload.get("method") or "authenticator"
    secret = (payload.get("secret") or "").strip()
    code = (payload.get("code") or "").strip()

    backup_codes = []
    if secret:
        if not code or not MFAService.verify_token(secret, code):
            raise HTTPException(status_code=400, detail="Invalid authenticator verification code.")
        backup_codes = MFAService.generate_backup_codes(8)
        await MFAService.enable_mfa_for_user(db_session, current_user.id, secret, backup_codes)
    else:
        current_user.mfa_enabled = True
        db_session.add(current_user)

    settings_row, prefs = await _get_or_create_settings(db_session, current_user.id)
    settings_row.two_factor_enabled = True
    prefs["two_factor_method"] = method
    settings_row.preferences = json.dumps(prefs)
    db_session.add(settings_row)
    await db_session.commit()

    resp = {
        "method": method,
        "message": "Two-factor authentication enabled",
        "enabled": True,
    }
    if backup_codes:
        resp["backup_codes"] = backup_codes
    return resp


@router.post("/2fa/disable", status_code=status.HTTP_200_OK)
async def disable_2fa(
    payload: Optional[dict] = None,
    x_step_up_token: Optional[str] = Header(None),
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """Disable two-factor authentication after verifying current password, TOTP, or step-up token."""
    body = payload or {}
    password = body.get("password") or ""
    code = (body.get("code") or "").strip()

    step_up_ok = bool(x_step_up_token and webauthn_service.consume_step_up_token(x_step_up_token, current_user.id, "security_change"))
    pwd_ok = bool(password and verify_password(password, current_user.hashed_password))
    totp_ok = bool(code and current_user.mfa_secret and MFAService.verify_token(current_user.mfa_secret, code))
    if not (step_up_ok or pwd_ok or totp_ok):
        raise HTTPException(status_code=403, detail="Current password, authenticator code, or step-up verification is required to disable 2FA.")

    await MFAService.disable_mfa_for_user(db_session, current_user.id)
    settings_row, prefs = await _get_or_create_settings(db_session, current_user.id)
    settings_row.two_factor_enabled = False
    prefs["two_factor_method"] = None
    settings_row.preferences = json.dumps(prefs)
    db_session.add(settings_row)
    db_session.add(
        AuditLog(
            admin_id=current_user.id,
            user_id=current_user.id,
            action_type="MFA_DISABLED",
            status="success",
        )
    )
    await db_session.commit()
    return {
        "message": "Two-factor authentication has been disabled",
        "timestamp": datetime.utcnow().isoformat(),
        "enabled": False,
    }


@router.post("/2fa/backup-codes")
async def get_backup_codes(
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """Regenerate one-time 2FA backup codes and store ONLY hashed codes in the user record."""
    backup_codes = MFAService.generate_backup_codes(8)
    current_user.mfa_backup_codes = ",".join([get_password_hash(c) for c in backup_codes])
    db_session.add(current_user)
    await db_session.commit()
    return {
        "backup_codes": backup_codes,
        "message": "Save these codes in a secure place. Each code can be used once.",
    }


@router.post("/2fa/verify", status_code=status.HTTP_200_OK)
async def verify_2fa_code(
    code_data: dict,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """Verify a 6-digit TOTP or backup code against the user's configured MFA credentials."""
    code = ((code_data or {}).get("code") or "").strip()
    if len(code) < 6:
        raise HTTPException(status_code=400, detail="Invalid code format")

    totp_ok = bool(current_user.mfa_secret) and MFAService.verify_token(current_user.mfa_secret, code)
    backup_ok = False
    if not totp_ok:
        backup_ok = await MFAService.verify_backup_code(db_session, current_user.id, code)

    if not (totp_ok or backup_ok):
        raise HTTPException(status_code=401, detail="Invalid authenticator or backup code")

    return {"valid": True, "message": "Code verified successfully"}


@router.post("/suspicious-activity", status_code=status.HTTP_200_OK)
async def report_suspicious_activity(
    activity_data: dict,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """Record a suspicious account activity report in the audit trail."""
    db_session.add(
        AuditLog(
            admin_id=current_user.id,
            user_id=current_user.id,
            action_type="SUSPICIOUS_ACTIVITY_REPORTED",
            status="success",
            details=json.dumps(activity_data or {}),
        )
    )
    await db_session.commit()
    return {
        "message": "Thank you. Your report has been logged for immediate security review.",
        "timestamp": datetime.utcnow().isoformat(),
    }


@router.post("/report-suspicious/{log_id}", status_code=status.HTTP_200_OK)
async def report_suspicious_login(
    log_id: int,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """Report a specific login event as suspicious and record it in the audit trail."""
    db_session.add(
        AuditLog(
            admin_id=current_user.id,
            user_id=current_user.id,
            action_type="SUSPICIOUS_LOGIN_REPORTED",
            status="success",
            details=json.dumps({"reported_log_id": log_id}),
        )
    )
    await db_session.commit()
    return {
        "message": "Thank you. We've logged the suspicious login for investigation.",
        "log_id": log_id,
    }
