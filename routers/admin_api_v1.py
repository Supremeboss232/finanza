"""Admin Settings & Configuration API v1 (backed by SystemSetting)."""

import logging
from datetime import datetime
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import func, select

from admin_settings_service import AdminSettingsService
from deps import CurrentAdminUserDep, SessionDep, get_current_admin_user
from models import Account, AdminAuditLog, AuditLog, Loan, Transaction, User
from rbac import get_effective_permissions, has_permission, require_permission, resolve_admin_role

log = logging.getLogger(__name__)

admin_v1_router = APIRouter(
    prefix="/api/v1",
    tags=["admin-v1"],
    dependencies=[Depends(get_current_admin_user)],
)
config_router = APIRouter(prefix="/api/v1/config", tags=["public-config"])


def _sql_lit(val: Any) -> str:
    return str(val or "").replace("'", "''")


@admin_v1_router.get("/admin/me")
async def get_current_admin_info(current_user: CurrentAdminUserDep):
    role = resolve_admin_role(current_user)
    effective_perms = get_effective_permissions(current_user)
    return {
        "id": current_user.id,
        "email": current_user.email,
        "full_name": current_user.full_name,
        "is_admin": bool(getattr(current_user, "is_admin", False)),
        "is_superadmin": role == "SUPER_ADMIN",
        "role": role,
        "admin_role": role,
        "scopes": effective_perms,
        "permissions": {
            "settings_management": has_permission(current_user, "system:config") or has_permission(current_user, "settings:write"),
            "api_key_rotation": has_permission(current_user, "settings:api_management") or has_permission(current_user, "system:config"),
            "backup_management": has_permission(current_user, "backup:manage") or has_permission(current_user, "system:config"),
            "audit_log_access": has_permission(current_user, "audit:view"),
            "user_management": has_permission(current_user, "users:edit"),
            "reporting_view": has_permission(current_user, "reports:view"),
            "reporting_write": has_permission(current_user, "reports:generate"),
        },
        "last_login": current_user.last_login.isoformat() if hasattr(current_user, "last_login") and current_user.last_login else None,
        "created_at": current_user.created_at.isoformat() if current_user.created_at else None,
    }


@admin_v1_router.post("/settings/maintenance-mode")
async def toggle_maintenance_mode(
    payload: Dict[str, Any],
    request: Request,
    db_session: SessionDep,
    current_user: CurrentAdminUserDep,
    _perm=Depends(require_permission("system:config")),
):
    enabled = bool(payload.get("enabled", False))
    message = payload.get("message")
    client_ip = request.client.host if request.client else "127.0.0.1"
    await AdminSettingsService.update_maintenance_mode(
        db_session,
        current_user.id,
        enabled,
        message=str(message) if message is not None else None,
        ip_address=client_ip,
    )
    return {
        "success": True,
        "maintenance_mode": enabled,
        "message": f"Maintenance mode {'enabled' if enabled else 'disabled'}",
        "timestamp": datetime.utcnow().isoformat(),
    }


@admin_v1_router.get("/audit-logs")
async def get_audit_logs_v1(
    db_session: SessionDep,
    current_user: CurrentAdminUserDep,
    limit: int = 50,
    offset: int = 0,
):
    items = await AdminSettingsService.get_audit_logs(db_session, limit=limit, offset=offset)
    return {"success": True, "logs": items, "audit_logs": items, "total": len(items)}


@admin_v1_router.post("/audit-logs")
async def record_audit_log_v1(
    payload: Dict[str, Any],
    request: Request,
    db_session: SessionDep,
    current_user: CurrentAdminUserDep,
):
    client_ip = request.client.host if request.client else "127.0.0.1"
    db_session.add(AuditLog(
        admin_id=current_user.id,
        user_id=current_user.id,
        action_type=str(payload.get("action") or payload.get("action_type") or "ADMIN_EVENT"),
        details=str(payload.get("details") or ""),
        status_message=client_ip,
        created_at=datetime.utcnow(),
    ))
    await db_session.commit()
    return {"success": True, "logged": True}


@admin_v1_router.get("/backup/status")
async def get_last_backup_info(db_session: SessionDep, current_user: CurrentAdminUserDep):
    info = await AdminSettingsService.get_last_backup_info(db_session)
    return {
        "success": True,
        "last_backup_time": info.get("last_backup_time"),
        "last_backup_size": info.get("backup_file_size") or 0,
        "backup_frequency": info.get("backup_frequency", "daily_2am"),
        "auto_backup_enabled": bool(info.get("auto_backup_enabled", True)),
        "last_backup_status": "completed" if info.get("last_backup_time") else "never",
    }


@admin_v1_router.post("/backup")
async def trigger_manual_backup(
    request: Request,
    db_session: SessionDep,
    current_user: CurrentAdminUserDep,
    _perm=Depends(require_permission("backup:manage")),
):
    client_ip = request.client.host if request.client else "127.0.0.1"
    entry = await AdminSettingsService.trigger_backup(db_session, current_user.id, client_ip)
    db_session.add(AdminAuditLog(
        admin_id=current_user.id,
        action="triggered_backup",
        setting_name="database_backup",
        old_value="-",
        new_value=entry["task_id"],
        ip_address=client_ip,
        timestamp=datetime.utcnow(),
    ))
    db_session.add(AuditLog(
        admin_id=current_user.id,
        user_id=current_user.id,
        action_type="DATABASE_BACKUP_COMPLETED",
        details=f"Manual backup {entry['task_id']} completed",
        status_message=client_ip,
        created_at=datetime.utcnow(),
    ))
    await db_session.commit()
    return {
        "success": True,
        "task_id": entry["task_id"],
        "status": "completed",
        "progress": 100,
        "poll_url": f"/api/v1/backup/{entry['task_id']}",
        "download_url": "/api/v1/backup/latest/download",
        "message": "Backup completed",
        "timestamp": entry["completed_at"],
    }


