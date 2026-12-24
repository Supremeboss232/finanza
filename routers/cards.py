from fastapi import APIRouter, Depends, HTTPException, Query, status
from typing import List, Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from decimal import Decimal
import math

from deps import CurrentUserDep, VerifiedUserDep, SessionDep, get_current_admin_user
from models import Card, User
from card_processing_service import CardProcessingService

router = APIRouter(prefix="/api/v1/cards", tags=["cards"])


@router.get("/admin/all")
async def admin_list_all_cards(
    status_filter: Optional[str] = Query(None),
    card_type: Optional[str] = Query(None),
    user_id: Optional[int] = Query(None),
    limit: int = Query(200, ge=1, le=500),
    current_user: User = Depends(get_current_admin_user),
    db_session: SessionDep = None,
):
    """Admin endpoint to list all customer cards across the platform."""
    query = select(Card, User).join(User, User.id == Card.user_id)
    if status_filter:
        query = query.where(Card.status == status_filter.strip().lower())
    if card_type:
        query = query.where(Card.card_type == card_type.strip().lower())
    if user_id is not None:
        query = query.where(Card.user_id == user_id)
    res = await db_session.execute(query.order_by(Card.id.desc()).limit(limit))
    cards_out = []
    for c, u in res.all():
        num = str(c.card_number or "")
        last4 = num[-4:] if len(num) >= 4 else num
        cards_out.append({
            "id": c.id,
            "user_id": c.user_id,
            "owner_email": u.email,
            "owner_name": u.full_name,
            "card_holder_name": c.card_holder_name or u.full_name,
            "card_type": c.card_type,
            "status": c.status,
            "last4": last4,
            "masked_number": f"•••• •••• •••• {last4}",
            "expiry_date": c.expiry_date,
            "credit_limit": float(getattr(c, "credit_limit", 0) or 0),
            "transaction_limit": float(getattr(c, "transaction_limit", 5000) or 5000),
            "balance": float(getattr(c, "balance", 0) or 0),
            "created_at": c.created_at.isoformat() if c.created_at else None,
        })
    return {"success": True, "cards": cards_out, "total": len(cards_out)}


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
