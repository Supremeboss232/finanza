"""
Payment API Endpoints - /api/v1/payments/*
ACH, Wire, RTP, FedNow transfer APIs
"""

from datetime import datetime
from decimal import Decimal, InvalidOperation
import math
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from audit_service import AuditService
from deps import get_current_active_user, get_current_user, get_sync_db
from idempotency_helper import check_idempotency, save_idempotency
from models import Account, Settlement, Transaction, User
from payment_rail_service import ACHService, PaymentRail, PaymentRailService

router = APIRouter(prefix="/api/v1/payments", tags=["payments"])


class ACHTransferRequest(BaseModel):
    receiving_account: str
    receiving_routing: str
    amount: float
    description: Optional[str] = None


class WireTransferRequest(BaseModel):
    receiving_bank: str
    receiving_routing: str
    receiving_account: str
    amount: float
    swift_code: Optional[str] = None


class PaymentStatusResponse(BaseModel):
    transaction_id: int
    rail_type: str
    status: str
    settlement_date: Optional[str] = None
    settlement_time: Optional[str] = None


class PaymentResponseModel(BaseModel):
    success: bool
    transaction_id: int


def _parse_positive_amount(raw_amount: float) -> Decimal:
    if not math.isfinite(raw_amount) or raw_amount <= 0:
        raise HTTPException(status_code=400, detail="Transfer amount must be a finite positive number")
    try:
        dec = Decimal(str(raw_amount)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid transfer amount")
    if dec <= Decimal("0.00"):
        raise HTTPException(status_code=400, detail="Transfer amount must be greater than zero")
    return dec


async def _execute_rail_transfer(
    *,
    db: Session,
    current_user: User,
    rail: PaymentRail,
    tx_type: str,
    ref_prefix: str,
    amount_raw: float,
    fee_dec: Decimal,
    description: str,
    audit_reason: str,
    idempotency_key: Optional[str],
    x_step_up_token: Optional[str],
    payload_fingerprint: str,
    route_kwargs: dict,
) -> dict:
    if not getattr(current_user, "is_admin", False):
        if not bool(getattr(current_user, "is_verified", False)):
            raise HTTPException(status_code=403, detail="Email verification is required before initiating external payments")
        kyc = (getattr(current_user, "kyc_status", "") or "").lower()
        if kyc != "approved":
            raise HTTPException(status_code=403, detail="KYC approval is required before initiating external payments")

    amount_dec = _parse_positive_amount(amount_raw)
    from jurisdiction_policy import enforce_jurisdiction_policy
    from transfer_auth import enforce_transfer_step_up
    j_profile = await enforce_jurisdiction_policy(
        db,
        current_user,
        rail=rail.value.lower(),
        amount_usd=amount_dec,
        is_admin_override=bool(getattr(current_user, "is_admin", False)),
    )
    await enforce_transfer_step_up(
        db,
        current_user,
        amount_dec=amount_dec,
        sca_threshold=j_profile.sca_step_up_threshold_usd,
        x_step_up_token=x_step_up_token,
        country_code=j_profile.country_code,
    )
    total_debit = (amount_dec + fee_dec).quantize(Decimal("0.01"))

    store_key, cached = check_idempotency(tx_type, current_user.id, idempotency_key, payload_fingerprint)
    if cached is not None:
        return cached

    try:
        sender_account = (
            db.query(Account)
            .filter(Account.owner_id == current_user.id)
            .order_by(Account.id.asc())
            .with_for_update()
            .first()
        )
        if not sender_account:
            raise HTTPException(status_code=400, detail="User has no accounts")
        if (getattr(sender_account, "status", "active") or "active").lower() in ("frozen", "suspended", "closed", "locked"):
            raise HTTPException(status_code=403, detail=f"Account {sender_account.account_number} is {sender_account.status}")

        current_bal = Decimal(str(sender_account.balance or 0)).quantize(Decimal("0.01"))
        if current_bal < total_debit:
            raise HTTPException(
                status_code=400,
                detail="Insufficient funds for wire + fee" if fee_dec > 0 else "Insufficient funds",
            )
        sender_account.balance = (current_bal - total_debit).quantize(Decimal("0.01"))
        db.add(sender_account)

        ref_num = f"{ref_prefix}-{uuid.uuid4().hex[:10].upper()}"
        transaction = Transaction(
            user_id=current_user.id,
            account_id=sender_account.id,
            amount=float(amount_dec),
            transaction_type=tx_type,
            description=description,
            reference_number=ref_num,
            status="pending",
            direction="debit",
        )
        db.add(transaction)
        db.flush()

        from ledger_service import LedgerService
        LedgerService.record_external_rail_debit_sync(
            db,
            user_id=current_user.id,
            transaction_id=transaction.id,
            amount=total_debit,
            description=description,
            reference_number=ref_num,
        )

        result = await PaymentRailService.route_transaction(db, transaction.id, rail, **route_kwargs)
        if not result.get("success"):
            err_msg = result.get("error") or f"Failed to route {rail.value} transfer"
            raise HTTPException(
                status_code=400 if "routing" in err_msg.lower() else 502,
                detail=err_msg,
            )
        await AuditService.log_transaction_action(
            db,
            "create",
            transaction.id,
            new_status="pending",
            amount=float(amount_dec),
            user_id=current_user.id,
            reason=audit_reason,
        )
        db.commit()
        resp = {"success": result["success"], "transaction_id": transaction.id}
        save_idempotency(store_key, payload_fingerprint, resp)
        return resp
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


def _get_rail_status(db: Session, current_user: User, transaction_id: int, rail_type: str) -> dict:
    tx = db.query(Transaction).filter(Transaction.id == transaction_id).first()
    if not tx:
        raise HTTPException(status_code=404, detail="Transaction not found")
    if (
        not getattr(current_user, "is_admin", False)
        and tx.user_id != current_user.id
        and getattr(tx, "recipient_user_id", None) != current_user.id
    ):
        raise HTTPException(status_code=403, detail="Not authorized to view this transaction")
    settlement = db.query(Settlement).filter(
        Settlement.transaction_id == transaction_id,
        Settlement.rail_type == rail_type,
    ).first()
    if not settlement:
        raise HTTPException(status_code=404, detail=f"{rail_type} transfer not found")
    out = {
        "transaction_id": transaction_id,
        "rail_type": rail_type,
        "status": settlement.status,
    }
    if rail_type == "ACH":
        out["settlement_date"] = settlement.settlement_date.isoformat() if settlement.settlement_date else None
    else:
        out["settlement_time"] = settlement.settlement_time.isoformat() if settlement.settlement_time else None
    return out


# ==================== ACH ENDPOINTS ====================

@router.post("/ach", response_model=PaymentResponseModel)
async def submit_ach_transfer(
    request: ACHTransferRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    x_step_up_token: Optional[str] = Header(None, alias="X-Step-Up-Token"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_sync_db),
):
    """Submit ACH transfer request."""
    return await _execute_rail_transfer(
        db=db,
        current_user=current_user,
        rail=PaymentRail.ACH,
        tx_type="ach",
        ref_prefix="ACH",
        amount_raw=request.amount,
        fee_dec=Decimal("0.00"),
        description=request.description or "ACH Transfer",
        audit_reason="ACH transfer submitted",
        idempotency_key=idempotency_key,
        x_step_up_token=x_step_up_token,
        payload_fingerprint=f"ach:{request.receiving_account}:{request.receiving_routing}:{request.amount}",
        route_kwargs={
            "receiving_account": request.receiving_account,
            "receiving_routing": request.receiving_routing,
        },
    )


@router.get("/ach/{transaction_id}")
async def get_ach_status(
    transaction_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_sync_db),
):
    """Get ACH transfer status."""
    return _get_rail_status(db, current_user, transaction_id, "ACH")


