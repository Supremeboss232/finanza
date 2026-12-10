from deps import get_current_user
from fastapi import APIRouter, Depends
from pydantic import BaseModel

from services.loan_origination_service import LoanOriginationService

router = APIRouter(prefix="/api/v1/loan-origination", tags=["loan-origination"], dependencies=[Depends(get_current_user)])


class LoanQuoteRequest(BaseModel):
    principal: float
    annual_rate: float
    term_months: int


@router.post("/quote")
async def quote_loan(request: LoanQuoteRequest):
    """Generate a deterministic loan quote and amortization schedule."""
    return LoanOriginationService.generate_schedule(
        request.principal,
        request.annual_rate,
        request.term_months,
    )
