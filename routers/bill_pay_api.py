"""
API endpoints for Bill Pay services (Admin & User compatible).
Uses AsyncSession and SQLAlchemy select().
"""

from fastapi import APIRouter, Depends, HTTPException, Query, Path, Body
from sqlalchemy import select, func
from datetime import datetime, timedelta
from typing import Optional
import logging

from deps import get_db, get_current_user
from models import Account, Payee, Biller, BillPayment, User as DBUser

router = APIRouter(prefix="/api/v1/bill-pay", tags=["Bill Pay"], dependencies=[Depends(get_current_user)])
log = logging.getLogger(__name__)


import math as _math


async def _resolve_owned_account(db, current_user: DBUser, acc_id: Optional[int]) -> Account:
    if acc_id is not None:
        acc = await db.get(Account, int(acc_id))
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found")
        if not getattr(current_user, "is_admin", False) and acc.owner_id != current_user.id:
            raise HTTPException(status_code=403, detail="Not authorized to use this account")
        return acc
    acc_res = await db.execute(
        select(Account).where(Account.owner_id == current_user.id).order_by(Account.id.asc()).limit(1)
    )
    acc = acc_res.scalars().first()
    if not acc:
        raise HTTPException(status_code=400, detail="No active bank account found for user")
    return acc


@router.post("/payees")
async def add_payee(
    payload: Optional[dict] = Body(default=None),
    account_id: Optional[int] = Query(None),
    payee_name: Optional[str] = Query(None),
    payee_type: Optional[str] = Query(None),
    account_number: Optional[str] = Query(None),
    routing_number: Optional[str] = Query(None),
    address: Optional[str] = Query(None),
    phone: Optional[str] = Query(None),
    current_user: DBUser = Depends(get_current_user),
    db=Depends(get_db),
):
    """Add a new payee scoped to an account owned by current_user (or admin)."""
    try:
        data = payload or {}
        p_name = payee_name or data.get("payee_name")
        p_type = payee_type or data.get("category") or data.get("payee_type") or "Other"
        acc_num = account_number or data.get("account_number") or "00000000"
        rout_num = routing_number or data.get("routing_number")
        acc_id = account_id or data.get("account_id")
        if not p_name:
            raise HTTPException(status_code=400, detail="Payee name is required")
        acc = await _resolve_owned_account(db, current_user, int(acc_id) if acc_id else None)
        payee = Payee(
            account_id=acc.id,
            payee_name=p_name,
            payee_type=p_type,
            account_number=acc_num,
            routing_number=rout_num,
            address=address or data.get("address"),
            phone=phone or data.get("phone"),
            status="active",
            created_by=current_user.id,
            created_at=datetime.utcnow(),
        )
        db.add(payee)
        await db.commit()
        await db.refresh(payee)
        return {
            "success": True,
            "payee_id": str(payee.id),
            "id": str(payee.id),
            "payee_name": payee.payee_name,
            "account_number": payee.account_number,
            "routing_number": payee.routing_number,
            "category": payee.payee_type,
            "status": "active",
            "created_at": payee.created_at.isoformat() if payee.created_at else None,
        }
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        log.error(f"Error adding payee: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/payees")
async def list_payees(
    account_id: Optional[int] = Query(None),
    limit: int = Query(100, ge=1, le=500),
    skip: int = Query(0, ge=0),
    current_user: DBUser = Depends(get_current_user),
    db=Depends(get_db),
):
    """Get payees owned by current_user (or all payees for admins)."""
    try:
        query = select(Payee).join(Account, Payee.account_id == Account.id)
        count_query = select(func.count(Payee.id)).join(Account, Payee.account_id == Account.id)
        if not getattr(current_user, "is_admin", False):
            query = query.where(Account.owner_id == current_user.id)
            count_query = count_query.where(Account.owner_id == current_user.id)
        if account_id:
            if not getattr(current_user, "is_admin", False):
                await _resolve_owned_account(db, current_user, account_id)
            query = query.where(Payee.account_id == account_id)
            count_query = count_query.where(Payee.account_id == account_id)
        total = await db.scalar(count_query) or 0
        res = await db.execute(query.order_by(Payee.id.desc()).offset(skip).limit(limit))
        payees = res.scalars().all()
        data = [
            {
                "id": str(p.id),
                "payee_id": p.id,
                "payee_name": p.payee_name,
                "account_number": p.account_number,
                "routing_number": p.routing_number or "",
                "category": p.payee_type or "Utilities",
                "payee_type": p.payee_type or "Utilities",
                "active_users": 1,
                "status": p.status or "active",
                "is_active": (p.status or "active").lower() == "active",
            }
            for p in payees
        ]
        return {"success": True, "data": data, "payees": data, "total": total, "limit": limit, "skip": skip}
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error listing payees: {e}")
        return {"success": True, "data": [], "payees": [], "total": 0, "limit": limit, "skip": skip}


