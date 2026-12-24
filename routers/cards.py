from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from typing import List, Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from decimal import Decimal
import json
import math

from deps import CurrentUserDep, VerifiedUserDep, SessionDep, get_current_admin_user
from models import Account, AuditLog, Card, Notification, Transaction, User
from card_processing_service import CardProcessingService

router = APIRouter(prefix="/api/v1/cards", tags=["cards"])


@router.get("/admin/all")
async def admin_list_all_cards(
    status_filter: Optional[str] = Query(None),
    card_type: Optional[str] = Query(None),
    user_id: Optional[int] = Query(None),
    search: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=500),
    current_user: User = Depends(get_current_admin_user),
    db_session: SessionDep = None,
):
    """Admin endpoint to list all customer cards across the platform with portfolio metrics."""
    query = select(Card, User).join(User, User.id == Card.user_id)
    if status_filter:
        query = query.where(Card.status == status_filter.strip().lower())
    if card_type:
        query = query.where(Card.card_type == card_type.strip().lower())
    if user_id is not None:
        query = query.where(Card.user_id == user_id)
    res = await db_session.execute(query.order_by(Card.id.desc()).limit(limit))
    q_low = (search or "").strip().lower()
    cards_out = []
    total_credit = 0.0
    total_balance = 0.0
    pending_count = 0
    active_count = 0
    frozen_count = 0
    for c, u in res.all():
        if q_low:
            hay = f"{u.email or ''} {u.full_name or ''} {c.card_holder_name or ''} {c.card_number or ''}".lower()
            if q_low not in hay:
                continue
        num = str(c.card_number or "")
        last4 = num[-4:] if len(num) >= 4 else num
        cl = float(getattr(c, "credit_limit", 0) or 0)
        bal = float(getattr(c, "balance", 0) or 0)
        tl = float(getattr(c, "transaction_limit", 5000) or 5000)
        st = (c.status or "active").lower()
        util = round((bal / cl) * 100, 1) if cl > 0 else 0.0
        total_credit += cl
        total_balance += bal
        if st in ("requested", "pending_approval"):
            pending_count += 1
        elif st == "active":
            active_count += 1
        elif st in ("frozen", "blocked"):
            frozen_count += 1
        cards_out.append({
            "id": c.id,
            "user_id": c.user_id,
            "owner_email": u.email,
            "owner_name": u.full_name,
            "owner_kyc_status": u.kyc_status,
            "card_holder_name": c.card_holder_name or u.full_name,
            "card_type": c.card_type,
            "status": c.status,
            "last4": last4,
            "masked_number": f"•••• •••• •••• {last4}",
            "expiry_date": c.expiry_date,
            "credit_limit": cl,
            "available_credit": max(0.0, round(cl - bal, 2)) if (c.card_type or "").lower() == "credit" else 0.0,
            "utilization_pct": util,
            "transaction_limit": tl,
            "balance": bal,
            "created_at": c.created_at.isoformat() if c.created_at else None,
        })
    return {
        "success": True,
        "cards": cards_out,
        "total": len(cards_out),
        "summary": {
            "total": len(cards_out),
            "pending": pending_count,
            "active": active_count,
            "frozen_or_blocked": frozen_count,
            "total_credit_limit": round(total_credit, 2),
            "total_card_balance": round(total_balance, 2),
            "avg_utilization_pct": round((total_balance / total_credit) * 100, 1) if total_credit > 0 else 0.0,
        },
    }


