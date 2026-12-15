# routers/accounts_api.py
# Account management API endpoints - account CRUD, holds, statements, transactions, sweeps

from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from account_management_service import (
    AccountManagementService,
    InterestAccrualService,
    StatementGenerationService,
    SweepService,
    TransactionHistoryService,
)
from audit_service import AuditService
from deps import get_current_user, get_sync_db as get_db
from models import Account, User
from rbac import has_permission, require_permission


class AccountCreateRequest(BaseModel):
    owner_id: int
    account_type_name: str
    initial_deposit: float = 0.0


class HoldRequest(BaseModel):
    hold_type: str
    amount: Optional[float] = None
    reason: str
    applied_by: Optional[int] = None
    expires_in_days: Optional[int] = None


class SweepRequest(BaseModel):
    target_account_id: int
    frequency: str
    minimum_threshold: float
    maximum_amount: Optional[float] = None


class CloseAccountRequest(BaseModel):
    closure_reason: str
    initiated_by: Optional[int] = None


router = APIRouter(
    prefix="/api/v1/accounts",
    dependencies=[Depends(get_current_user)],
    tags=["accounts"],
    responses={404: {"description": "Not found"}},
)


def _assert_account_access(
    db: Session,
    account_id: int,
    current_user: User,
    admin_permission: str = "users:view",
) -> Account:
    acc = db.query(Account).filter(Account.id == account_id).first()
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    is_owner = acc.owner_id == current_user.id
    is_authorized_admin = bool(getattr(current_user, "is_admin", False)) and has_permission(
        current_user, admin_permission
    )
    if not is_owner and not is_authorized_admin:
        raise HTTPException(status_code=403, detail="Not authorized to access this account")
    return acc


@router.get("/health")
async def health() -> dict:
    return {"status": "healthy", "service": "accounts_api"}


@router.post("/")
async def create_account(
    request: AccountCreateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    is_authorized_admin = bool(getattr(current_user, "is_admin", False)) and has_permission(
        current_user, "users:edit"
    )
    if request.owner_id != current_user.id and not is_authorized_admin:
        raise HTTPException(status_code=403, detail="Cannot create account for another user")

    result = await AccountManagementService.open_account(
        db=db,
        owner_id=request.owner_id,
        account_type_name=request.account_type_name,
        initial_deposit=request.initial_deposit,
    )
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "Unable to open account"))

    await AuditService.log_account_action(
        db=db,
        account_id=result["account_id"],
        action="account_opened",
        user_id=current_user.id,
        details={"account_type": result.get("account_type")},
    )
    return result


@router.get("/{account_id}")
async def get_account(
    account_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    _assert_account_access(db, account_id, current_user, "users:view")
    balance_result = await AccountManagementService.get_account_balance(db, account_id)
    available_result = await AccountManagementService.get_available_balance(db, account_id)
    if not balance_result.get("success"):
        raise HTTPException(status_code=404, detail=balance_result.get("error", "Account not found"))
    return {
        **balance_result,
        "available_balance": available_result.get("available_balance", 0.0),
        "held_amount": available_result.get("held_amount", 0.0),
    }


@router.get("/{account_id}/balance")
async def get_balance(
    account_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    _assert_account_access(db, account_id, current_user, "users:view")
    return await AccountManagementService.get_account_balance(db, account_id)


@router.get("/{account_id}/available-balance")
async def get_available_balance(
    account_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    _assert_account_access(db, account_id, current_user, "users:view")
    return await AccountManagementService.get_available_balance(db, account_id)


@router.post("/{account_id}/close")
async def close_account(
    account_id: int,
    request: CloseAccountRequest,
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_permission("users:edit")),
) -> dict:
    result = await AccountManagementService.close_account(
        db=db,
        account_id=account_id,
        closure_reason=request.closure_reason,
        initiated_by=current_admin.id,
    )
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "Unable to close account"))
    await AuditService.log_account_action(
        db=db,
        account_id=account_id,
        action="account_closed",
        user_id=current_admin.id,
        details={"reason": request.closure_reason},
    )
    return result


@router.post("/{account_id}/holds")
async def place_hold(
    account_id: int,
    request: HoldRequest,
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_permission("users:freeze")),
) -> dict:
    result = await AccountManagementService.place_hold(
        db=db,
        account_id=account_id,
        hold_type=request.hold_type,
        amount=request.amount,
        reason=request.reason,
        applied_by=current_admin.id,
        expires_in_days=request.expires_in_days,
    )
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "Unable to place hold"))
    await AuditService.log_account_action(
        db=db,
        account_id=account_id,
        action="hold_placed",
        user_id=current_admin.id,
        details={"hold_type": request.hold_type, "amount": request.amount},
    )
    return result