@router.delete("/payees/{payee_id}")
async def remove_payee(
    payee_id: int = Path(..., gt=0),
    current_user: DBUser = Depends(get_current_user),
    db=Depends(get_db),
):
    """Deactivate or remove a payee (owner or admin only)."""
    try:
        payee = await db.get(Payee, payee_id)
        if not payee:
            raise HTTPException(status_code=404, detail="Payee not found")
        acc = await db.get(Account, payee.account_id)
        if not getattr(current_user, "is_admin", False) and (not acc or acc.owner_id != current_user.id):
            raise HTTPException(status_code=403, detail="Not authorized to remove this payee")
        payee.status = "inactive"
        await db.commit()
        return {"success": True, "payee_id": payee_id, "message": "Payee deactivated successfully"}
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/billers")
async def get_supported_billers(
    biller_type: Optional[str] = None,
    db=Depends(get_db),
):
    """Get list of supported billers."""
    try:
        query = select(Biller)
        if biller_type:
            query = query.where(Biller.biller_type == biller_type)
        res = await db.execute(query.limit(100))
        billers = res.scalars().all()
        return {
            "success": True,
            "billers": [
                {
                    "id": b.id,
                    "name": getattr(b, "biller_name", getattr(b, "name", "Biller")),
                    "type": getattr(b, "biller_type", "utility"),
                }
                for b in billers
            ],
        }
    except Exception:
        return {"success": True, "billers": []}


@router.get("/billers/{biller_id}/delivery-estimate")
async def estimate_delivery_date(
    biller_id: int = Path(..., gt=0),
    payment_date: Optional[datetime] = Query(None),
):
    """Estimate delivery date for a payment to a biller."""
    base = payment_date or datetime.utcnow()
    return {"success": True, "biller_id": biller_id, "estimated_delivery": (base + timedelta(days=2)).isoformat()}


