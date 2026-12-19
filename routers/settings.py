"""User & Admin Settings API endpoints."""

from datetime import datetime
from typing import Any, Dict

from fastapi import APIRouter, Body, Depends, HTTPException, Request, status

from admin_settings_service import AdminSettingsService
from crud import get_or_create_user_settings, update_user, update_user_settings
from deps import SessionDep, get_current_user
from models import User
from rbac import has_permission
from schemas import UserUpdate

router = APIRouter(
    prefix="/api/v1/settings",
    tags=["settings"],
    dependencies=[Depends(get_current_user)],
)

_USER_PREF_FIELDS = {
    "two_factor_enabled",
    "email_notifications",
    "sms_notifications",
    "phone_number",
    "address",
    "preferences",
}


def _normalize_user_settings(s: Any) -> Any:
    if getattr(s, "created_at", None) is None:
        s.created_at = datetime.utcnow()
    if getattr(s, "updated_at", None) is None:
        s.updated_at = s.created_at or datetime.utcnow()
    return s


def _mask_sensitive_settings(sys_settings: Dict[str, Any]) -> Dict[str, Any]:
    return {
        k: ("••••••••" if (k in AdminSettingsService.SENSITIVE_FIELDS and v) else v)
        for k, v in sys_settings.items()
    }


@router.get("")
async def get_settings(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Get current user's settings; include masked system settings only for authorized admins."""
    user_settings = _normalize_user_settings(await get_or_create_user_settings(db_session, current_user.id))
    base = {
        "id": user_settings.id,
        "user_id": user_settings.user_id,
        "two_factor_enabled": bool(user_settings.two_factor_enabled),
        "email_notifications": bool(user_settings.email_notifications),
        "sms_notifications": bool(user_settings.sms_notifications),
        "phone_number": user_settings.phone_number,
        "address": user_settings.address,
        "preferences": user_settings.preferences,
        "created_at": user_settings.created_at.isoformat(),
        "updated_at": user_settings.updated_at.isoformat(),
        "success": True,
    }
    if getattr(current_user, "is_admin", False) and (
        has_permission(current_user, "system:config")
        or has_permission(current_user, "settings:read")
        or has_permission(current_user, "settings:write")
    ):
        sys_settings = await AdminSettingsService.get_all_settings(db_session)
        return {**_mask_sensitive_settings(sys_settings), **base}
    return base


@router.put("")
@router.post("")
async def update_settings(
    request: Request,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    payload: Dict[str, Any] = Body(default={}),
):
    """Update current user's preferences and/or system settings (admin RBAC required)."""
    user_updates = {k: v for k, v in payload.items() if k in _USER_PREF_FIELDS}
    sys_updates = {k: v for k, v in payload.items() if k not in _USER_PREF_FIELDS}

    if sys_updates:
        if not getattr(current_user, "is_admin", False) or not (
            has_permission(current_user, "system:config")
            or has_permission(current_user, "settings:write")
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin settings permission required to update system settings",
            )

    if user_updates:
        user_settings = await update_user_settings(db_session, current_user.id, user_updates)
    else:
        user_settings = await get_or_create_user_settings(db_session, current_user.id)
    user_settings = _normalize_user_settings(user_settings)

    client_ip = request.client.host if request.client else "127.0.0.1"
    if sys_updates:
        await AdminSettingsService.update_settings(
            db_session, current_user.id, sys_updates, ip_address=client_ip
        )

    base = {
        "id": user_settings.id,
        "user_id": user_settings.user_id,
        "two_factor_enabled": bool(user_settings.two_factor_enabled),
        "email_notifications": bool(user_settings.email_notifications),
        "sms_notifications": bool(user_settings.sms_notifications),
        "phone_number": user_settings.phone_number,
        "address": user_settings.address,
        "preferences": user_settings.preferences,
        "created_at": user_settings.created_at.isoformat(),
        "updated_at": user_settings.updated_at.isoformat(),
        "success": True,
        "message": "Settings updated successfully",
    }
    if getattr(current_user, "is_admin", False):
        sys_settings = await AdminSettingsService.get_all_settings(db_session)
        return {**_mask_sensitive_settings(sys_settings), **base}
    return base


@router.get("/maintenance-mode")
async def get_maintenance_mode_status(db_session: SessionDep):
    """Read current maintenance mode status."""
    enabled = await AdminSettingsService.get_setting(db_session, "maintenance_mode", False)
    message = await AdminSettingsService.get_setting(db_session, "maintenance_message", "")
    return {
        "success": True,
        "enabled": bool(enabled),
        "maintenance_mode": bool(enabled),
        "message": message or "",
        "timestamp": datetime.utcnow().isoformat(),
    }


@router.put("/profile", response_model=dict)
async def update_profile(
    profile_data: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    allowed_fields = ["full_name"]
    filtered_data = {k: v for k, v in profile_data.items() if k in allowed_fields}
    if not filtered_data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No valid fields to update")
    user_update = UserUpdate(**filtered_data, password=None)
    await update_user(db_session, current_user.id, user_update)
    return {"message": "Profile updated successfully", "success": True}


@router.put("/password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    password_data: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    old_password = password_data.get("old_password")
    new_password = password_data.get("new_password")
    if not old_password or not new_password:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Both old_password and new_password are required")
    if len(new_password) < 8:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Password must be at least 8 characters")
    from auth_utils import get_password_hash, verify_password
    if not verify_password(old_password, current_user.hashed_password):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Old password is incorrect")
    user_update = UserUpdate(password=new_password)
    user_update.hashed_password = get_password_hash(new_password)
    await update_user(db_session, current_user.id, user_update)


@router.put("/2fa/{action}", status_code=status.HTTP_204_NO_CONTENT)
async def toggle_two_factor_auth(
    action: str,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    if action not in ["enable", "disable"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Action must be 'enable' or 'disable'")
    await update_user_settings(db_session, current_user.id, {"two_factor_enabled": action == "enable"})
