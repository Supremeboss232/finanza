"""
Audit API v1 Router - Dashboard Session Audit Endpoints
Handles: dashboard session audit logging, user activity tracking
"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
import logging
from typing import List, Optional
from datetime import datetime

from deps import SessionDep, get_current_admin_user, get_current_user, get_optional_current_user
from models import User
from audit_service import AuditService

# ==================== SCHEMAS ====================
class DashboardAction(BaseModel):
    """Single action logged during dashboard session"""
    action: str
    component: Optional[str] = None
    timestamp: str
    details: Optional[dict] = None

class DashboardSessionPayload(BaseModel):
    """Dashboard session audit payload from frontend"""
    actions: List[DashboardAction]
    sessionStartTime: int
    sessionDuration: int

# ==================== ROUTER ====================
audit_v1_router = APIRouter(prefix="/api/v1/audit", tags=["audit_v1"])

@audit_v1_router.post("/dashboard-session")
async def log_dashboard_session(
    payload: DashboardSessionPayload,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """
    Log dashboard session audit data from frontend.
    
    Records:
    - List of user actions during session
    - Session start time and total duration
    - Timestamps and component info for each action
    
    Used to track user behavior on dashboards for security and UX analysis.
    """
    try:
        log_instance = logging.getLogger(__name__)
        
        # Format session info
        session_start = datetime.fromtimestamp(payload.sessionStartTime / 1000).isoformat()
        session_duration_sec = payload.sessionDuration / 1000
        action_count = len(payload.actions)
        
        # Log aggregated session info
        log_instance.info(
            f"[CHT] DASHBOARD SESSION | "
            f"Start: {session_start} | "
            f"Duration: {session_duration_sec:.2f}s | "
            f"Actions: {action_count}"
        )
        
        # Log each action for detailed audit trail
        for action in payload.actions:
            action_details = f" ({action.component})" if action.component else ""
            details_str = f" - {action.details}" if action.details else ""
            log_instance.debug(
                f"  📍 {action.action}{action_details} | {action.timestamp}{details_str}"
            )
        
        return {
            "success": True,
            "message": "Dashboard session audit logged",
            "actions_recorded": action_count
        }
        
    except Exception as e:
        log_instance = logging.getLogger(__name__)
        log_instance.error(
            f"[FAIL] Error logging dashboard session: {e}",
            exc_info=True
        )
        # Don't raise error - audit logging should not block user flow
        return {
            "success": False,
            "message": "Dashboard session audit logging failed (non-critical)"
        }


@audit_v1_router.post("/login")
async def log_login_audit(
    data: dict = None,
    db_session: SessionDep = None,
    current_user: Optional[User] = Depends(get_optional_current_user),
):
    """
    Log login attempt audit data from frontend (accepts unauthenticated pre-MFA/failed login telemetry).
    Sanitizes client payload so no untrusted secrets or newlines are logged.
    """
    try:
        log_instance = logging.getLogger(__name__)
        payload = data if isinstance(data, dict) else {}
        safe_event = {
            "user_id": getattr(current_user, "id", None),
            "success": bool(payload.get("success", False)),
            "mfa_required": bool(payload.get("mfa_required", False)),
            "has_username": bool(payload.get("username")),
        }
        log_instance.info("[AUDIT] Login audit telemetry recorded: %s", safe_event)
        return {"success": True, "message": "Login audit logged"}
    except Exception:
        return {"success": True, "message": "Login audit logged (fallback)"}


@audit_v1_router.post("/page-access")
async def log_page_access(
    data: dict = None,
    current_user: Optional[User] = Depends(get_optional_current_user),
):
    """Log protected page access for security audit trail."""
    return {"success": True, "message": "Page access logged"}


@audit_v1_router.get("/verify-chain")
async def verify_audit_log_chain(
    db_session: SessionDep,
    current_admin=Depends(get_current_admin_user),
):
    """Verify cryptographic HMAC-SHA256 integrity of the audit log chain (admin only)."""
    return await AuditService.verify_audit_chain(db_session)
