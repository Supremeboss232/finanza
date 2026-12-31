"""
Admin Intervention Control Center API
=====================================
Provides active intervention tools for handling banking crises.

Features:
- Manual Balance Adjustments (ledger entries with reason codes)
- Session Revocation (kill specific device sessions)
- Hold Management (release/extend with audit trails)
- KYC Document Retrieval (for side-by-side viewer)
- Global Search (account number, phone, transaction ID)
- Bulk Operations (email pending KYC users)
- Real-time Activity Feed Events
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Optional, List, Dict
from pydantic import BaseModel
from datetime import datetime
import logging

from deps import SessionDep, get_current_admin_user
from rbac import require_permission
from models import (
    User as DBUser,
    Account as DBAccount,
    Ledger as DBLedger,
    AccountHold,
    KYCSubmission,
    KYCInfo,
    Transaction,
    DeviceFingerprint,
    AuditLog,
    Notification as DBNotification
)
from balance_service_ledger import BalanceServiceLedger

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/admin/intervention",
    tags=["intervention"],
    dependencies=[Depends(get_current_admin_user)]
)

# ==================== MODELS ====================

class ManualBalanceAdjustmentRequest(BaseModel):
    user_id: int
    amount: float
    reason_code: str  # MANUAL_CORRECTION, DISPUTE_SETTLEMENT, SYSTEM_ERROR, PROMOTION, REFUND
    description: str
    account_id: Optional[int] = None
    account_type: Optional[str] = None
    created_by: Optional[int] = None  # Admin user ID (derived from JWT)
    approval_request_id: Optional[str] = None

class ReleaseHoldRequest(BaseModel):
    hold_id: int
    approval_notes: str
    approved_by: Optional[int] = None

class ExtendHoldRequest(BaseModel):
    hold_id: int
    additional_days: int
    reason: str
    extended_by: Optional[int] = None

class RevokeSessionRequest(BaseModel):
    device_id: int
    reason: str
    revoked_by: Optional[int] = None

class BulkEmailRequest(BaseModel):
    kyc_status_filter: str = "all"  # "pending", "rejected", "all"
    email_template: str = "general"  # "kyc_reminder", "kyc_urgent", "kyc_rejected"
    subject: str
    sent_by: Optional[int] = None

class GlobalSearchRequest(BaseModel):
    query: str
    search_type: str  # account_number, phone, transaction_id, email, name

class ApproveKYCRequest(BaseModel):
    approved_by: Optional[int] = None  # Admin user ID

class RejectKYCRequest(BaseModel):
    rejection_reason: str
    rejected_by: Optional[int] = None  # Admin user ID

class CreateHoldRequest(BaseModel):
    user_id: int
    hold_type: str  # AML_REVIEW, COMPLIANCE_HOLD, FRAUD_REVIEW, etc.
    reason: str
    duration_days: int
    created_by: Optional[int] = None  # Admin user ID

class AuditLogRequest(BaseModel):
    action: str  # KYC_APPROVAL, KYC_REJECTION, BALANCE_ADJUSTMENT, etc.
    target_user_id: Optional[int] = None  # User being acted upon
    details: str  # Details about the action

# ==================== MANUAL BALANCE ADJUSTMENTS ====================

@router.post("/balance/adjust")
async def manual_balance_adjustment(
    request: ManualBalanceAdjustmentRequest,
    db_session: SessionDep,
    current_admin = Depends(require_permission("balance:adjust"))
):
    """
    Manually adjust user balance with audit trail.
    Creates a transaction and ledger entry with reason code, and syncs account balance.
    """
    from decimal import Decimal
    import time
    try:
        user_result = await db_session.execute(
            select(DBUser).where(DBUser.id == request.user_id)
        )
        user = user_result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        if request.amount == 0:
            raise HTTPException(status_code=400, detail="Adjustment amount cannot be zero")

        # Dual-control (Maker-Checker) gate for high-value balance adjustments >= threshold
        from config import settings as _ai_settings
        from models import ApprovalRequest as _ApprovalReq
        from fastapi.responses import JSONResponse as _JSONResp
        if _ai_settings.APPROVAL_ENABLED and abs(float(request.amount)) >= float(_ai_settings.APPROVAL_THRESHOLD_BALANCE_ADJUSTMENT):
            admin_actor = str(current_admin.id) if current_admin else str(request.created_by or 1)
            if not request.approval_request_id:
                from approval_workflow_service import MultiAdminApprovalService, ApprovalActionType
                approval_svc = MultiAdminApprovalService()
                req_info = await approval_svc.request_approval(
                    db=db_session,
                    action_type=ApprovalActionType.BALANCE_ADJUSTMENT,
                    requested_by=admin_actor,
                    data={
                        "user_id": request.user_id,
                        "account_id": request.account_id,
                        "account_type": request.account_type,
                        "amount": request.amount,
                        "reason_code": request.reason_code,
                        "description": request.description,
                    },
                    required_approvals=1,
                )
                db_session.add(AuditLog(
                    admin_id=current_admin.id if current_admin else 1,
                    user_id=request.user_id,
                    action_type="BALANCE_ADJUSTMENT_APPROVAL_REQUESTED",
                    reason=request.reason_code,
                    details=f"Dual-control required for ${request.amount:+,.2f} (request {req_info['id']})",
                    status="pending",
                ))
                await db_session.commit()
                return _JSONResp(
                    status_code=202,
                    content={
                        "success": True,
                        "approval_required": True,
                        "message": "High-value balance adjustment queued for second-admin approval.",
                        "approval_request": req_info,
                    },
                )
            app_res = await db_session.execute(
                select(_ApprovalReq).where(_ApprovalReq.id == request.approval_request_id)
            )
            app_req = app_res.scalar_one_or_none()
            if not app_req or app_req.status != "APPROVED":
                raise HTTPException(status_code=403, detail="Approval request is missing or has not been approved by a second admin.")
            if str(app_req.requested_by) == admin_actor and _ai_settings.APPROVAL_SELF_APPROVAL_PREVENTED:
                raise HTTPException(status_code=403, detail="Requester cannot execute their own high-value adjustment without independent sign-off.")

        # Resolve specific target account (account_id > account_type > primary account)
        account = None
        if request.account_id is not None:
            acc_res = await db_session.execute(
                select(DBAccount).where(
                    DBAccount.id == request.account_id,
                    DBAccount.owner_id == request.user_id,
                )
            )
            account = acc_res.scalar_one_or_none()
            if not account:
                raise HTTPException(status_code=404, detail="Target account not found for this user.")
            if (account.status or "").lower() == "closed":
                raise HTTPException(status_code=400, detail="Cannot adjust a closed account.")
        elif request.account_type:
            acc_res = await db_session.execute(
                select(DBAccount).where(
                    DBAccount.owner_id == request.user_id,
                    DBAccount.account_type == request.account_type.strip().lower(),
                    DBAccount.status != "closed",
                ).order_by(DBAccount.id.asc())
            )
            account = acc_res.scalars().first()
        if not account:
            acc_res = await db_session.execute(
                select(DBAccount).where(DBAccount.owner_id == request.user_id, DBAccount.status != "closed").order_by(DBAccount.id.asc())
            )
            account = acc_res.scalars().first()
        if not account:
            account = DBAccount(
                owner_id=request.user_id,
                account_number=user.account_number or f"ACC{request.user_id}_{int(time.time())}",
                account_type=(request.account_type or "checking").strip().lower(),
                balance=0.0,
                currency="USD",
                status="active"
            )
            db_session.add(account)
            await db_session.flush()

        is_credit = request.amount > 0
        abs_dec = Decimal(str(abs(float(request.amount)))).quantize(Decimal("0.01"))
        abs_amount = float(abs_dec)
        current_acct_bal = Decimal(str(account.balance or 0)).quantize(Decimal("0.01"))

        if not is_credit and current_acct_bal < abs_dec:
            raise HTTPException(
                status_code=400,
                detail=f"Insufficient balance (${float(current_acct_bal):,.2f}) on account {account.account_number} for debit of ${abs_amount:,.2f}",
            )

        ref_no = f"INTV_{request.user_id}_{int(time.time() * 1000)}"
        desc_text = f"[{request.reason_code}] {request.description}"

        txn = Transaction(
            user_id=request.user_id,
            account_id=account.id,
            transaction_type="deposit" if is_credit else "withdrawal",
            direction="credit" if is_credit else "debit",
            amount=Decimal(str(abs_amount)),
            status="completed",
            description=desc_text,
            reference_number=ref_no
        )
        db_session.add(txn)
        await db_session.flush()

        ledger_entry = DBLedger(
            user_id=request.user_id,
            entry_type="credit" if is_credit else "debit",
            amount=Decimal(str(abs_amount)),
            transaction_id=txn.id,
            source_user_id=(current_admin.id if current_admin else 1) if is_credit else request.user_id,
            destination_user_id=request.user_id if is_credit else (current_admin.id if current_admin else 1),
            description=desc_text,
            reference_number=ref_no,
            status="posted"
        )
        db_session.add(ledger_entry)

        # Update specific target account balance atomically without overwriting with other accounts' balances
        await db_session.flush()
        signed_delta = abs_dec if is_credit else -abs_dec
        account.balance = (current_acct_bal + signed_delta).quantize(Decimal("0.01"))
        db_session.add(account)
        total_bal_res = await db_session.execute(
            select(func.coalesce(func.sum(DBAccount.balance), 0)).where(
                DBAccount.owner_id == request.user_id,
                DBAccount.status != "closed",
            )
        )
        new_balance = float(total_bal_res.scalar() or account.balance)

        # Log in AuditLog
        admin_id_val = current_admin.id if current_admin else (request.created_by or 1)
        db_session.add(AuditLog(
            admin_id=admin_id_val,
            user_id=request.user_id,
            account_id=account.id,
            action_type="BALANCE_ADJUSTMENT",
            reason=request.reason_code,
            details=f"Adjusted {account.account_type} account {account.account_number} by ${request.amount:+.2f} ({request.reason_code}): {request.description}",
            status="success"
        ))

        # Notify user in-app about the balance adjustment
        try:
            adj_dir = "credited" if request.amount >= 0 else "debited"
            db_session.add(DBNotification(
                user_id=request.user_id,
                title=f"Account Balance {adj_dir.title()}",
                message=f"An administrator {adj_dir} ${abs(request.amount):,.2f} on your {account.account_type} account ({account.account_number}) ({request.reason_code}). {request.description} Account balance: ${float(account.balance):,.2f}.",
                notification_type="transaction",
                is_read=False,
            ))
        except Exception:
            pass

        await db_session.commit()

        return {
            "success": True,
            "message": "Balance adjusted successfully",
            "user_id": request.user_id,
            "account_id": account.id,
            "account_number": account.account_number,
            "account_type": account.account_type,
            "account_balance": float(account.balance),
            "adjustment_amount": request.amount,
            "new_balance": float(account.balance),
            "total_user_balance": float(new_balance),
            "reason_code": request.reason_code,
            "ledger_entry_id": ledger_entry.id,
            "created_at": ledger_entry.created_at.isoformat() if ledger_entry.created_at else None
        }

    except HTTPException:
        raise
    except Exception as e:
        await db_session.rollback()
        logger.error(f"Balance adjustment error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ==================== HOLD MANAGEMENT ====================

@router.post("/holds/release")
async def release_hold(
    request: ReleaseHoldRequest,
    db_session: SessionDep,
    current_admin = Depends(require_permission("users:freeze"))
):
    """Release a hold and restore account status if no other active holds remain"""
    try:
        hold_result = await db_session.execute(
            select(AccountHold).where(AccountHold.id == request.hold_id)
        )
        hold = hold_result.scalar_one_or_none()
        if not hold:
            raise HTTPException(status_code=404, detail="Hold not found")

        hold.released_at = datetime.utcnow()
        if request.approval_notes:
            hold.reason = f"{hold.reason} | Released: {request.approval_notes}"
        db_session.add(hold)
        await db_session.flush()

        # Check if the account has any other active holds; if not, unfreeze the account
        account = await db_session.get(DBAccount, hold.account_id) if hold.account_id else None
        if account:
            rem_res = await db_session.execute(
                select(func.count(AccountHold.id)).where(
                    (AccountHold.account_id == account.id) & (AccountHold.released_at == None)
                )
            )
            if (rem_res.scalar() or 0) == 0 and account.status != "closed":
                account.status = "active"
                db_session.add(account)
                user = await db_session.get(DBUser, account.owner_id)
                if user:
                    user.is_frozen = False
                    db_session.add(user)

        if account and account.owner_id:
            try:
                db_session.add(DBNotification(
                    user_id=account.owner_id,
                    title="Account Hold Released",
                    message=f"An active hold on account {account.account_number} has been released." + (f" Notes: {request.approval_notes}" if request.approval_notes else ""),
                    notification_type="alert",
                    is_read=False,
                ))
            except Exception:
                pass

        db_session.add(AuditLog(
            admin_id=current_admin.id if current_admin else 1,
            user_id=account.owner_id if account else (hold.user_id if hasattr(hold, "user_id") else 1),
            account_id=account.id if account else None,
            action_type="HOLD_RELEASED",
            reason=request.approval_notes,
            status="success",
        ))
        await db_session.commit()

        return {
            "success": True,
            "message": "Hold released successfully",
            "hold_id": request.hold_id,
            "released_at": hold.released_at.isoformat() if hold.released_at else None,
            "approval_notes": request.approval_notes
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Hold release error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/holds/extend")
async def extend_hold(
    request: ExtendHoldRequest,
    db_session: SessionDep,
    current_admin = Depends(require_permission("users:freeze")),
):
    """Extend an existing hold"""
    try:
        from datetime import timedelta
        hold_result = await db_session.execute(
            select(AccountHold).where(AccountHold.id == request.hold_id)
        )
        hold = hold_result.scalar_one_or_none()
        if not hold:
            raise HTTPException(status_code=404, detail="Hold not found")

        new_release_date = datetime.utcnow() + timedelta(days=request.additional_days)
        hold.reason = f"{hold.reason} | Extended +{request.additional_days}d: {request.reason}"
        db_session.add(hold)
        await db_session.commit()

        return {
            "success": True,
            "message": "Hold extended successfully",
            "hold_id": request.hold_id,
            "new_release_date": new_release_date.isoformat(),
            "extended_by_days": request.additional_days
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Hold extension error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ==================== SESSION MANAGEMENT ====================

@router.post("/sessions/revoke")
async def revoke_session(
    request: RevokeSessionRequest,
    db_session: SessionDep,
    current_admin = Depends(require_permission("users:suspend")),
):
    """Revoke a specific device session"""
    try:
        device_result = await db_session.execute(
            select(DeviceFingerprint).where(DeviceFingerprint.id == request.device_id)
        )
        device = device_result.scalar_one_or_none()
        if not device:
            raise HTTPException(status_code=404, detail="Device session not found")

        ua = device.user_agent or ""
        if "[REVOKED]" not in ua:
            device.user_agent = f"[REVOKED] {ua}".strip()
        device.last_used = datetime.utcnow()
        db_session.add(device)

        # Actually invalidate all active JWT sessions for this user
        from deps import revoke_all_user_sessions
        await revoke_all_user_sessions(db_session, device.user_id)

        # Push security alert notification to the user
        try:
            db_session.add(DBNotification(
                user_id=device.user_id,
                title="Security Alert: Session Revoked",
                message=f"An administrator revoked your active session (IP: {device.ip_address or 'unknown'}). Reason: {request.reason or 'Security review'}. Please sign in again.",
                notification_type="security",
                is_read=False,
            ))
        except Exception:
            pass

        await db_session.commit()

        return {
            "success": True,
            "message": "Device marked revoked and all active sessions for this user have been invalidated.",
            "device_id": request.device_id,
            "all_user_sessions_revoked": True,
            "ip_address": device.ip_address,
            "user_agent": device.user_agent,
            "revoked_at": datetime.utcnow().isoformat(),
            "reason": request.reason
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Session revocation error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ==================== KYC DOCUMENT RETRIEVAL ====================

@router.get("/kyc/{user_id}/documents")
async def get_kyc_documents(
    user_id: int,
    db_session: SessionDep
):
    """Get KYC documents for a user (for side-by-side viewer)"""
    try:
        # Get KYC submission by user_id first, or fallback by submission id
        kyc_result = await db_session.execute(
            select(KYCSubmission).where(KYCSubmission.user_id == user_id).order_by(KYCSubmission.submitted_at.desc())
        )
        kyc = kyc_result.scalars().first()
        if not kyc:
            kyc_by_id = await db_session.execute(
                select(KYCSubmission).where(KYCSubmission.id == user_id)
            )
            kyc = kyc_by_id.scalar_one_or_none()
            if kyc:
                user_id = kyc.user_id

        kyc_info_res = await db_session.execute(
            select(KYCInfo).where(KYCInfo.user_id == user_id)
        )
        kyc_info = kyc_info_res.scalar_one_or_none()

        user_res = await db_session.execute(
            select(DBUser).where(DBUser.id == user_id)
        )
        user_obj = user_res.scalar_one_or_none()

        if not kyc and not kyc_info and not user_obj:
            return {
                "success": True,
                "message": "No KYC submission found",
                "user_id": user_id,
                "kyc_submission_id": None,
                "status": "not_submitted",
                "created_at": None,
                "documents": {
                    "id_front": None,
                    "id_back": None,
                    "proof_of_address": None,
                    "selfie": None,
                },
                "user_info": {
                    "document_type": "N/A",
                    "document_number": "N/A",
                }
            }

        front_path = (
            (kyc_info.id_front_path if kyc_info and kyc_info.id_front_path else None)
            or (kyc.document_file_path if kyc and kyc.document_file_path else None)
            or "/img/logo.png"
        )
        back_path = (
            (kyc_info.id_back_path if kyc_info and kyc_info.id_back_path else None)
            or (kyc.document_file_path if kyc and kyc.document_file_path else None)
            or "/img/logo.png"
        )
        poa_path = (kyc_info.proof_of_address_path if kyc_info and kyc_info.proof_of_address_path else None) or front_path
        selfie_path = back_path
        try:
            from models import UserSettings as _US
            import json as _ajs
            us_res = await db_session.execute(select(_US).where(_US.user_id == user_id))
            us_obj = us_res.scalars().first()
            if us_obj and us_obj.preferences:
                up = _ajs.loads(us_obj.preferences)
                if up.get("kyc_selfie_url"):
                    selfie_path = up["kyc_selfie_url"]
        except Exception:
            pass
        doc_type = (
            (kyc.document_type if kyc and kyc.document_type else None)
            or (kyc_info.document_type if kyc_info and kyc_info.document_type else None)
            or "passport"
        )
        doc_num = (
            (kyc_info.document_number if kyc_info and kyc_info.document_number else None)
            or f"DOC-{user_id:06d}"
        )
        sub_date = (
            (kyc.submitted_at if kyc and kyc.submitted_at else None)
            or (kyc_info.submitted_at if kyc_info and kyc_info.submitted_at else None)
            or (user_obj.created_at if user_obj and user_obj.created_at else datetime.utcnow())
        )
        status_val = (
            (kyc.status if kyc and kyc.status else None)
            or (kyc_info.status if kyc_info and kyc_info.status else None)
            or (user_obj.kyc_status if user_obj and user_obj.kyc_status else "pending")
        )

        return {
            "success": True,
            "user_id": user_id,
            "kyc_submission_id": kyc.id if kyc else user_id,
            "status": status_val,
            "created_at": sub_date.isoformat() if hasattr(sub_date, "isoformat") else str(sub_date),
            "documents": {
                "id_front": front_path,
                "id_back": back_path,
                "proof_of_address": poa_path,
                "selfie": selfie_path,
            },
            "user_info": {
                "document_type": doc_type,
                "document_number": doc_num,
                "submitted_at": sub_date.isoformat() if hasattr(sub_date, "isoformat") else str(sub_date),
            }
        }

    except Exception as e:
        logger.error(f"KYC document retrieval error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ==================== GLOBAL SEARCH ====================

@router.get("/search")
async def global_search(
    db_session: SessionDep,
    query: str = Query(..., min_length=1),
    search_type: str = Query("all"),
    limit: int = Query(20, le=100)
):
    """
    Global search across multiple fields.
    search_type: "account_number", "phone", "transaction_id", "email", "name", "all"
    """
    try:
        results = {
            "users": [],
            "accounts": [],
            "transactions": [],
            "total": 0
        }

        # Search users
        if search_type in ["email", "name", "all"]:
            user_query = select(DBUser).where(
                or_(
                    DBUser.email.ilike(f"%{query}%"),
                    DBUser.full_name.ilike(f"%{query}%")
                )
            ).limit(limit)
            user_result = await db_session.execute(user_query)
            users = user_result.scalars().all()
            results["users"] = [{
                "id": u.id,
                "email": u.email,
                "full_name": u.full_name,
                "kyc_status": u.kyc_status,
                "is_active": u.is_active,
                "created_at": u.created_at.isoformat() if u.created_at else None
            } for u in users]

        # Search accounts
        if search_type in ["account_number", "all"]:
            account_query = select(DBAccount).where(
                DBAccount.account_number.ilike(f"%{query}%")
            ).limit(limit)
            account_result = await db_session.execute(account_query)
            accounts = account_result.scalars().all()
            results["accounts"] = [{
                "id": a.id,
                "account_number": a.account_number,
                "account_type": a.account_type,
                "owner_id": a.owner_id,
                "status": a.status,
                "created_at": a.created_at.isoformat() if a.created_at else None
            } for a in accounts]

        # Search transactions
        if search_type in ["transaction_id", "all"]:
            txn_id = query if query.isdigit() else None
            if txn_id:
                txn_query = select(Transaction).where(
                    Transaction.reference_number.ilike(f"%{query}%")
                ).limit(limit)
                txn_result = await db_session.execute(txn_query)
                transactions = txn_result.scalars().all()
                results["transactions"] = [{
                    "id": t.id,
                    "reference_number": t.reference_number,
                    "amount": float(t.amount),
                    "type": t.transaction_type,
                    "status": t.status,
                    "user_id": t.user_id,
                    "created_at": t.created_at.isoformat() if t.created_at else None
                } for t in transactions]

        results["total"] = len(results["users"]) + len(results["accounts"]) + len(results["transactions"])

        return {
            "success": True,
            "query": query,
            "search_type": search_type,
            "results": results
        }

    except Exception as e:
        logger.error(f"Global search error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ==================== BULK OPERATIONS ====================

@router.post("/bulk-email")
async def bulk_email_users(
    request: BulkEmailRequest,
    db_session: SessionDep,
    current_admin = Depends(require_permission("users:bulk_actions"))
):
    """
    Send bulk email to users based on KYC status.
    This would integrate with SESEmailService.
    """
    try:
        # Get users based on filter
        if request.kyc_status_filter == "pending":
            users_result = await db_session.execute(
                select(DBUser).where(DBUser.kyc_status == "pending")
            )
        elif request.kyc_status_filter == "rejected":
            users_result = await db_session.execute(
                select(DBUser).where(DBUser.kyc_status == "rejected")
            )
        else:
            users_result = await db_session.execute(select(DBUser))

        users = users_result.scalars().all()
        email_list = [u.email for u in users if u.email]

        # 1. Persist real in-app Notification rows so every recipient immediately sees the broadcast in /user/notifications
        from models import Notification as DBNotification
        notif_title = request.subject or "Important Notice from Finanza Bank"
        notif_msg = getattr(request, "custom_message", None) or f"{notif_title} ({request.email_template})"
        for u in users:
            db_session.add(
                DBNotification(
                    user_id=u.id,
                    title=notif_title,
                    message=notif_msg,
                    notification_type="admin_broadcast",
                    is_read=False,
                )
            )
        await db_session.commit()

        # 2. Dispatch outbound email when an email provider is configured
        email_sent = False
        if email_list:
            try:
                import email_utils
                await email_utils.send_email(
                    subject=notif_title,
                    recipients=email_list,
                    body=f"<p>{notif_msg}</p>",
                    subtype="html",
                )
                email_sent = True
            except Exception:
                email_sent = False

        return {
            "success": True,
            "message": f"Bulk broadcast delivered to {len(users)} users (in-app notifications posted" + (", emails sent)" if email_sent else ")"),
            "recipient_count": len(email_list),
            "notifications_created": len(users),
            "email_dispatched": email_sent,
            "kyc_status_filter": request.kyc_status_filter,
            "email_template": request.email_template,
            "subject": request.subject,
            "status": "sent" if email_sent else "delivered_in_app",
        }

    except Exception as e:
        logger.error(f"Bulk email error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ==================== ACTIVITY FEED EVENTS ====================

@router.get("/activity-feed")
async def get_activity_feed(
    db_session: SessionDep,
    limit: int = Query(20, le=100),
    hours_back: int = Query(24, le=720)
):
    """
    Get recent activity for real-time feed.
    Shows: logins, transactions, KYC updates, holds, suspicious activity.
    """
    try:
        from datetime import timedelta
        
        time_filter = datetime.utcnow() - timedelta(hours=hours_back)

        # Recent transactions
        recent_txns = await db_session.execute(
            select(Transaction)
            .where(Transaction.created_at >= time_filter)
            .order_by(Transaction.created_at.desc())
            .limit(limit)
        )
        transactions = recent_txns.scalars().all()

        # Recent KYC updates
        recent_kyc = await db_session.execute(
            select(KYCSubmission)
            .where(KYCSubmission.submitted_at >= time_filter)
            .order_by(KYCSubmission.submitted_at.desc())
            .limit(limit)
        )
        kyc_updates = recent_kyc.scalars().all()

        # Recent holds
        recent_holds = await db_session.execute(
            select(AccountHold)
            .where(AccountHold.created_at >= time_filter)
            .order_by(AccountHold.created_at.desc())
            .limit(limit)
        )
        holds = recent_holds.scalars().all()

        # Compile feed
        feed_items = []

        for txn in transactions:
            feed_items.append({
                "type": "transaction",
                "timestamp": txn.created_at.isoformat() if txn.created_at else None,
                "user_id": txn.user_id,
                "amount": float(txn.amount),
                "status": txn.status,
                "description": f"{txn.transaction_type}: {txn.description or 'No description'}"
            })

        for kyc in kyc_updates:
            feed_items.append({
                "type": "kyc_update",
                "timestamp": kyc.submitted_at.isoformat() if kyc.submitted_at else None,
                "user_id": kyc.user_id,
                "status": kyc.status,
                "description": f"KYC {kyc.status}"
            })

        for hold in holds:
            feed_items.append({
                "type": "hold",
                "timestamp": hold.created_at.isoformat() if hold.created_at else None,
                "account_id": hold.account_id,
                "amount": None,
                "description": f"Hold on account #{hold.account_id}: {hold.reason}",
                "reason": hold.reason
            })

        # Sort by timestamp
        feed_items.sort(key=lambda x: x["timestamp"] or "", reverse=True)

        return {
            "success": True,
            "feed_items": feed_items[:limit],
            "total_items": len(feed_items),
            "time_range_hours": hours_back
        }

    except Exception as e:
        logger.error(f"Activity feed error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ==================== KYC APPROVAL/REJECTION ====================

@router.post("/kyc/{user_id}/approve")
async def approve_kyc(
    user_id: int,
    request: ApproveKYCRequest,
    db_session: SessionDep,
    current_admin = Depends(require_permission("kyc:approve"))
):
    """
    Approve a user's KYC submission.
    Updates status to VERIFIED and sends notification.
    """
    from admin_service import admin_service
    try:
        result = await admin_service.approve_kyc(db_session, user_id, notes=f"Approved by admin {request.approved_by}")
        try:
            db_session.add(DBNotification(
                user_id=user_id,
                title="KYC Verification Approved",
                message="Your identity verification (KYC) has been approved. Full banking features are now unlocked.",
                notification_type="kyc",
                is_read=False,
            ))
            await db_session.commit()
        except Exception:
            await db_session.rollback()
        return {
            "success": True,
            "message": "KYC approved successfully",
            "user_id": result.get("user_id", user_id),
            "status": "VERIFIED",
            "data": result
        }
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"KYC approval error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/kyc/{user_id}/reject")
async def reject_kyc(
    user_id: int,
    request: RejectKYCRequest,
    db_session: SessionDep,
    current_admin = Depends(require_permission("kyc:reject"))
):
    """
    Reject a user's KYC submission.
    Updates status to REJECTED with reason and sends notification.
    """
    from admin_service import admin_service
    try:
        result = await admin_service.reject_kyc(db_session, user_id, reason=request.rejection_reason)
        try:
            db_session.add(DBNotification(
                user_id=user_id,
                title="KYC Verification Rejected",
                message=f"Your identity verification (KYC) requires attention. Reason: {request.rejection_reason}",
                notification_type="kyc",
                is_read=False,
            ))
            await db_session.commit()
        except Exception:
            await db_session.rollback()
        return {
            "success": True,
            "message": "KYC rejected successfully",
            "user_id": result.get("user_id", user_id),
            "status": "REJECTED",
            "rejection_reason": request.rejection_reason,
            "data": result
        }
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"KYC rejection error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ==================== HOLD CREATION ====================

@router.post("/holds/create")
async def create_hold(
    request: CreateHoldRequest,
    db_session: SessionDep,
    current_admin = Depends(require_permission("users:freeze"))
):
    """
    Create a new account hold for a user.
    Freezes all user accounts and creates audit trail.
    """
    try:
        from datetime import timedelta
        import time

        user_result = await db_session.execute(
            select(DBUser).where(DBUser.id == request.user_id)
        )
        user = user_result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        accounts_result = await db_session.execute(
            select(DBAccount).where(DBAccount.owner_id == request.user_id, DBAccount.status != "closed")
        )
        accounts = accounts_result.scalars().all()
        if not accounts:
            new_acc = DBAccount(
                owner_id=request.user_id,
                account_number=user.account_number or f"ACC{request.user_id}_{int(time.time())}",
                account_type="checking",
                balance=0.0,
                currency="USD",
                status="frozen"
            )
            db_session.add(new_acc)
            await db_session.flush()
            accounts = [new_acc]

        hold_ids = []
        release_date = datetime.utcnow() + timedelta(days=request.duration_days)
        formatted_reason = f"[{request.hold_type}] {request.reason}"

        user.is_frozen = True
        db_session.add(user)

        for account in accounts:
            account.status = "frozen"
            db_session.add(account)

            hold = AccountHold(
                account_id=account.id,
                reason=formatted_reason,
                created_at=datetime.utcnow()
            )
            db_session.add(hold)
            await db_session.flush()
            hold_ids.append(hold.id)

        admin_id_val = current_admin.id if current_admin else (request.created_by or 1)
        audit_entry = AuditLog(
            admin_id=admin_id_val,
            user_id=request.user_id,
            account_id=accounts[0].id if accounts else None,
            action_type="HOLD_CREATE",
            reason=request.hold_type,
            details=f"Hold created: {formatted_reason} for {request.duration_days} days",
            status="success",
            created_at=datetime.utcnow()
        )
        db_session.add(audit_entry)

        # Notify user about the account hold
        try:
            db_session.add(DBNotification(
                user_id=request.user_id,
                title="Account Hold Placed",
                message=f"A {request.hold_type} hold has been placed on your account ({request.duration_days} days). Reason: {request.reason}",
                notification_type="alert",
                is_read=False,
            ))
        except Exception:
            pass

        await db_session.commit()

        logger.info(f"Hold created for user {request.user_id} by admin {admin_id_val}")

        return {
            "success": True,
            "message": "Hold created successfully",
            "user_id": request.user_id,
            "hold_ids": hold_ids,
            "hold_type": request.hold_type,
            "release_date": release_date.isoformat()
        }

    except HTTPException:
        raise
    except Exception as e:
        await db_session.rollback()
        logger.error(f"Hold creation error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ==================== AUDIT LOG ENDPOINT ====================

@router.post("/audit/log")
async def log_audit_action(
    request: AuditLogRequest,
    db_session: SessionDep,
    current_admin = Depends(get_current_admin_user)
):
    """
    Create an audit log entry for compliance tracking.
    Called automatically by all admin actions.
    """
    try:
        target_uid = request.target_user_id or (current_admin.id if current_admin else 1)
        audit_entry = AuditLog(
            admin_id=current_admin.id if current_admin else 1,
            user_id=target_uid,
            action_type=request.action,
            reason=request.action,
            details=request.details,
            status="success",
            created_at=datetime.utcnow()
        )
        db_session.add(audit_entry)
        await db_session.commit()

        return {
            "success": True,
            "message": "Audit logged successfully",
            "id": audit_entry.id,
            "action": request.action,
            "timestamp": audit_entry.created_at.isoformat() if audit_entry.created_at else datetime.utcnow().isoformat()
        }

    except Exception as e:
        logger.error(f"Audit log error: {e}")
        return {
            "success": False,
            "message": str(e)
        }