@router.post("/payments")
async def schedule_payment(
    payload: Optional[dict] = Body(default=None),
    account_id: Optional[int] = Query(None),
    payee_id: Optional[int] = Query(None),
    amount: Optional[float] = Query(None),
    payment_date: Optional[datetime] = Query(None),
    memo: Optional[str] = Query(None),
    current_user: DBUser = Depends(get_current_user),
    db=Depends(get_db),
):
    """Schedule a bill payment with strict ownership, finite positive amount, and balance verification."""
    if not getattr(current_user, "is_admin", False) and not bool(getattr(current_user, "is_verified", False)):
        raise HTTPException(status_code=403, detail="Email verification is required before scheduling bill payments")
    try:
        data = payload or {}
        raw_acc_id = account_id if account_id is not None else data.get("account_id")
        raw_payee_id = payee_id if payee_id is not None else data.get("payee_id")
        if raw_payee_id is None:
            raise HTTPException(status_code=400, detail="payee_id is required")

        try:
            amt = float(amount if amount is not None else data.get("amount", 0))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid payment amount")
        if not _math.isfinite(amt) or amt <= 0:
            raise HTTPException(status_code=400, detail="Payment amount must be a finite positive number")

        acc = await _resolve_owned_account(db, current_user, int(raw_acc_id) if raw_acc_id else None)
        payee = await db.get(Payee, int(raw_payee_id))
        if not payee:
            raise HTTPException(status_code=404, detail="Payee not found")
        if not getattr(current_user, "is_admin", False) and payee.account_id != acc.id:
            payee_acc = await db.get(Account, payee.account_id)
            if not payee_acc or payee_acc.owner_id != current_user.id:
                raise HTTPException(status_code=403, detail="Not authorized to pay this payee")

        if (getattr(acc, "status", "active") or "active").lower() in ("frozen", "suspended", "closed", "locked"):
            raise HTTPException(status_code=403, detail=f"Account {acc.account_number} is {acc.status}")
        if float(acc.balance or 0) < amt:
            raise HTTPException(status_code=400, detail="Insufficient funds to schedule bill payment")

        p_date = payment_date or datetime.utcnow()
        bp = BillPayment(
            account_id=acc.id,
            payee_id=payee.id,
            amount=round(amt, 2),
            payment_date=p_date,
            memo=memo or data.get("memo"),
            status="scheduled",
            created_by=current_user.id,
            created_at=datetime.utcnow(),
        )
        db.add(bp)
        await db.commit()
        await db.refresh(bp)
        return {"success": True, "payment_id": bp.id, "status": "scheduled"}
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/payments")
async def get_payment_history(
    account_id: Optional[int] = Query(None),
    limit: int = Query(100, ge=1, le=500),
    skip: int = Query(0, ge=0),
    current_user: DBUser = Depends(get_current_user),
    db=Depends(get_db),
):
    """Get bill payment history scoped to current_user (or all for admins)."""
    try:
        query = (
            select(BillPayment, Payee, Account, DBUser)
            .outerjoin(Payee, BillPayment.payee_id == Payee.id)
            .outerjoin(Account, BillPayment.account_id == Account.id)
            .outerjoin(DBUser, Account.owner_id == DBUser.id)
        )
        if not getattr(current_user, "is_admin", False):
            query = query.where(Account.owner_id == current_user.id)
        if account_id:
            if not getattr(current_user, "is_admin", False):
                await _resolve_owned_account(db, current_user, account_id)
            query = query.where(BillPayment.account_id == account_id)
        res = await db.execute(query.order_by(BillPayment.id.desc()).offset(skip).limit(limit))
        rows = res.all()
        data = []
        for bp, payee, acc, user in rows:
            sent_dt = bp.processed_at or bp.payment_date or bp.created_at or datetime.utcnow()
            data.append(
                {
                    "id": str(bp.id),
                    "payment_id": bp.id,
                    "user_email": user.email if user else "customer@finanza.com",
                    "payee_name": payee.payee_name if payee else f"Payee #{bp.payee_id}",
                    "amount": float(bp.amount or 0),
                    "sent_date": sent_dt.isoformat(),
                    "payment_date": sent_dt.isoformat(),
                    "delivered_date": (sent_dt + timedelta(days=1)).isoformat() if bp.status == "delivered" else None,
                    "status": bp.status or "processed",
                }
            )
        return {"success": True, "data": data, "payments": data, "total": len(data), "limit": limit, "skip": skip}
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error retrieving payment history: {e}")
        return {"success": True, "data": [], "payments": [], "total": 0, "limit": limit, "skip": skip}


@router.get("/payments/{payment_id}")
async def get_payment_details(
    payment_id: int = Path(..., gt=0),
    current_user: DBUser = Depends(get_current_user),
    db=Depends(get_db),
):
    """Get details of a specific payment (owner or admin only)."""
    payment = await db.get(BillPayment, payment_id)
    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")
    acc = await db.get(Account, payment.account_id)
    if not getattr(current_user, "is_admin", False) and (not acc or acc.owner_id != current_user.id):
        raise HTTPException(status_code=403, detail="Not authorized to view this payment")
    return {
        "success": True,
        "payment": {
            "payment_id": payment.id,
            "amount": float(payment.amount or 0),
            "status": payment.status,
            "payment_date": payment.payment_date.isoformat() if payment.payment_date else None,
            "memo": payment.memo,
            "created_at": payment.created_at.isoformat() if payment.created_at else None,
            "processed_at": payment.processed_at.isoformat() if payment.processed_at else None,
            "failure_reason": getattr(payment, "failure_reason", None),
        },
    }


