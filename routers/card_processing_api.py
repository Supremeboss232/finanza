from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select

from deps import SessionDep, get_current_user
from models import Card, User
from services.card_processing_service import CardProcessingService

router = APIRouter(prefix="/cards", tags=["cards"], dependencies=[Depends(get_current_user)])


class CardValidationRequest(BaseModel):
    card_number: str
    amount: float = 0.0


@router.post("/validate")
async def validate_card(
    request: CardValidationRequest,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """Validate a card number via Luhn check and verify card ownership/status against DB."""
    is_valid = CardProcessingService.validate_card_number(request.card_number)
    if not is_valid:
        raise HTTPException(status_code=400, detail="Card number is invalid")

    digits = "".join(ch for ch in request.card_number if ch.isdigit())
    res = await db_session.execute(select(Card).where(Card.card_number == digits))
    card = res.scalar_one_or_none()
    if card and not getattr(current_user, "is_admin", False) and card.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized to validate this card")
    return {
        "valid": True,
        "registered": bool(card),
        "status": card.status if card else "unregistered",
        "authorized": bool(card and (card.status or "").lower() == "active"),
        "last4": digits[-4:],
    }
