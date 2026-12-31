"""
Admin Transactions API Router
Provides admin dashboard endpoints for transaction listing, detail inspection,
creation, disputes, returns, reconciliation, and filtered CSV/JSON exports.
"""

from datetime import datetime, timedelta
from decimal import Decimal
import csv
import io
import logging
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from sqlalchemy import func, select

from deps import SessionDep, get_current_admin_user
from models import (
    Account,
    AuditLog,
    Ledger,
    Notification,
    ReturnProcessing,
    Transaction,
    TransactionDispute,
    User as DBUser,
)
from services.settlement_helper import (
    count_unsettled_external_deposits,
    is_credit_transaction,
    reconcile_unsettled_external_deposits,
)

log = logging.getLogger(__name__)

admin_transactions_router = APIRouter(
    prefix="/api/v1/transactions",
    tags=["admin-transactions"],
    dependencies=[Depends(get_current_admin_user)],
)


@admin_transactions_router.get("")
async def list_transactions(
    db_session: SessionDep,
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000),
    status: str = Query(None),
    transaction_type: str = Query(None),
    direction: str = Query(None),
    start_date: str = Query(None),
    end_date: str = Query(None),
    min_amount: float = Query(None, ge=0),
    max_amount: float = Query(None, ge=0),
    search: str = Query(None),
):
    """Get all transactions with advanced filtering (async-safe join)."""
    try:
        query = select(Transaction, DBUser).outerjoin(DBUser, Transaction.user_id == DBUser.id)
        count_query = (
            select(func.count(Transaction.id))
            .select_from(Transaction)
            .outerjoin(DBUser, Transaction.user_id == DBUser.id)
        )

        if status:
            query = query.where(Transaction.status == status)
            count_query = count_query.where(Transaction.status == status)
        if transaction_type:
            query = query.where(Transaction.transaction_type == transaction_type)
            count_query = count_query.where(Transaction.transaction_type == transaction_type)
        if direction:
            query = query.where(Transaction.direction == direction)
            count_query = count_query.where(Transaction.direction == direction)
        if min_amount is not None:
            query = query.where(Transaction.amount >= min_amount)
            count_query = count_query.where(Transaction.amount >= min_amount)
        if max_amount is not None:
            query = query.where(Transaction.amount <= max_amount)
            count_query = count_query.where(Transaction.amount <= max_amount)

        if start_date:
            try:
                start_dt = datetime.fromisoformat(start_date)
                query = query.where(Transaction.created_at >= start_dt)
                count_query = count_query.where(Transaction.created_at >= start_dt)
            except Exception:
                pass

        if end_date:
            try:
                end_dt = datetime.fromisoformat(end_date)
                query = query.where(Transaction.created_at <= end_dt)
                count_query = count_query.where(Transaction.created_at <= end_dt)
            except Exception:
                pass

        if search:
            search_term = f"%{search}%"
            cond = (
                DBUser.email.ilike(search_term)
                | Transaction.description.ilike(search_term)
                | Transaction.reference_number.ilike(search_term)
            )
            query = query.where(cond)
            count_query = count_query.where(cond)

        total = await db_session.scalar(count_query) or 0
        query = query.order_by(Transaction.created_at.desc()).offset(skip).limit(limit)
        rows = (await db_session.execute(query)).all()

        transactions_list = []
        for txn, user in rows:
            transactions_list.append({
                "id": txn.id,
                "user_id": txn.user_id,
                "user_email": user.email if user else None,
                "account_id": txn.account_id,
                "amount": float(txn.amount or 0),
                "status": txn.status or "completed",
                "type": txn.transaction_type or "transfer",
                "transaction_type": txn.transaction_type or "transfer",
                "direction": "credit" if is_credit_transaction(txn) else "debit",
                "description": txn.description or "",
                "reference_number": txn.reference_number or f"TXN-{txn.id}",
                "timestamp": txn.created_at.isoformat() if txn.created_at else None,
                "created_at": txn.created_at.isoformat() if txn.created_at else None,
                "updated_at": txn.updated_at.isoformat() if txn.updated_at else None,
                "transaction_hash": getattr(txn, "transaction_hash", None),
                "txid": getattr(txn, "txid", None),
                "exchange_rate": float(getattr(txn, "exchange_rate", 1.0) or 1.0),
            })

        return {
            "success": True,
            "data": transactions_list,
            "total": total,
            "skip": skip,
            "limit": limit,
        }
    except Exception as e:
        log.error("list_transactions failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to load transactions: {e}")