async def execute_due_scheduled_payments(db) -> dict:
    """
    Scan and execute all due scheduled BillPayment records and recurring schedules.
    Debits the user's account, creates a completed Transaction & Notification,
    marks the BillPayment as 'processed', and schedules the next cycle if recurring.
    """
    from models import Transaction, Notification, PaymentSchedule
    import uuid

    now = datetime.utcnow()
    processed_count = 0
    failed_count = 0

    try:
        from decimal import Decimal
        res = await db.execute(
            select(BillPayment).where(
                BillPayment.status == "scheduled",
                BillPayment.payment_date <= now,
            ).with_for_update()
        )
        due_bills = res.scalars().all()

        for bp in due_bills:
            if bp.status != "scheduled":
                continue
            acc_res = await db.execute(
                select(Account).where(Account.id == bp.account_id).with_for_update()
            )
            acc = acc_res.scalar_one_or_none()
            payee = await db.get(Payee, bp.payee_id) if bp.payee_id else None
            payee_name = payee.payee_name if payee else f"Payee #{bp.payee_id}"
            amount_dec = Decimal(str(bp.amount or 0)).quantize(Decimal("0.01"))
            amount = float(amount_dec)

            if not acc or amount_dec <= Decimal("0.00"):
                bp.status = "failed"
                bp.failure_reason = "Invalid account or payment amount"
                failed_count += 1
                continue

            if (getattr(acc, "status", "active") or "active").lower() in ("frozen", "suspended", "closed", "locked"):
                bp.status = "failed"
                bp.failure_reason = f"Account is {acc.status}"
                failed_count += 1
                continue

            current_bal_dec = Decimal(str(acc.balance or 0)).quantize(Decimal("0.01"))
            current_bal = float(current_bal_dec)
            if current_bal_dec < amount_dec:
                bp.retry_count = (bp.retry_count or 0) + 1
                bp.failure_reason = f"Insufficient funds (balance ${current_bal:,.2f} < ${amount:,.2f})"
                if bp.retry_count >= 3:
                    bp.status = "failed"
                    db.add(
                        Notification(
                            user_id=acc.owner_id,
                            title="Scheduled Bill Payment Failed",
                            message=f"Scheduled payment of ${amount:,.2f} to {payee_name} failed after 3 attempts due to insufficient funds.",
                            notification_type="warning",
                            is_read=False,
                        )
                    )
                failed_count += 1
                continue

            # Debit account with Decimal precision
            acc.balance = (current_bal_dec - amount_dec).quantize(Decimal("0.01"))
            db.add(acc)

            # Create ledger transaction
            ref_num = f"AUTOBILL-{int(now.timestamp())}-{bp.id}-{uuid.uuid4().hex[:4].upper()}"
            tx = Transaction(
                user_id=acc.owner_id,
                account_id=acc.id,
                amount=amount,
                transaction_type="bill_pay",
                direction="debit",
                status="completed",
                description=f"Scheduled Bill Payment to {payee_name}" + (f" ({bp.memo})" if bp.memo else ""),
                reference_number=ref_num,
            )
            db.add(tx)
            await db.flush()

            bp.status = "processed"
            bp.processed_at = now
            bp.transaction_id = tx.id
            bp.failure_reason = None
            processed_count += 1

            # Create user notification
            db.add(
                Notification(
                    user_id=acc.owner_id,
                    title="Scheduled Bill Paid",
                    message=f"Your scheduled bill payment of ${amount:,.2f} to {payee_name} was automatically processed (Ref: {ref_num}).",
                    notification_type="transaction",
                    is_read=False,
                )
            )

            # If recurring, schedule next occurrence
            freq = (getattr(bp, "frequency", None) or "once").lower()
            delta_map = {
                "weekly": timedelta(days=7),
                "biweekly": timedelta(days=14),
                "monthly": timedelta(days=30),
                "quarterly": timedelta(days=90),
                "annually": timedelta(days=365),
                "annual": timedelta(days=365),
            }
            if freq in delta_map:
                next_due = (bp.payment_date or now) + delta_map[freq]
                if not bp.end_date or next_due <= bp.end_date:
                    next_bp = BillPayment(
                        account_id=bp.account_id,
                        payee_id=bp.payee_id,
                        amount=bp.amount,
                        payment_date=next_due,
                        memo=bp.memo,
                        status="scheduled",
                        frequency=freq,
                        end_date=bp.end_date,
                        created_by=bp.created_by,
                        created_at=now,
                    )
                    db.add(next_bp)

        await db.commit()
    except Exception as e:
        await db.rollback()
        log.error("Error in execute_due_scheduled_payments: %s", e)

    return {
        "success": True,
        "processed_count": processed_count,
        "failed_count": failed_count,
        "total": processed_count + failed_count,
    }


@router.post("/process-payments")
async def process_payments_batch(db=Depends(get_db), current_user: DBUser = Depends(get_current_user)):
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Admin access required")
    """Process due bill payments immediately."""
    return await execute_due_scheduled_payments(db)
