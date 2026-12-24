"""Currency Exchange API Routes - Phase 3B"""
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from idempotency_helper import check_idempotency, save_idempotency
from sqlalchemy.orm import Session
from typing import Optional
from pydantic import BaseModel
import logging
import math

from deps import get_sync_db as get_db, get_current_user
from models import Account, User
from currency_exchange_service import (
    CurrencyService, ExchangeRateService, CurrencyConversionService
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["currency-exchange"], dependencies=[Depends(get_current_user)])


def _assert_account_owner(db: Session, account_id: int, current_user: User) -> Account:
    acc = db.query(Account).filter(Account.id == account_id).first()
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    if not getattr(current_user, "is_admin", False) and acc.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized to access this account")
    return acc


class EnableMultiCurrencyRequest(BaseModel):
    account_id: int
    base_currency: str = "USD"
    secondary_currencies: Optional[str] = None


class AddCurrencyRequest(BaseModel):
    account_id: Optional[int] = None
    currency: str
    initial_balance: float = 0.0


class CurrencyConversionRequest(BaseModel):
    amount: float
    from_currency: str
    to_currency: str
    fee_type: str = "standard"


class CrossCurrencyTransferRequest(BaseModel):
    from_account_id: int
    to_account_id: int
    from_currency: str
    to_currency: str
    amount: float
    fee_type: str = "standard"


@router.post("/currencies/enable", summary="Enable multi-currency on account")
async def enable_multi_currency(
    request: EnableMultiCurrencyRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _assert_account_owner(db, request.account_id, current_user)
    sec_list = (
        [c.strip().upper() for c in request.secondary_currencies.split(",") if c.strip()]
        if request.secondary_currencies
        else None
    )
    result = await CurrencyService.create_multi_currency_account(
        db=db,
        account_id=request.account_id,
        base_currency=request.base_currency,
        secondary_currencies=sec_list,
        created_by=current_user.id,
    )
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.get("/currencies/{account_id}/balances", summary="Get currency balances")
async def get_currency_balances(
    account_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _assert_account_owner(db, account_id, current_user)
    result = await CurrencyService.get_currency_balances(db=db, account_id=account_id)
    if not result["success"]:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.post("/currencies/{account_id}/add", summary="Add currency to account")
async def add_currency_to_account(
    account_id: int,
    request: AddCurrencyRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _assert_account_owner(db, account_id, current_user)
    if request.initial_balance and float(request.initial_balance) != 0.0:
        raise HTTPException(status_code=400, detail="New currency sub-accounts must start with 0.00 balance; fund via transfer.")
    result = await CurrencyService.add_currency_to_account(
        db=db,
        account_id=account_id,
        currency=request.currency.strip().upper(),
        created_by=current_user.id,
    )
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.get("/fx/rates/{from_currency}/{to_currency}", summary="Get exchange rate")
async def get_exchange_rate(
    from_currency: str,
    to_currency: str,
    db: Session = Depends(get_db),
):
    result = await ExchangeRateService.get_exchange_rate(
        db=db,
        from_currency=from_currency,
        to_currency=to_currency,
    )
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.get("/fx/history/{from_currency}/{to_currency}", summary="Get exchange rate history")
async def get_rate_history(
    from_currency: str,
    to_currency: str,
    days: int = Query(30, ge=1, le=365),
    db: Session = Depends(get_db),
):
    result = await ExchangeRateService.get_rate_history(
        db=db,
        from_currency=from_currency,
        to_currency=to_currency,
        days=days,
    )
    if not result["success"]:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.get("/fx/all-rates/{base_currency}", summary="Get all major currency rates")
async def get_all_fx_rates(
    base_currency: str,
    db: Session = Depends(get_db),
):
    result = await CurrencyConversionService.get_fx_rates(db=db, base_currency=base_currency)
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/fx/convert", summary="Convert currency amount")
async def convert_currency(
    request: CurrencyConversionRequest,
    db: Session = Depends(get_db),
):
    if not math.isfinite(request.amount) or request.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be a finite positive number")
    result = await CurrencyConversionService.convert_currency(
        db=db,
        amount=request.amount,
        from_currency=request.from_currency,
        to_currency=request.to_currency,
        fee_type=request.fee_type,
    )
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/fx/transfer", summary="Execute cross-currency transfer")
async def cross_currency_transfer(
    request: CrossCurrencyTransferRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    x_step_up_token: Optional[str] = Header(None, alias="X-Step-Up-Token"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not getattr(current_user, "is_admin", False) and not bool(getattr(current_user, "is_verified", False)):
        raise HTTPException(status_code=403, detail="Email verification is required before executing FX transfers")
    if not math.isfinite(request.amount) or request.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be a finite positive number")
    _assert_account_owner(db, request.from_account_id, current_user)
    from decimal import Decimal
    from jurisdiction_policy import enforce_jurisdiction_policy
    from transfer_auth import enforce_transfer_step_up
    amt_dec = Decimal(str(request.amount)).quantize(Decimal("0.01"))
    fx_profile = await enforce_jurisdiction_policy(
        db,
        current_user,
        rail="fx",
        amount_usd=amt_dec,
        is_admin_override=bool(getattr(current_user, "is_admin", False)),
    )
    await enforce_transfer_step_up(
        db,
        current_user,
        amount_dec=amt_dec,
        sca_threshold=fx_profile.sca_step_up_threshold_usd,
        x_step_up_token=x_step_up_token,
        country_code=fx_profile.country_code,
    )
    fp = f"fx:{request.from_account_id}:{request.to_account_id}:{request.from_currency}:{request.to_currency}:{request.amount}:{request.fee_type}"
    store_key, cached = check_idempotency("fx_transfer", current_user.id, idempotency_key, fp)
    if cached is not None:
        return cached
    result = await CurrencyConversionService.cross_currency_transfer(
        db=db,
        from_account_id=request.from_account_id,
        to_account_id=request.to_account_id,
        from_currency=request.from_currency,
        to_currency=request.to_currency,
        amount=request.amount,
        fee_type=request.fee_type,
        created_by=current_user.id,
    )
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["error"])
    save_idempotency(store_key, fp, result)
    return result