@admin_transactions_router.post("")
async def create_admin_transaction(
    db_session: SessionDep,
    payload: Dict[str, Any] = Body(...),
    current_admin: DBUser = Depends(get_current_admin_user),
):
    """Create a ledger-backed administrative transaction."""
    try:
        user_id = int(payload.get("user_id") or 0)
        amount = round(float(payload.get("amount") or 0), 2)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Valid user_id and amount are required")

    if user_id <= 0 or amount <= 0:
        raise HTTPException(status_code=400, detail="user_id and positive amount are required")

    tx_type = str(payload.get("type") or payload.get("transaction_type") or "admin_credit").strip().lower()
    direction = str(payload.get("direction") or ("credit" if tx_type in ("deposit", "credit", "admin_credit", "admin_fund") else "debit")).strip().lower()
    if direction not in ("credit", "debit"):
        raise HTTPException(status_code=400, detail="direction must be credit or debit")

    user = await db_session.get(DBUser, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    acc = (
        await db_session.execute(
            select(Account)
            .where(Account.owner_id == user.id, Account.status != "closed")
            .order_by(Account.id.asc())
            .with_for_update()
        )
    ).scalars().first()
    if not acc:
        raise HTTPException(status_code=400, detail="No active account found for user")

    amt_dec = Decimal(str(amount))
    cur_bal = Decimal(str(acc.balance or 0))
    if direction == "debit" and cur_bal < amt_dec:
        raise HTTPException(status_code=400, detail="Insufficient account balance for debit")

    acc.balance = (cur_bal + amt_dec) if direction == "credit" else (cur_bal - amt_dec)
    db_session.add(acc)

    ref_num = str(payload.get("reference_number") or "").strip() or f"ADM-{uuid.uuid4().hex[:10].upper()}"
    desc = str(payload.get("description") or f"Admin {tx_type} ({direction})").strip()[:500]

    txn = Transaction(
        user_id=user.id,
        account_id=acc.id,
        amount=amt_dec,
        transaction_type=tx_type,
        direction=direction,
        status="completed",
        description=desc,
        reference_number=ref_num,
    )
    db_session.add(txn)
    await db_session.flush()

    db_session.add(
        Ledger(
            user_id=user.id,
            entry_type=direction,
            amount=amt_dec,
            transaction_id=txn.id,
            source_user_id=current_admin.id if direction == "credit" else user.id,
            destination_user_id=user.id if direction == "credit" else current_admin.id,
            description=desc,
            reference_number=ref_num,
            status="posted",
        )
    )
    db_session.add(
        Notification(
            user_id=user.id,
            title="Account Credited" if direction == "credit" else "Account Debited",
            message=f"{desc}: ${amount:,.2f} (Ref: {ref_num})",
            notification_type="transaction",
            is_read=False,
        )
    )
    db_session.add(
        AuditLog(
            admin_id=current_admin.id,
            user_id=user.id,
            account_id=acc.id,
            action_type=f"ADMIN_TXN_{direction.upper()}",
            details=f"{ref_num} {tx_type} ${amount:,.2f}: {desc}",
        )
    )
    await db_session.commit()
    await db_session.refresh(txn)
    return {
        "success": True,
        "id": txn.id,
        "reference_number": txn.reference_number,
        "status": txn.status,
        "new_balance": float(acc.balance),
    }


@admin_transactions_router.get("/export")
async def export_transactions_csv(
    db_session: SessionDep,
    format: str = Query("csv"),
    status: Optional[str] = Query(None),
    transaction_type: Optional[str] = Query(None),
    type: Optional[str] = Query(None),
    direction: Optional[str] = Query(None),
    limit: int = Query(500, ge=1, le=5000),
):
    """Export filtered transactions as CSV or JSON."""
    query = select(Transaction, DBUser).outerjoin(DBUser, Transaction.user_id == DBUser.id)
    if status:
        query = query.where(Transaction.status == status)
    eff_type = transaction_type or type
    if eff_type:
        query = query.where(Transaction.transaction_type == eff_type)
    if direction:
        query = query.where(Transaction.direction == direction)

    rows = (await db_session.execute(query.order_by(Transaction.created_at.desc()).limit(limit))).all()
    if format.lower() == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["ID", "Reference", "User Email", "Type", "Direction", "Status", "Amount", "Description", "Created At"])
        for txn, user in rows:
            writer.writerow([
                txn.id,
                txn.reference_number or f"TXN-{txn.id}",
                user.email if user else "",
                txn.transaction_type or "",
                "credit" if is_credit_transaction(txn) else "debit",
                txn.status or "",
                float(txn.amount or 0),
                txn.description or "",
                txn.created_at.isoformat() if txn.created_at else "",
            ])
        return Response(
            content=buf.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=transactions_export.csv"},
        )
    return {
        "success": True,
        "data": [
            {
                "id": txn.id,
                "reference_number": txn.reference_number or f"TXN-{txn.id}",
                "user_email": user.email if user else "",
                "amount": float(txn.amount or 0),
                "status": txn.status,
                "type": txn.transaction_type,
                "direction": "credit" if is_credit_transaction(txn) else "debit",
                "created_at": txn.created_at.isoformat() if txn.created_at else None,
            }
            for txn, user in rows
        ],
    }


