# routers/lending_api.py
# Lending and loan servicing API endpoints - payments, modifications, collections

import math
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from audit_service import AuditService
from deps import get_current_admin_user, get_current_user, get_sync_db as get_db
from lending_servicing_service import (
    CollectionsService,
    ForbearanceService,
    LoanModificationService,
    LoanServicingService,
    PrepaymentService,
)
from models import Loan, User


# Pydantic models (actor fields kept optional for backwards-compatible JSON bodies,
# but ignored on the server in favor of the authenticated user/admin ID).
class PaymentRequest(BaseModel):
    payment_amount: float
    payment_date: Optional[datetime] = None


class ModificationRequest(BaseModel):
    modification_type: str  # rate_reduction, term_extension, forbearance, deferment
    reason: str
    requested_by: Optional[int] = None


class ModificationApprovalRequest(BaseModel):
    approved_by: Optional[int] = None


class CollectionEscalationRequest(BaseModel):
    reason: str


class CollectionContactRequest(BaseModel):
    contact_method: str  # phone, letter, email, in_person
    contact_result: str  # contacted, no_answer, wrong_number, ceased
    notes: Optional[str] = None


class PrepaymentRequest(BaseModel):
    prepayment_amount: float
    prepayment_type: str  # extra_payment, lump_sum, payoff
    applied_by: Optional[int] = None


class ForbearanceRequest(BaseModel):
    forbearance_type: str  # forbearance, deferment, income_driven
    duration_months: int
    reason: str
    approved_by: Optional[int] = None


router = APIRouter(
    prefix="/api/v1/loans",
    tags=["lending"],
    responses={404: {"description": "Not found"}},
    dependencies=[Depends(get_current_user)],
)


def _assert_loan_access(db: Session, loan_id: int, current_user: User) -> Loan:
    """Verify the loan exists and belongs to `current_user` (or user is admin)."""
    loan = db.query(Loan).filter(Loan.id == loan_id).first()
    if not loan:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Loan not found")
    if loan.user_id != current_user.id and not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to access this loan")
    return loan


def _require_positive_amount(val: float, field: str = "amount") -> float:
    if not math.isfinite(val) or val <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{field} must be a finite positive number")
    return val


async def _audit_loan_action(db: Session, action: str, loan_id: int, user_id: int, details: dict) -> None:
    await AuditService.log_action(
        db=db,
        action=action,
        entity_type="loan",
        entity_id=loan_id,
        user_id=user_id,
        new_value=details,
    )


# ==================== PAYMENTS ====================