@router.get("/{account_id}/holds")
async def list_holds(
    account_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    _assert_account_access(db, account_id, current_user, "users:view")
    holds = await AccountManagementService.list_active_holds(db, account_id)
    return {
        "success": True,
        "account_id": account_id,
        "hold_count": len(holds),
        "holds": holds,
    }


@router.delete("/{account_id}/holds/{hold_id}")
async def release_hold(
    account_id: int,
    hold_id: int,
    release_reason: str = Query(...),
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_permission("users:freeze")),
) -> dict:
    result = await AccountManagementService.release_hold(
        db=db,
        hold_id=hold_id,
        release_reason=release_reason,
        account_id=account_id,
    )
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result.get("error", "Hold not found"))
    await AuditService.log_account_action(
        db=db,
        account_id=account_id,
        action="hold_released",
        user_id=current_admin.id,
        details={"hold_id": hold_id, "reason": release_reason},
    )
    return result


@router.post("/{account_id}/statements")
async def generate_statement(
    account_id: int,
    days: int = Query(30, ge=1, le=365),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    _assert_account_access(db, account_id, current_user, "reports:view")
    period_end = datetime.utcnow()
    period_start = period_end - timedelta(days=days)
    result = await StatementGenerationService.generate_statement(
        db=db,
        account_id=account_id,
        period_start=period_start,
        period_end=period_end,
    )
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "Statement generation failed"))
    await AuditService.log_account_action(
        db=db,
        account_id=account_id,
        action="statement_generated",
        user_id=current_user.id,
        details={"period_days": days},
    )
    return result


@router.get("/{account_id}/statements/{statement_id}")
async def get_statement(
    account_id: int,
    statement_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    _assert_account_access(db, account_id, current_user, "reports:view")
    result = await StatementGenerationService.get_statement(db, statement_id, account_id=account_id)
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result.get("error", "Statement not found"))
    return result


@router.get("/{account_id}/transactions")
async def get_transactions(
    account_id: int,
    days: int = Query(90, ge=1, le=365),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    _assert_account_access(db, account_id, current_user, "transactions:view")
    return await TransactionHistoryService.get_transaction_history(
        db=db,
        account_id=account_id,
        days=days,
        limit=limit,
    )


@router.get("/{account_id}/transactions/export")
async def export_transactions(
    account_id: int,
    format_type: str = Query("csv", pattern="^(csv|json)$"),
    days: int = Query(90, ge=1, le=365),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    _assert_account_access(db, account_id, current_user, "transactions:view")
    return await TransactionHistoryService.export_transactions(
        db=db,
        account_id=account_id,
        format_type=format_type,
        days=days,
    )


@router.post("/{account_id}/interest/accrue")
async def accrue_interest(
    account_id: int,
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_permission("balance:adjust")),
) -> dict:
    result = await InterestAccrualService.accrue_daily_interest(db, account_id)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "Interest accrual failed"))
    await AuditService.log_account_action(
        db=db,
        account_id=account_id,
        action="interest_accrued",
        user_id=current_admin.id,
        details={"amount": result.get("accrued_amount")},
    )
    return result


@router.post("/{account_id}/interest/post")
async def post_interest(
    account_id: int,
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_permission("balance:adjust")),
) -> dict:
    result = await InterestAccrualService.post_monthly_interest(db, account_id)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "Interest posting failed"))
    await AuditService.log_account_action(
        db=db,
        account_id=account_id,
        action="interest_posted",
        user_id=current_admin.id,
        details={"amount": result.get("posted_amount")},
    )
    return result


@router.post("/{account_id}/sweep")
async def setup_sweep(
    account_id: int,
    request: SweepRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    _assert_account_access(db, account_id, current_user, "balance:adjust")
    _assert_account_access(db, request.target_account_id, current_user, "balance:adjust")
    result = await SweepService.setup_sweep(
        db=db,
        account_id=account_id,
        target_account_id=request.target_account_id,
        frequency=request.frequency,
        minimum_threshold=request.minimum_threshold,
        maximum_amount=request.maximum_amount,
    )
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "Sweep setup failed"))
    await AuditService.log_account_action(
        db=db,
        account_id=account_id,
        action="sweep_configured",
        user_id=current_user.id,
        details={"target": request.target_account_id, "frequency": request.frequency},
    )
    return result


@router.post("/{account_id}/sweep/{sweep_id}/execute")
async def execute_sweep(
    account_id: int,
    sweep_id: int,
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_permission("balance:adjust")),
) -> dict:
    result = await SweepService.execute_sweep(db, sweep_id, account_id=account_id)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error") or result.get("message", "Sweep failed"))
    await AuditService.log_account_action(
        db=db,
        account_id=account_id,
        action="sweep_executed",
        user_id=current_admin.id,
        details={"sweep_id": sweep_id, "amount": result.get("sweep_amount")},
    )
    return result