@admin_transactions_router.get("/metrics")
async def get_transaction_metrics(db_session: SessionDep):
    """Get transaction metrics and analytics for admin dashboard."""
    try:
        total_transactions = await db_session.scalar(select(func.count(Transaction.id))) or 0
        last_24h = datetime.utcnow() - timedelta(hours=24)

        completed_24h = await db_session.scalar(
            select(func.count(Transaction.id)).where(
                (Transaction.status == "completed") & (Transaction.created_at >= last_24h)
            )
        ) or 0
        failed_24h = await db_session.scalar(
            select(func.count(Transaction.id)).where(
                (Transaction.status == "failed") & (Transaction.created_at >= last_24h)
            )
        ) or 0
        pending_24h = await db_session.scalar(
            select(func.count(Transaction.id)).where(
                (Transaction.status == "pending") & (Transaction.created_at >= last_24h)
            )
        ) or 0
        volume_24h = await db_session.scalar(
            select(func.sum(Transaction.amount)).where(Transaction.created_at >= last_24h)
        ) or 0
        status_completed = await db_session.scalar(
            select(func.count(Transaction.id)).where(Transaction.status == "completed")
        ) or 0
        status_pending = await db_session.scalar(
            select(func.count(Transaction.id)).where(Transaction.status == "pending")
        ) or 0
        status_failed = await db_session.scalar(
            select(func.count(Transaction.id)).where(Transaction.status == "failed")
        ) or 0

        return {
            "success": True,
            "total_transactions": int(total_transactions),
            "completed_24h": int(completed_24h),
            "failed_24h": int(failed_24h),
            "pending_24h": int(pending_24h),
            "volume_24h": float(volume_24h or 0),
            "status_breakdown": {
                "completed": int(status_completed),
                "pending": int(status_pending),
                "failed": int(status_failed),
            },
        }
    except Exception as e:
        log.error("get_transaction_metrics failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to load metrics: {e}")