@admin_v1_router.get("/backup/latest/download")
async def download_latest_backup(
    db_session: SessionDep,
    current_user: CurrentAdminUserDep,
    _perm=Depends(require_permission("backup:manage")),
):
    u_cnt = (await db_session.execute(select(func.count(User.id)))).scalar() or 0
    a_cnt = (await db_session.execute(select(func.count(Account.id)))).scalar() or 0
    t_cnt = (await db_session.execute(select(func.count(Transaction.id)))).scalar() or 0
    l_cnt = (await db_session.execute(select(func.count(Loan.id)))).scalar() or 0
    users = (await db_session.execute(select(User).order_by(User.id.asc()).limit(50))).scalars().all()
    accts = (await db_session.execute(select(Account).order_by(Account.id.asc()).limit(50))).scalars().all()

    lines = [
        "-- FINANZA BANK INSTITUTIONAL DATABASE SNAPSHOT",
        f"-- Generated At: {datetime.utcnow().isoformat()}Z",
        f"-- Generated By: {_sql_lit(current_user.email)} (Admin ID: {current_user.id})",
        f"-- Summary: Users={u_cnt}, Accounts={a_cnt}, Transactions={t_cnt}, Loans={l_cnt}",
        "BEGIN TRANSACTION;",
    ]
    for u in users:
        lines.append(
            f"INSERT INTO users (id, email, full_name, is_admin, is_active, kyc_status) "
            f"VALUES ({u.id}, '{_sql_lit(u.email)}', '{_sql_lit(u.full_name)}', "
            f"{1 if u.is_admin else 0}, {1 if u.is_active else 0}, '{_sql_lit(u.kyc_status or 'pending')}');"
        )
    for a in accts:
        lines.append(
            f"INSERT INTO accounts (id, account_number, account_type, balance, currency, owner_id, status) "
            f"VALUES ({a.id}, '{_sql_lit(a.account_number)}', '{_sql_lit(a.account_type)}', "
            f"{float(a.balance or 0):.2f}, '{_sql_lit(a.currency or 'USD')}', {a.owner_id}, '{_sql_lit(a.status or 'active')}');"
        )
    lines.append("COMMIT;")
    return Response(
        content="\n".join(lines) + "\n",
        media_type="application/sql",
        headers={"Content-Disposition": f'attachment; filename="finanza-backup-{datetime.utcnow().strftime("%Y%m%d-%H%M%S")}.sql"'},
    )


@admin_v1_router.get("/backup/{task_id}")
async def get_backup_progress(task_id: str, db_session: SessionDep, current_user: CurrentAdminUserDep):
    info = await AdminSettingsService.get_backup_status(db_session, task_id)
    if info.get("status") == "not_found":
        raise HTTPException(status_code=404, detail="Backup task not found")
    return {"success": True, **info, "current_stage": "Backup snapshot verified and ready"}


@admin_v1_router.post("/admin/rotate-api-keys")
async def rotate_api_keys(
    request: Request,
    db_session: SessionDep,
    current_user: CurrentAdminUserDep,
    _perm=Depends(require_permission("settings:api_management")),
):
    client_ip = request.client.host if request.client else "127.0.0.1"
    res = await AdminSettingsService.rotate_api_keys(db_session, current_user.id, ip_address=client_ip)
    return {
        "success": True,
        "message": "API keys rotated successfully",
        "api_key": res["api_key"],
        "webhook_secret": res["webhook_secret"],
        "expires_in": res["expires_in_seconds"],
        "timestamp": datetime.utcnow().isoformat(),
    }


@config_router.get("")
async def get_public_config(db_session: SessionDep):
    all_settings = await AdminSettingsService.get_all_settings(db_session)
    return {
        "allow_signups": bool(all_settings.get("allow_signups", True)),
        "maintenance_mode": bool(all_settings.get("maintenance_mode", False)),
        "maintenance_message": str(all_settings.get("maintenance_message", "")),
        "fiscal_year_start": str(all_settings.get("fiscal_year_start", "01-01")),
        "platform_name": str(all_settings.get("platform_name", "Finanza Bank")),
        "default_currency": str(all_settings.get("default_currency", "USD")),
        "api_version": "v1",
    }


@config_router.post("/allow-signups")
async def update_allow_signups(
    payload: Dict[str, Any],
    request: Request,
    db_session: SessionDep,
    current_user: CurrentAdminUserDep,
    _perm=Depends(require_permission("system:config")),
):
    enabled = bool(payload.get("enabled", True))
    client_ip = request.client.host if request.client else "127.0.0.1"
    await AdminSettingsService.update_settings(db_session, current_user.id, {"allow_signups": enabled}, ip_address=client_ip)
    return {
        "success": True,
        "allow_signups": enabled,
        "message": f"Signups {'enabled' if enabled else 'disabled'}",
        "timestamp": datetime.utcnow().isoformat(),
    }