@router.post("/{loan_id}/payment")
async def apply_payment(
    loan_id: int,
    request: PaymentRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Apply payment to loan (borrower or admin only)."""
    _assert_loan_access(db, loan_id, current_user)
    _require_positive_amount(request.payment_amount, "payment_amount")
    try:
        result = await LoanServicingService.apply_payment(
            db=db,
            loan_id=loan_id,
            payment_amount=request.payment_amount,
            payment_date=request.payment_date,
        )
        if result.get("success"):
            await _audit_loan_action(
                db,
                "loan_payment",
                loan_id,
                current_user.id,
                {
                    "loan_id": loan_id,
                    "amount": request.payment_amount,
                    "principal": result.get("principal_portion"),
                    "interest": result.get("interest_portion"),
                },
            )
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _serialize_schedule_rows(schedule) -> list:
    rows = []
    for idx, p in enumerate(schedule, start=1):
        principal = float(getattr(p, "principal_amount", None) or getattr(p, "principal_payment", 0.0) or 0.0)
        interest = float(getattr(p, "interest_amount", None) or getattr(p, "interest_payment", 0.0) or 0.0)
        total = float(getattr(p, "scheduled_amount", None) or getattr(p, "total_payment", 0.0) or (principal + interest))
        paid = float(getattr(p, "paid_amount", 0.0) or 0.0)
        rows.append(
            {
                "installment_number": getattr(p, "payment_number", idx),
                "payment_number": getattr(p, "payment_number", idx),
                "scheduled_date": p.scheduled_date.isoformat() if p.scheduled_date else None,
                "scheduled_amount": total,
                "principal_amount": principal,
                "principal": principal,
                "interest_amount": interest,
                "interest": interest,
                "total": total,
                "paid_amount": paid,
                "payment_status": p.payment_status,
                "status": p.payment_status,
                "remaining_balance": float(getattr(p, "principal_balance", 0.0) or 0.0),
                "paid_date": p.paid_date.isoformat() if p.paid_date else None,
                "days_late": getattr(p, "days_late", 0),
            }
        )
    return rows


@router.get("/{loan_id}/payment-schedule")
@router.get("/{loan_id}/schedule")
async def get_payment_schedule(
    loan_id: int,
    limit: int = Query(60, ge=1, le=360),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Get loan payment schedule (borrower or admin only)."""
    _assert_loan_access(db, loan_id, current_user)
    try:
        from models import LoanPaymentSchedule

        schedule = (
            db.query(LoanPaymentSchedule)
            .filter(LoanPaymentSchedule.loan_id == loan_id)
            .order_by(LoanPaymentSchedule.scheduled_date)
            .limit(limit)
            .all()
        )
        rows = _serialize_schedule_rows(schedule)
        return {
            "success": True,
            "loan_id": loan_id,
            "payment_count": len(rows),
            "payments": rows,
            "data": rows,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{loan_id}/payment-history")
async def get_payment_history(
    loan_id: int,
    limit: int = Query(100, ge=1, le=500),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Get payment history for loan (borrower or admin only)."""
    _assert_loan_access(db, loan_id, current_user)
    try:
        from models import LoanPayment

        payments = (
            db.query(LoanPayment)
            .filter(LoanPayment.loan_id == loan_id, LoanPayment.status.in_(["paid", "completed"]))
            .order_by(LoanPayment.payment_date.desc())
            .limit(limit)
            .all()
        )
        return {
            "success": True,
            "loan_id": loan_id,
            "payment_count": len(payments),
            "payments": [
                {
                    "payment_date": p.payment_date.isoformat() if p.payment_date else None,
                    "principal": float(getattr(p, "principal_payment", None) or p.amount or 0.0),
                    "interest": float(getattr(p, "interest_payment", 0.0) or 0.0),
                    "total": float(getattr(p, "total_payment", None) or p.amount or 0.0),
                    "balance_after": float(getattr(p, "balance_after", 0.0) or 0.0),
                    "status": p.status,
                }
                for p in payments
            ],
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== INTEREST & DELINQUENCY ====================

@router.get("/{loan_id}/interest")
async def calculate_interest(
    loan_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Calculate accrued interest on loan (borrower or admin only)."""
    _assert_loan_access(db, loan_id, current_user)
    try:
        return await LoanServicingService.calculate_interest(db, loan_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{loan_id}/delinquency")
async def get_delinquency_status(
    loan_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Check delinquency status of loan (borrower or admin only)."""
    _assert_loan_access(db, loan_id, current_user)
    try:
        return await LoanServicingService.check_delinquency(db, loan_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== MODIFICATIONS ====================

@router.post("/{loan_id}/modification")
async def request_modification(
    loan_id: int,
    request: ModificationRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Request loan modification (borrower or admin only)."""
    _assert_loan_access(db, loan_id, current_user)
    try:
        result = await LoanModificationService.request_modification(
            db=db,
            loan_id=loan_id,
            modification_type=request.modification_type,
            reason=request.reason,
            requested_by=current_user.id,
        )
        if result.get("success"):
            await _audit_loan_action(
                db,
                "modification_requested",
                loan_id,
                current_user.id,
                {"loan_id": loan_id, "type": request.modification_type, "reason": request.reason},
            )
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{loan_id}/modification/{modification_id}/approve")
async def approve_modification(
    loan_id: int,
    modification_id: int,
    request: ModificationApprovalRequest,
    current_admin: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
) -> dict:
    """Approve loan modification (admin only)."""
    _assert_loan_access(db, loan_id, current_admin)
    try:
        result = await LoanModificationService.approve_modification(
            db=db,
            modification_id=modification_id,
            approved_by=current_admin.id,
        )
        if result.get("success"):
            await _audit_loan_action(
                db,
                "modification_approved",
                loan_id,
                current_admin.id,
                {
                    "loan_id": loan_id,
                    "modification_id": modification_id,
                    "new_rate": result.get("new_rate"),
                    "new_term": result.get("new_term"),
                },
            )
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{loan_id}/modification/{modification_id}")
async def get_modification_status(
    loan_id: int,
    modification_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Get modification status (borrower or admin only)."""
    _assert_loan_access(db, loan_id, current_user)
    try:
        from models import LoanModification

        modification = (
            db.query(LoanModification)
            .filter(LoanModification.id == modification_id, LoanModification.loan_id == loan_id)
            .first()
        )
        if not modification:
            return {"success": False, "error": "Modification not found"}
        return {
            "success": True,
            "modification_id": modification_id,
            "loan_id": loan_id,
            "type": modification.modification_type,
            "reason": getattr(modification, "reason", None),
            "effective_date": (
                modification.effective_date.isoformat()
                if getattr(modification, "effective_date", None)
                else None
            ),
            "approved_at": modification.approved_at.isoformat() if modification.approved_at else None,
            "status": getattr(modification, "status", None) or ("approved" if modification.approved_at else "pending"),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== COLLECTIONS ====================

@router.post("/{loan_id}/collections/escalate")
async def escalate_to_collections(
    loan_id: int,
    request: CollectionEscalationRequest,
    current_admin: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
) -> dict:
    """Move loan to collections (admin only)."""
    _assert_loan_access(db, loan_id, current_admin)
    try:
        result = await CollectionsService.escalate_to_collections(
            db=db,
            loan_id=loan_id,
            reason=request.reason,
        )
        if result.get("success"):
            await _audit_loan_action(
                db,
                "escalated_to_collections",
                loan_id,
                current_admin.id,
                {"loan_id": loan_id, "reason": request.reason},
            )
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{loan_id}/collections")
async def get_collections_status(
    loan_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Get collections status for loan (borrower or admin only)."""
    _assert_loan_access(db, loan_id, current_user)
    try:
        from models import LoanCollection

        collection = db.query(LoanCollection).filter(LoanCollection.loan_id == loan_id).first()
        if not collection:
            return {"success": True, "status": "not_in_collections"}
        last_attempt = getattr(collection, "last_collection_attempt", None) or getattr(collection, "collection_date", None)
        agency_date = getattr(collection, "agency_assignment_date", None)
        return {
            "success": True,
            "loan_id": loan_id,
            "collection_status": getattr(collection, "collection_status", None) or getattr(collection, "status", None),
            "days_past_due": getattr(collection, "days_past_due", 0),
            "principal_past_due": float(getattr(collection, "principal_past_due", 0.0) or 0.0),
            "interest_past_due": float(getattr(collection, "interest_past_due", 0.0) or 0.0),
            "fees_past_due": float(getattr(collection, "fees_past_due", 0.0) or 0.0),
            "collection_attempts": getattr(collection, "collection_attempts", 0),
            "last_collection_attempt": last_attempt.isoformat() if last_attempt else None,
            "assigned_to_agency": getattr(collection, "assigned_to_collection_agency", False),
            "agency_assignment_date": agency_date.isoformat() if agency_date else None,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{loan_id}/collections/contact")
async def log_collection_contact(
    loan_id: int,
    request: CollectionContactRequest,
    current_admin: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
) -> dict:
    """Log collection contact attempt (admin only)."""
    _assert_loan_access(db, loan_id, current_admin)
    try:
        from models import LoanCollection

        collection = db.query(LoanCollection).filter(LoanCollection.loan_id == loan_id).first()
        if not collection:
            return {"success": False, "error": "Loan not in collections"}
        result = await CollectionsService.log_collection_attempt(
            db=db,
            collection_id=collection.id,
            contact_method=request.contact_method,
            contact_result=request.contact_result,
            notes=request.notes,
        )
        if result.get("success"):
            await _audit_loan_action(
                db,
                "collection_contact_logged",
                loan_id,
                current_admin.id,
                {"loan_id": loan_id, "method": request.contact_method, "result": request.contact_result},
            )
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== PREPAYMENT ====================

@router.post("/{loan_id}/prepayment")
async def process_prepayment(
    loan_id: int,
    request: PrepaymentRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Process prepayment on loan (borrower or admin only)."""
    _assert_loan_access(db, loan_id, current_user)
    _require_positive_amount(request.prepayment_amount, "prepayment_amount")
    try:
        result = await PrepaymentService.accept_prepayment(
            db=db,
            loan_id=loan_id,
            prepayment_amount=request.prepayment_amount,
            prepayment_type=request.prepayment_type,
            applied_by=current_user.id,
        )
        if result.get("success"):
            await _audit_loan_action(
                db,
                "prepayment_applied",
                loan_id,
                current_user.id,
                {
                    "loan_id": loan_id,
                    "amount": request.prepayment_amount,
                    "interest_saved": result.get("interest_saved"),
                },
            )
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== FORBEARANCE ====================

@router.post("/{loan_id}/forbearance")
async def request_forbearance(
    loan_id: int,
    request: ForbearanceRequest,
    current_admin: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
) -> dict:
    """Approve/apply forbearance/deferment on loan (admin only)."""
    _assert_loan_access(db, loan_id, current_admin)
    if request.duration_months <= 0 or request.duration_months > 36:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="duration_months must be between 1 and 36")
    try:
        result = await ForbearanceService.request_forbearance(
            db=db,
            loan_id=loan_id,
            forbearance_type=request.forbearance_type,
            duration_months=request.duration_months,
            reason=request.reason,
            approved_by=current_admin.id,
        )
        if result.get("success"):
            await _audit_loan_action(
                db,
                "forbearance_approved",
                loan_id,
                current_admin.id,
                {
                    "loan_id": loan_id,
                    "type": request.forbearance_type,
                    "duration_months": request.duration_months,
                },
            )
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{loan_id}/forbearance")
async def get_forbearance_status(
    loan_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Get forbearance status (borrower or admin only)."""
    _assert_loan_access(db, loan_id, current_user)
    try:
        from models import Forbearance

        forbearance = (
            db.query(Forbearance)
            .filter(Forbearance.loan_id == loan_id)
            .order_by(Forbearance.start_date.desc())
            .first()
        )
        if not forbearance:
            return {"success": True, "status": "no_forbearance"}
        resume_dt = getattr(forbearance, "payment_resume_date", None)
        end_dt = getattr(forbearance, "end_date", None)
        active = bool(end_dt and datetime.utcnow() < end_dt) if getattr(forbearance, "status", None) != "ended" else False
        return {
            "success": True,
            "loan_id": loan_id,
            "forbearance_type": forbearance.forbearance_type,
            "start_date": forbearance.start_date.isoformat() if forbearance.start_date else None,
            "end_date": end_dt.isoformat() if end_dt else None,
            "payment_resume_date": resume_dt.isoformat() if resume_dt else None,
            "reason": getattr(forbearance, "reason", None),
            "status": "active" if active else (getattr(forbearance, "status", None) or "ended"),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== CHARGE-OFF ====================

@router.post("/{loan_id}/charge-off")
async def charge_off_loan(
    loan_id: int,
    principal_amount: float = Query(...),
    interest_amount: float = Query(...),
    current_admin: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
) -> dict:
    """Charge off a loan (admin only)."""
    _assert_loan_access(db, loan_id, current_admin)
    if not (math.isfinite(principal_amount) and principal_amount >= 0 and math.isfinite(interest_amount) and interest_amount >= 0):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid charge-off amounts")
    if principal_amount == 0 and interest_amount == 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Charge-off amount must be positive")
    try:
        result = await CollectionsService.charge_off_loan(
            db=db,
            loan_id=loan_id,
            principal_amount=principal_amount,
            interest_amount=interest_amount,
        )
        if result.get("success"):
            await _audit_loan_action(
                db,
                "loan_charged_off",
                loan_id,
                current_admin.id,
                {"loan_id": loan_id, "principal": principal_amount, "interest": interest_amount},
            )
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== HEALTH ====================

@router.get("/health")
async def health() -> dict:
    """Health check for lending API"""
    return {"status": "healthy", "service": "lending_api"}