@admin_transactions_router.get("/disputes")
async def get_transaction_disputes(
    db_session: SessionDep,
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    status: str = Query(None),
):
    """Get all transaction disputes joined with user emails."""
    try:
        query = select(TransactionDispute, DBUser).outerjoin(DBUser, TransactionDispute.user_id == DBUser.id)
        if status:
            query = query.where(TransactionDispute.dispute_status == status)
        rows = (await db_session.execute(query.order_by(TransactionDispute.filed_date.desc()).offset(skip).limit(limit))).all()

        count_query = select(func.count(TransactionDispute.id))
        if status:
            count_query = count_query.where(TransactionDispute.dispute_status == status)
        total = await db_session.scalar(count_query) or 0

        disputes_list = [
            {
                "id": d.id,
                "transaction_id": d.transaction_id,
                "user_id": d.user_id,
                "user_email": u.email if u else None,
                "dispute_reason": d.dispute_reason,
                "reason": d.dispute_reason,
                "dispute_amount": float(d.dispute_amount or 0),
                "amount": float(d.dispute_amount or 0),
                "dispute_status": d.dispute_status,
                "status": d.dispute_status,
                "filed_date": d.filed_date.isoformat() if d.filed_date else None,
                "resolved_date": d.resolved_date.isoformat() if d.resolved_date else None,
                "created_at": d.created_at.isoformat() if d.created_at else None,
            }
            for d, u in rows
        ]
        return {"success": True, "data": disputes_list, "total": total, "skip": skip, "limit": limit}
    except Exception as e:
        log.error("get_transaction_disputes failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to load disputes: {e}")