@router.get("/admin/{card_id}/activity")
async def admin_card_activity(
    card_id: int,
    current_user: User = Depends(get_current_admin_user),
    db_session: SessionDep = None,
):
    """Deep inspection for a single card: owner KYC, linked accounts, recent transactions, and audit log."""
    card = await db_session.get(Card, card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Card not found")
    owner = await db_session.get(User, card.user_id)
    acc_res = await db_session.execute(
        select(Account).where(Account.owner_id == card.user_id).order_by(Account.id.asc())
    )
    accounts = acc_res.scalars().all()
    txn_res = await db_session.execute(
        select(Transaction).where(Transaction.user_id == card.user_id).order_by(Transaction.created_at.desc()).limit(15)
    )
    txns = txn_res.scalars().all()
    aud_res = await db_session.execute(
        select(AuditLog).where(AuditLog.user_id == card.user_id).order_by(AuditLog.created_at.desc()).limit(15)
    )
    auds = [
        a for a in aud_res.scalars().all()
        if "card" in (a.action_type or "").lower() or "card" in (a.details or "").lower()
    ]
    num = str(card.card_number or "")
    last4 = num[-4:] if len(num) >= 4 else num
    return {
        "success": True,
        "card": {
            "id": card.id,
            "user_id": card.user_id,
            "masked_number": f"•••• •••• •••• {last4}",
            "card_type": card.card_type,
            "card_holder_name": card.card_holder_name or (owner.full_name if owner else ""),
            "expiry_date": card.expiry_date,
            "status": card.status,
            "credit_limit": float(card.credit_limit or 0),
            "transaction_limit": float(card.transaction_limit or 5000),
            "balance": float(card.balance or 0),
            "created_at": card.created_at.isoformat() if card.created_at else None,
        },
        "owner": {
            "id": owner.id if owner else card.user_id,
            "full_name": owner.full_name if owner else None,
            "email": owner.email if owner else None,
            "kyc_status": owner.kyc_status if owner else None,
            "region": getattr(owner, "region", None) if owner else None,
            "is_frozen": bool(getattr(owner, "is_frozen", False)) if owner else False,
        },
        "accounts": [
            {
                "id": a.id,
                "account_number": a.account_number,
                "account_type": a.account_type,
                "currency": a.currency,
                "balance": float(a.balance or 0),
                "status": a.status,
            }
            for a in accounts
        ],
        "recent_transactions": [
            {
                "id": t.id,
                "reference_number": t.reference_number,
                "transaction_type": t.transaction_type,
                "direction": t.direction,
                "amount": float(t.amount or 0),
                "status": t.status,
                "description": t.description,
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
            for t in txns
        ],
        "card_audit_logs": [
            {
                "id": a.id,
                "action_type": a.action_type,
                "reason": a.reason,
                "details": a.details,
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }
            for a in auds
        ],
    }


@router.post("/admin/bulk-status")
async def admin_bulk_card_status(
    payload: dict = Body(...),
    current_user: User = Depends(get_current_admin_user),
    db_session: SessionDep = None,
):
    """Bulk approve, freeze, unfreeze, block, or close customer cards."""
    card_ids = payload.get("card_ids") or []
    action = (payload.get("action") or "").strip().lower()
    reason = (payload.get("reason") or f"Bulk admin card action: {action}").strip()
    allowed = {"approve", "freeze", "unfreeze", "block", "close"}
    if action not in allowed:
        raise HTTPException(status_code=400, detail=f"Invalid action '{action}'. Allowed: {sorted(allowed)}")
    if not isinstance(card_ids, list) or not card_ids:
        raise HTTPException(status_code=400, detail="card_ids must be a non-empty list")

    updated = 0
    errors = []
    for raw_id in card_ids[:100]:
        try:
            cid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if action == "approve":
            r = await CardProcessingService.approve_card_request(db_session, cid, current_user.id)
            if r.get("success"):
                updated += 1
            else:
                errors.append({"card_id": cid, "error": r.get("error")})
        else:
            card = await db_session.get(Card, cid)
            if not card:
                errors.append({"card_id": cid, "error": "Not found"})
                continue
            target_st = {"freeze": "frozen", "unfreeze": "active", "block": "blocked", "close": "closed"}[action]
            card.status = target_st
            db_session.add(card)
            db_session.add(AuditLog(
                admin_id=current_user.id,
                user_id=card.user_id,
                action_type=f"ADMIN_CARD_{target_st.upper()}",
                reason=reason,
                details=json.dumps({"card_id": cid, "bulk": True}),
                status="success",
            ))
            db_session.add(Notification(
                user_id=card.user_id,
                title=f"Card Status Updated ({target_st.upper()})",
                message=f"Your card ending in {str(card.card_number or '')[-4:]} is now {target_st.upper()}: {reason}",
                notification_type="alert",
                is_read=False,
            ))
            updated += 1
    await db_session.commit()
    return {"success": True, "updated": updated, "errors": errors}


@router.post("/request")
async def request_card(
    card_type: str,
    billing_address: str,
    current_user: VerifiedUserDep = None,
    db_session: SessionDep = None,
):
    """Request a new card."""
    result = await CardProcessingService.request_card(
        db=db_session,
        user_id=current_user.id,
        card_type=card_type,
        billing_address=billing_address,
    )
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/approve/{card_id}")
async def approve_card_request(
    card_id: int,
    current_user: CurrentUserDep = None,
    db_session: SessionDep = None,
):
    """Admin approves and issues a card."""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    result = await CardProcessingService.approve_card_request(
        db=db_session,
        card_id=card_id,
        admin_id=current_user.id,
    )
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/activate/{card_id}")
async def activate_card(
    card_id: int,
    current_user: CurrentUserDep = None,
    db_session: SessionDep = None,
):
    """User activates their card."""
    result = await CardProcessingService.activate_card(
        db=db_session,
        card_id=card_id,
        user_id=current_user.id,
    )
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/authorize")
async def authorize_card_transaction(
    card_id: int,
    amount: float,
    merchant: str,
    description: str = "",
    current_user: CurrentUserDep = None,
    db_session: SessionDep = None,
):
    """Authorize a card transaction (card owner or admin only)."""
    if not math.isfinite(amount) or amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be a finite positive number")
    card = await db_session.get(Card, card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Card not found")
    if not getattr(current_user, "is_admin", False) and card.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized to use this card")
    result = await CardProcessingService.authorize_transaction(
        db=db_session,
        card_id=card_id,
        amount=Decimal(str(round(amount, 2))),
        merchant=merchant,
        description=description,
    )
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/settle")
async def settle_card_transaction(
    card_id: int,
    auth_code: str,
    amount: float,
    merchant: str,
    description: str = "",
    current_user: CurrentUserDep = None,
    db_session: SessionDep = None,
):
    """Settle an authorized card transaction (admin/settlement processor only)."""
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Admin access required to settle card transactions")
    if not math.isfinite(amount) or amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be a finite positive number")
    result = await CardProcessingService.settle_transaction(
        db=db_session,
        card_id=card_id,
        auth_code=auth_code,
        amount=Decimal(str(round(amount, 2))),
        merchant=merchant,
        description=description,
    )
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/pay-balance/{card_id}")
async def pay_credit_card_balance(
    card_id: int,
    amount: float,
    current_user: CurrentUserDep = None,
    db_session: SessionDep = None,
):
    """Pay down credit card balance (card owner or admin only)."""
    if not math.isfinite(amount) or amount <= 0:
        raise HTTPException(status_code=400, detail="Payment amount must be a finite positive number")
    card = await db_session.get(Card, card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Card not found")
    if not getattr(current_user, "is_admin", False) and card.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized to pay this card")
    result = await CardProcessingService.pay_credit_card_balance(
        db=db_session,
        card_id=card_id,
        payment_amount=Decimal(str(round(amount, 2))),
    )
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.get("/details/{card_id}")
async def get_card_details(
    card_id: int,
    current_user: CurrentUserDep = None,
    db_session: SessionDep = None,
):
    """Get card details."""
    result = await CardProcessingService.get_card_details(
        db=db_session,
        card_id=card_id,
        user_id=current_user.id,
    )
    if not result["success"]:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.get("/my-cards")
async def get_my_cards(
    current_user: CurrentUserDep = None,
    db_session: SessionDep = None,
):
    """Get user's cards."""
    result = await CardProcessingService.get_user_cards(
        db=db_session,
        user_id=current_user.id,
    )
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


cards_router = router