@router.post("/ach/batch")
async def create_ach_batch(
    effective_date: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_sync_db),
):
    """Create ACH batch for submission (admin endpoint)."""
    try:
        from datetime import datetime as dt

        if not current_user.is_admin:
            raise HTTPException(status_code=403, detail="Admin only")
        effective = dt.fromisoformat(effective_date).date()
        result = await ACHService.batch_transactions(db, effective)
        await AuditService.log_action(
            db, "batch_ach", "ach_file", 0, user_id=current_user.id, new_value=result
        )
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== WIRE ENDPOINTS ====================

@router.post("/wire", response_model=PaymentResponseModel)
async def submit_wire_transfer(
    request: WireTransferRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    x_step_up_token: Optional[str] = Header(None, alias="X-Step-Up-Token"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_sync_db),
):
    """Submit wire transfer request."""
    return await _execute_rail_transfer(
        db=db,
        current_user=current_user,
        rail=PaymentRail.WIRE,
        tx_type="wire_transfer",
        ref_prefix="WIR",
        amount_raw=request.amount,
        fee_dec=Decimal("15.00"),
        description=f"Wire to {request.receiving_bank}",
        audit_reason=f"Wire transfer to {request.receiving_bank}",
        idempotency_key=idempotency_key,
        x_step_up_token=x_step_up_token,
        payload_fingerprint=f"wire:{request.receiving_bank}:{request.receiving_routing}:{request.receiving_account}:{request.amount}",
        route_kwargs={
            "receiving_bank": request.receiving_bank,
            "receiving_routing": request.receiving_routing,
            "receiving_account": request.receiving_account,
        },
    )


@router.get("/wire/{transaction_id}")
async def get_wire_status(
    transaction_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_sync_db),
):
    """Get wire transfer status."""
    return _get_rail_status(db, current_user, transaction_id, "Wire")


# ==================== RTP ENDPOINTS ====================

@router.post("/rtp", response_model=PaymentResponseModel)
async def submit_rtp_transfer(
    request: ACHTransferRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    x_step_up_token: Optional[str] = Header(None, alias="X-Step-Up-Token"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_sync_db),
):
    """Submit Real-Time Payment (RTP) transfer."""
    return await _execute_rail_transfer(
        db=db,
        current_user=current_user,
        rail=PaymentRail.RTP,
        tx_type="rtp",
        ref_prefix="RTP",
        amount_raw=request.amount,
        fee_dec=Decimal("0.00"),
        description=request.description or "RTP Transfer",
        audit_reason="RTP transfer submitted",
        idempotency_key=idempotency_key,
        x_step_up_token=x_step_up_token,
        payload_fingerprint=f"rtp:{request.receiving_account}:{request.receiving_routing}:{request.amount}",
        route_kwargs={},
    )


# ==================== FEDNOW ENDPOINTS ====================

@router.post("/fednow", response_model=PaymentResponseModel)
async def submit_fednow_transfer(
    request: ACHTransferRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    x_step_up_token: Optional[str] = Header(None, alias="X-Step-Up-Token"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_sync_db),
):
    """Submit FedNow instant payment."""
    return await _execute_rail_transfer(
        db=db,
        current_user=current_user,
        rail=PaymentRail.FEDNOW,
        tx_type="fednow",
        ref_prefix="FDN",
        amount_raw=request.amount,
        fee_dec=Decimal("0.00"),
        description=request.description or "FedNow Transfer",
        audit_reason="FedNow transfer submitted",
        idempotency_key=idempotency_key,
        x_step_up_token=x_step_up_token,
        payload_fingerprint=f"fednow:{request.receiving_account}:{request.receiving_routing}:{request.amount}",
        route_kwargs={},
    )