@admin_transactions_router.post("/disputes")
async def create_transaction_dispute(
    db_session: SessionDep,
    payload: Dict[str, Any] = Body(...),
    current_admin: DBUser = Depends(get_current_admin_user),
):
    """File a new transaction dispute."""
    raw_txn_id = payload.get("transaction_id")
    if raw_txn_id is None or not str(raw_txn_id).isdigit():
        raise HTTPException(status_code=400, detail="Valid numeric transaction_id is required")
    txn = await db_session.get(Transaction, int(raw_txn_id))
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    reason = str(payload.get("reason") or payload.get("dispute_reason") or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Dispute reason is required")
    dispute_amt = Decimal(str(payload.get("amount") if payload.get("amount") is not None else txn.amount))

    disp = TransactionDispute(
        transaction_id=txn.id,
        user_id=txn.user_id,
        dispute_reason=reason[:255],
        dispute_amount=dispute_amt,
        dispute_status="open",
    )
    db_session.add(disp)
    db_session.add(
        AuditLog(
            admin_id=current_admin.id,
            user_id=txn.user_id,
            action_type="DISPUTE_FILED",
            details=f"Dispute opened on txn #{txn.id} (${float(dispute_amt):,.2f}): {reason}",
        )
    )
    await db_session.commit()
    await db_session.refresh(disp)
    return {"success": True, "id": disp.id, "dispute_status": disp.dispute_status}


@admin_transactions_router.get("/returns")
async def get_transaction_returns(
    db_session: SessionDep,
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    return_type: str = Query(None),
    status: str = Query(None),
):
    """Get all transaction returns with optional type and status filters."""
    try:
        query = select(ReturnProcessing)
        if return_type:
            query = query.where(ReturnProcessing.return_type == return_type)
        if status:
            query = query.where(ReturnProcessing.status == status)
        returns = (
            await db_session.execute(query.order_by(ReturnProcessing.received_date.desc()).offset(skip).limit(limit))
        ).scalars().all()

        count_query = select(func.count(ReturnProcessing.id))
        if return_type:
            count_query = count_query.where(ReturnProcessing.return_type == return_type)
        if status:
            count_query = count_query.where(ReturnProcessing.status == status)
        total = await db_session.scalar(count_query) or 0

        returns_list = [
            {
                "id": r.id,
                "return_type": r.return_type,
                "reference_id": r.reference_id,
                "original_transaction_id": r.reference_id,
                "status": r.status,
                "amount": float(r.amount or 0),
                "return_code": r.return_code,
                "reason": r.reason,
                "received_date": r.received_date.isoformat() if r.received_date else None,
                "initiated_date": r.received_date.isoformat() if r.received_date else None,
                "processed_date": r.processed_date.isoformat() if r.processed_date else None,
                "completion_date": r.processed_date.isoformat() if r.processed_date else None,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in returns
        ]
        return {"success": True, "data": returns_list, "total": total, "skip": skip, "limit": limit}
    except Exception as e:
        log.error("get_transaction_returns failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to load returns: {e}")


@admin_transactions_router.post("/returns")
async def create_transaction_return(
    db_session: SessionDep,
    payload: Dict[str, Any] = Body(...),
    current_admin: DBUser = Depends(get_current_admin_user),
):
    """Create a transaction return record."""
    raw_ref = payload.get("original_transaction_id") or payload.get("reference_id")
    if raw_ref is None or not str(raw_ref).isdigit():
        raise HTTPException(status_code=400, detail="Valid numeric transaction ID is required")
    txn = await db_session.get(Transaction, int(raw_ref))
    if not txn:
        raise HTTPException(status_code=404, detail="Original transaction not found")

    ret = ReturnProcessing(
        return_type=str(payload.get("return_type") or "ach_return").strip(),
        reference_id=txn.id,
        status="received",
        amount=Decimal(str(payload.get("amount") if payload.get("amount") is not None else txn.amount)),
        return_code=str(payload.get("return_code") or "").strip() or None,
        reason=str(payload.get("reason") or payload.get("notes") or "Administrative return").strip()[:255],
    )
    db_session.add(ret)
    db_session.add(
        AuditLog(
            admin_id=current_admin.id,
            user_id=txn.user_id,
            action_type="RETURN_CREATED",
            details=f"Return logged for txn #{txn.id} (${float(ret.amount):,.2f}): {ret.reason}",
        )
    )
    await db_session.commit()
    await db_session.refresh(ret)
    return {"success": True, "id": ret.id, "status": ret.status}


@admin_transactions_router.get("/unsettled-deposits-count")
async def get_unsettled_deposits_count(db_session: SessionDep):
    """Count completed external_deposit/mobile_deposit rows missing posted ledger credits."""
    pending_count = await count_unsettled_external_deposits(db_session)
    return {"success": True, "unsettled_count": pending_count}


@admin_transactions_router.post("/reconcile-unsettled")
async def reconcile_unsettled_deposits_endpoint(
    db_session: SessionDep,
    current_admin: DBUser = Depends(get_current_admin_user),
):
    """Reconcile and credit any completed external deposits missing posted ledger credits."""
    result = await reconcile_unsettled_external_deposits(db_session, admin_id=current_admin.id)
    await db_session.commit()
    return result


@admin_transactions_router.get("/{txn_id}")
async def get_transaction_detail(txn_id: int, db_session: SessionDep):
    """Get full detail for a single transaction (for Admin View Transaction modal)."""
    txn = await db_session.get(Transaction, txn_id)
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    user = await db_session.get(DBUser, txn.user_id) if txn.user_id else None
    account = await db_session.get(Account, txn.account_id) if txn.account_id else None
    ledger_row = (
        await db_session.execute(
            select(Ledger).where(Ledger.transaction_id == txn.id).order_by(Ledger.id.desc()).limit(1)
        )
    ).scalar_one_or_none()
    return {
        "success": True,
        "data": {
            "id": txn.id,
            "reference_number": txn.reference_number or f"TXN-{txn.id}",
            "user_id": txn.user_id,
            "user_name": user.full_name if user else None,
            "user_email": user.email if user else None,
            "account_id": txn.account_id,
            "account_number": account.account_number if account else None,
            "account_type": account.account_type if account else None,
            "account_currency": account.currency if account else "USD",
            "amount": float(txn.amount or 0),
            "type": txn.transaction_type or "transfer",
            "transaction_type": txn.transaction_type or "transfer",
            "direction": "credit" if is_credit_transaction(txn) else "debit",
            "status": txn.status or "completed",
            "description": txn.description or "",
            "kyc_status_at_time": getattr(txn, "kyc_status_at_time", None),
            "ledger_entry_id": ledger_row.id if ledger_row else None,
            "ledger_status": ledger_row.status if ledger_row else None,
            "created_at": txn.created_at.isoformat() if txn.created_at else None,
            "updated_at": txn.updated_at.isoformat() if txn.updated_at else None,
        },
    }
