"""User API endpoints for fetching and managing user-specific financial data."""

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
import hashlib
import math
from typing import List, Optional
from datetime import datetime, timedelta, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete, desc, func

from deps import get_current_user, SessionDep
import json
from models import User, Account, KYCInfo, KYCSubmission, UserSettings, Notification as DBNotification, Transaction
from crud import (
    get_user,
    get_user_transactions,
    get_user_deposits,
    get_user_loans,
    create_user_loan,
    get_user_investments,
    get_user_cards
)
from schemas import (
    User as PydanticUser,
    Transaction as PydanticTransaction,
    Deposit as PydanticDeposit,
    Loan as PydanticLoan,
    LoanCreate,
    LoanApplicationRequest,
    Investment as PydanticInvestment,
    Card as PydanticCard,
    Account as PydanticAccount,
    UserProfileUpdateRequest
)

import logging

log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/user",
    tags=["user-api"],
    dependencies=[Depends(get_current_user)]
)


# USER PROFILE & ACCOUNT INFO
@router.get("/profile", response_model=dict)
async def get_user_profile(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Get current user's full profile information including KYC & UserSettings details."""
    kyc_res = await db_session.execute(select(KYCInfo).filter(KYCInfo.user_id == current_user.id))
    kyc_info = kyc_res.scalars().first()

    us_res = await db_session.execute(select(UserSettings).filter(UserSettings.user_id == current_user.id))
    user_settings = us_res.scalars().first()
    prefs = {}
    if user_settings and user_settings.preferences:
        try:
            prefs = json.loads(user_settings.preferences)
        except Exception:
            prefs = {}

    return {
        "id": current_user.id,
        "email": current_user.email,
        "full_name": current_user.full_name or "",
        "account_number": current_user.account_number or "",
        "account_type": current_user.account_type or "Personal",
        "is_active": current_user.is_active,
        "is_verified": current_user.is_verified,
        "kyc_status": current_user.kyc_status or "pending",
        "kyc_verified": (current_user.kyc_status == "approved"),
        "created_at": current_user.created_at.isoformat() if current_user.created_at else None,
        "phone_number": (user_settings.phone_number if user_settings and user_settings.phone_number else None)
                        or getattr(current_user, "phone", None)
                        or (getattr(kyc_info, "phone_number", None) if kyc_info else None)
                        or prefs.get("phone_number")
                        or prefs.get("phone", ""),
        "phone": (user_settings.phone_number if user_settings and user_settings.phone_number else None)
                 or getattr(current_user, "phone", None)
                 or prefs.get("phone")
                 or prefs.get("phone_number", ""),
        "address": (user_settings.address if user_settings and user_settings.address else None)
                   or getattr(current_user, "address", None)
                   or (getattr(kyc_info, "address", None) if kyc_info else None)
                   or prefs.get("address")
                   or prefs.get("street_address", ""),
        "street_address": (user_settings.address if user_settings and user_settings.address else None)
                          or getattr(current_user, "address", None)
                          or prefs.get("street_address")
                          or prefs.get("address", ""),
        "city": (getattr(kyc_info, "city", None) if kyc_info else None) or prefs.get("city", ""),
        "state": (getattr(kyc_info, "state", None) if kyc_info else None) or prefs.get("state", ""),
        "postal_code": (getattr(kyc_info, "postal_code", None) if kyc_info else None) or prefs.get("postal_code") or prefs.get("zip_code", ""),
        "zip_code": (getattr(kyc_info, "postal_code", None) if kyc_info else None) or prefs.get("zip_code") or prefs.get("postal_code", ""),
        "country": getattr(current_user, "country", None) or (getattr(kyc_info, "country", None) if kyc_info else None) or prefs.get("country") or prefs.get("nationality", "USA"),
        "nationality": prefs.get("nationality") or getattr(current_user, "country", None) or prefs.get("country", "USA"),
        "date_of_birth": (kyc_info.date_of_birth.isoformat() if kyc_info and getattr(kyc_info, "date_of_birth", None) and hasattr(kyc_info.date_of_birth, "isoformat") else (str(kyc_info.date_of_birth) if kyc_info and getattr(kyc_info, "date_of_birth", None) else prefs.get("date_of_birth", ""))),
        "id_type": (getattr(kyc_info, "document_type", None) if kyc_info else None) or prefs.get("id_type", "passport"),
        "id_number": (getattr(kyc_info, "document_number", None) if kyc_info else None) or prefs.get("id_number", ""),
        "kyc_rejection_reason": getattr(kyc_info, "rejection_reason", None) if kyc_info else None,
        "ssn": (getattr(kyc_info, "ssn", None) if kyc_info else None) or prefs.get("ssn", ""),
        "employer": prefs.get("employer", ""),
        "job_title": prefs.get("job_title") or prefs.get("occupation", ""),
        "occupation": prefs.get("occupation") or prefs.get("job_title", ""),
        "industry": prefs.get("industry", ""),
        "annual_income": prefs.get("annual_income") or prefs.get("income_range", ""),
        "income_range": prefs.get("income_range") or prefs.get("annual_income", ""),
        "profile_picture_url": prefs.get("profile_picture_url") or prefs.get("avatar_url") or getattr(current_user, "profile_picture_url", None),
    }


@router.put("/profile", response_model=dict)
async def update_user_profile(
    payload: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Update current user's personal & employment profile information."""
    try:
        if payload.get("full_name") is not None:
            current_user.full_name = str(payload["full_name"]).strip()
        if payload.get("account_type") is not None:
            current_user.account_type = str(payload["account_type"]).strip()
        db_session.add(current_user)

        us_res = await db_session.execute(select(UserSettings).filter(UserSettings.user_id == current_user.id))
        user_settings = us_res.scalars().first()
        if not user_settings:
            user_settings = UserSettings(user_id=current_user.id, preferences="{}")
            db_session.add(user_settings)
            await db_session.flush()

        phone_val = payload.get("phone_number") if payload.get("phone_number") is not None else payload.get("phone")
        if phone_val is not None:
            user_settings.phone_number = str(phone_val).strip()
        addr_val = payload.get("address") if payload.get("address") is not None else payload.get("street_address")
        if addr_val is not None:
            user_settings.address = str(addr_val).strip()

        prefs = {}
        if user_settings.preferences:
            try:
                prefs = json.loads(user_settings.preferences)
            except Exception:
                prefs = {}

        alias_pairs = [
            ("phone_number", "phone"),
            ("address", "street_address"),
            ("postal_code", "zip_code"),
            ("country", "nationality"),
            ("job_title", "occupation"),
            ("annual_income", "income_range"),
        ]
        for canonical, alias in alias_pairs:
            val = payload.get(canonical) if payload.get(canonical) is not None else payload.get(alias)
            if val is not None:
                prefs[canonical] = val
                prefs[alias] = val

        for key in ("city", "state", "date_of_birth", "employer", "industry"):
            if key in payload and payload[key] is not None:
                prefs[key] = payload[key]

        user_settings.preferences = json.dumps(prefs)
        db_session.add(user_settings)
        await db_session.commit()
        return await get_user_profile(db_session=db_session, current_user=current_user)
    except Exception as e:
        await db_session.rollback()
        raise HTTPException(status_code=400, detail=f"Failed to update profile: {str(e)}")


@router.get("/dashboard", response_model=dict)
async def get_user_dashboard_data(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Get dashboard summary data (balance, investments, loans, recent transactions)."""
    try:
        # Cache user data IMMEDIATELY before any async operations
        # This prevents lazy loading issues
        user_data = {
            "id": current_user.id,
            "email": current_user.email or "",
            "full_name": current_user.full_name or "",
            "account_number": current_user.account_number or ""
        }
        user_id = current_user.id
        
        # Get recent transactions, deposits, loans, investments
        try:
            transactions = await get_user_transactions(db_session, user_id, skip=0, limit=5)
        except Exception as txn_error:
            import logging
            logging.error(f"Error getting transactions: {txn_error}")
            transactions = []
        
        try:
            deposits = await get_user_deposits(db_session, user_id)
        except Exception as dep_error:
            import logging
            logging.error(f"Error getting deposits: {dep_error}")
            deposits = []
        
        try:
            loans = await get_user_loans(db_session, user_id)
        except Exception as loan_error:
            import logging
            logging.error(f"Error getting loans: {loan_error}")
            loans = []
        
        try:
            investments = await get_user_investments(db_session, user_id)
        except Exception as inv_error:
            import logging
            logging.error(f"Error getting investments: {inv_error}")
            investments = []
        
        # Get user's primary account(s) - Single source of truth: Query by user_id only
        accounts_list = []
        total_balance = 0.0
        try:
            result = await db_session.execute(
                select(Account).filter(Account.owner_id == user_id)
            )
            user_accounts = result.scalars().all()
            
            if user_accounts:
                for account in user_accounts:
                    # Rule: Balance must NEVER be NULL; convert Numeric/Decimal to float safely
                    account_balance = float(account.balance) if account.balance is not None else 0.0
                    total_balance += account_balance
                    accounts_list.append({
                        "id": account.id,
                        "account_number": account.account_number,
                        "account_type": account.account_type,
                        "balance": account_balance,
                        "currency": account.currency or "USD",
                        "status": "active",
                        "created_at": account.created_at.isoformat() if account.created_at else None
                    })
        except Exception as acc_error:
            import logging
            logging.error(f"Error getting accounts: {acc_error}")
            accounts_list = []
            total_balance = 0.0
        
        # Calculate summary metrics
        active_investments = len([i for i in investments if i.status == "active"]) if investments else 0
        active_loans = len([l for l in loans if l.status == "active"]) if loans else 0
        total_deposits = sum(float(d.amount or 0.0) for d in deposits) if deposits else 0.0
        
        # Build transactions list while objects are still in session
        transactions_list = []
        try:
            for t in transactions:
                if t.created_at:
                    created_at_str = t.created_at.isoformat()
                else:
                    created_at_str = None
                transactions_list.append({
                    "id": t.id,
                    "amount": t.amount,
                    "type": getattr(t, "transaction_type", None),
                    "status": t.status,
                    "created_at": created_at_str
                })
        except Exception as txn_fmt_error:
            import logging
            logging.error(f"Error formatting transactions: {txn_fmt_error}")
            transactions_list = []
        
        return {
            "user": user_data,
            "balance": total_balance,
            "accounts": accounts_list,
            "deposits": {
                "total_amount": total_deposits,
                "count": len(deposits) if deposits else 0
            },
            "active_investments": active_investments,
            "active_loans": active_loans,
            "recent_transactions": transactions_list
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


# TRANSACTIONS
@router.get("/transactions", response_model=List[PydanticTransaction])
async def get_user_txn_list(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    skip: int = 0,
    limit: int = 100
):
    """Get user's transactions."""
    transactions = await get_user_transactions(db_session, current_user.id, skip=skip, limit=limit)
    return transactions


# CARDS
@router.get("/cards", response_model=List[PydanticCard])
async def get_user_cards_list(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    skip: int = 0,
    limit: int = 100
):
    """Get user's cards."""
    cards = await get_user_cards(db_session, current_user.id, skip=skip, limit=limit)
    return cards


@router.get("/cards/{card_id}", response_model=PydanticCard)
async def get_user_card_detail(
    card_id: int,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user)
):
    """Get a specific card."""
    from crud import get_card
    card = await get_card(db_session, card_id)
    if not card or card.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Card not found")
    return card


# Unified PUT /cards/{card_id}/status endpoint is defined below (supports active, frozen, blocked, inactive)


# DEPOSITS
@router.get("/deposits", response_model=List[PydanticDeposit])
async def get_user_deposits_list(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    skip: int = 0,
    limit: int = 100
):
    """Get user's deposits."""
    deposits = await get_user_deposits(db_session, current_user.id, skip=skip, limit=limit)
    return deposits


@router.get("/deposits/{deposit_id}", response_model=PydanticDeposit)
async def get_user_deposit_detail(
    deposit_id: int,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user)
):
    """Get a specific deposit."""
    from crud import get_deposit
    deposit = await get_deposit(db_session, deposit_id)
    if not deposit or deposit.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Deposit not found")
    return deposit


# LOANS
@router.get("/loans", response_model=List[PydanticLoan])
async def get_user_loans_list(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    skip: int = 0,
    limit: int = 100
):
    """Get user's loans."""
    loans = await get_user_loans(db_session, current_user.id, skip=skip, limit=limit)
    return loans


# REMOVED: Duplicate old loan creation endpoint - replaced by unified POST endpoint below


@router.get("/loans/{loan_id}", response_model=PydanticLoan)
async def get_user_loan_detail(
    loan_id: int,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user)
):
    """Get a specific loan."""
    from crud import get_loan
    loan = await get_loan(db_session, loan_id)
    if not loan or loan.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Loan not found")
    return loan


# INVESTMENTS
@router.get("/investments", response_model=List[PydanticInvestment])
async def get_user_investments_list(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    skip: int = 0,
    limit: int = 100
):
    """Get user's investments."""
    investments = await get_user_investments(db_session, current_user.id, skip=skip, limit=limit)
    return investments


@router.get("/investments/{investment_id}", response_model=PydanticInvestment)
async def get_user_investment_detail(
    investment_id: int,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user)
):
    """Get a specific investment."""
    from crud import get_investment
    investment = await get_investment(db_session, investment_id)
    if not investment or investment.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Investment not found")
    return investment


# ============= ENHANCED OPERATIONS FOR DEPOSITS, LOANS, CARDS, INVESTMENTS & TRANSFERS =============

from fastapi import Request, UploadFile, File, Form, Body
from typing import Optional
from decimal import Decimal
import uuid
import os
from pathlib import Path as _Path
from models import Deposit, Loan, Investment, Card, Transaction

# Official Bank Product Rate Tables (Users cannot invent their own rates)
BANK_DEPOSIT_APY_TIERS = {
    ("savings", 6): 3.50,
    ("savings", 12): 3.75,
    ("savings", 24): 4.00,
    ("savings", 36): 4.25,
    ("fixed", 6): 4.25,
    ("fixed", 12): 4.75,
    ("fixed", 24): 5.10,
    ("fixed", 36): 5.50,
    ("recurring", 6): 4.00,
    ("recurring", 12): 4.50,
    ("recurring", 24): 4.85,
    ("recurring", 36): 5.20,
    ("recurring_savings", 6): 4.00,
    ("recurring_savings", 12): 4.50,
    ("recurring_savings", 24): 4.85,
    ("recurring_savings", 36): 5.20,
}

BANK_LOAN_APR_TIERS = {
    "personal": 8.50,
    "auto": 6.20,
    "home": 5.40,
    "mortgage": 5.40,
    "student": 4.80,
    "business": 7.90,
}

BANK_INVESTMENT_RETURN_TIERS = {
    "stocks": 8.50,
    "bonds": 5.20,
    "bond": 5.20,
    "mutual_funds": 7.00,
    "mutual_fund": 7.00,
    "etf": 7.50,
    "real_estate": 6.80,
    "crypto": 11.00,
    "term_deposit": 4.80,
    "commodities": 6.00,
}


async def _get_or_create_primary_account(db_session: AsyncSession, user: User) -> Account:
    result = await db_session.execute(
        select(Account).where(Account.owner_id == user.id).order_by(Account.balance.desc(), Account.id.asc())
    )
    account = result.scalars().first()
    if not account:
        acct_num = user.account_number or f"FNZ{user.id:08d}"
        account = Account(
            account_number=acct_num,
            account_type="checking",
            balance=Decimal("0.00"),
            currency="USD",
            owner_id=user.id,
            status="active",
            kyc_level="basic",
        )
        db_session.add(account)
        await db_session.flush()
    return account


@router.get("/product-rates")
async def get_bank_product_rates():
    """Return official bank-set APY/APR tiers for deposits, loans, and investments."""
    return {
        "deposit_apy": {f"{k[0]}_{k[1]}m": v for k, v in BANK_DEPOSIT_APY_TIERS.items()},
        "loan_apr": BANK_LOAN_APR_TIERS,
        "investment_return": BANK_INVESTMENT_RETURN_TIERS,
    }


def _require_kyc_approved(current_user: User) -> None:
    """Enforce email verification AND KYC verification before allowing live banking operations for non-admin customers."""
    if getattr(current_user, "is_admin", False):
        return
    if not bool(getattr(current_user, "is_verified", False)):
        raise HTTPException(
            status_code=403,
            detail="Email verification is required before performing this banking operation. Please verify your email at /verify-email.",
        )
    kyc_st = (getattr(current_user, "kyc_status", "") or "not_started").strip().lower()
    if kyc_st != "approved":
        raise HTTPException(
            status_code=403,
            detail=f"Identity verification (KYC) approval is required before performing this banking operation (current status: {kyc_st}).",
        )


async def _record_ledger_entry(
    db_session: SessionDep,
    txn: Transaction,
    user_id: int,
    entry_type: str,
    amount: Decimal,
    description: str,
    reference_number: Optional[str] = None,
    source_user_id: Optional[int] = None,
    destination_user_id: Optional[int] = None,
):
    """Write a posted Ledger row so BalanceServiceLedger stays in sync with Account.balance."""
    from models import Ledger
    await db_session.flush()
    entry = Ledger(
        user_id=user_id,
        entry_type=entry_type,
        amount=Decimal(str(round(float(amount), 2))),
        transaction_id=txn.id,
        source_user_id=source_user_id,
        destination_user_id=destination_user_id,
        description=(description or "")[:250],
        reference_number=(reference_number or "")[:95] if reference_number else None,
        status="posted",
        posted_at=datetime.now(timezone.utc),
    )
    db_session.add(entry)
    return entry


@router.post("/deposits/{deposit_id}/withdraw", response_model=dict)
async def withdraw_from_deposit(
    deposit_id: int,
    request: Request,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    amount: Optional[float] = None,
):
    """Withdraw funds from a deposit vault back into the user's primary checking/savings account."""
    _require_kyc_approved(current_user)
    from crud import get_deposit

    if amount is None:
        try:
            body = await request.json()
            if isinstance(body, dict) and body.get("amount") is not None:
                amount = float(body["amount"])
        except Exception:
            amount = None

    dep_res = await db_session.execute(
        select(Deposit).where(Deposit.id == deposit_id, Deposit.user_id == current_user.id).with_for_update()
    )
    deposit = dep_res.scalar_one_or_none()
    if not deposit:
        raise HTTPException(status_code=404, detail="Deposit not found")

    dep_status = (deposit.status or "").lower()
    if dep_status not in ("active", "matured", "completed"):
        raise HTTPException(status_code=400, detail=f"Deposit is '{deposit.status}' and cannot be withdrawn")

    current_bal = float(deposit.current_balance if deposit.current_balance is not None else deposit.amount or 0)
    if amount is None:
        amount = current_bal

    if not math.isfinite(float(amount)) or float(amount) <= 0:
        raise HTTPException(status_code=400, detail="Withdrawal amount must be a finite number greater than 0")
    amount = round(float(amount), 2)

    if current_bal < amount:
        raise HTTPException(status_code=400, detail=f"Insufficient deposit balance (${current_bal:,.2f} available)")

    # Deduct from deposit vault
    new_dep_bal = round(current_bal - amount, 2)
    deposit.current_balance = Decimal(str(new_dep_bal))
    if new_dep_bal <= 0:
        deposit.status = "withdrawn"
    db_session.add(deposit)

    # Credit back to user's locked primary bank account
    primary_cand = await _get_or_create_primary_account(db_session, current_user)
    acc_res = await db_session.execute(select(Account).where(Account.id == primary_cand.id).with_for_update())
    account = acc_res.scalar_one()
    acct_bal = float(account.balance or 0)
    account.balance = Decimal(str(round(acct_bal + amount, 2)))
    db_session.add(account)

    # Record Transaction on ledger
    txn = Transaction(
        user_id=current_user.id,
        account_id=account.id,
        amount=Decimal(str(round(float(amount), 2))),
        transaction_type="deposit_withdrawal",
        direction="credit",
        status="completed",
        description=f"Withdrawal from Deposit #{deposit.id} to Account {account.account_number}",
        reference_number=f"DEPW-{uuid.uuid4().hex[:10].upper()}",
        kyc_status_at_time=current_user.kyc_status,
    )
    db_session.add(txn)
    await _record_ledger_entry(
        db_session,
        txn=txn,
        user_id=current_user.id,
        entry_type="credit",
        amount=txn.amount,
        description=txn.description,
        reference_number=txn.reference_number,
        destination_user_id=current_user.id,
    )

    await db_session.commit()
    await db_session.refresh(deposit)

    return {
        "success": True,
        "message": f"${amount:,.2f} withdrawn from Deposit #{deposit.id} and credited to your account ({account.account_number})",
        "new_balance": float(deposit.current_balance or 0),
        "account_balance": float(account.balance or 0),
        "deposit": {
            "id": deposit.id,
            "amount": float(deposit.amount or 0),
            "current_balance": float(deposit.current_balance or 0),
            "balance": float(deposit.current_balance or 0),
            "interest_earned": max(0.0, float(deposit.current_balance or 0) - float(deposit.amount or 0)),
            "status": deposit.status,
        },
    }


@router.post("/loans/request", response_model=dict)
async def request_loan(
    request: Request,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    amount: Optional[float] = None,
    term_months: Optional[int] = None,
    interest_rate: Optional[float] = None,
    purpose: Optional[str] = None,
    loan_type: Optional[str] = "personal",
):
    """Submit a loan request using official bank APR tiers."""
    _require_kyc_approved(current_user)
    if amount is None:
        try:
            body = await request.json()
            amount = float(body.get("amount", 0))
            term_months = int(body.get("term_months", 12))
            loan_type = body.get("loan_type", "personal")
            purpose = body.get("purpose", f"{loan_type} loan")
        except Exception:
            pass

    if not amount or amount <= 0:
        raise HTTPException(status_code=400, detail="Loan amount must be greater than 0")
    term_months = int(term_months or 12)
    ltype = (loan_type or "personal").lower()
    rate = BANK_LOAN_APR_TIERS.get(ltype, 8.50)

    monthly_rate = rate / 100 / 12
    monthly_payment = (amount * monthly_rate) / (1 - (1 + monthly_rate) ** (-term_months)) if monthly_rate > 0 else (amount / term_months)

    loan = Loan(
        user_id=current_user.id,
        loan_type=ltype,
        amount=Decimal(str(round(amount, 2))),
        interest_rate=Decimal(str(rate)),
        term_months=term_months,
        monthly_payment=Decimal(str(round(monthly_payment, 2))),
        remaining_balance=Decimal(str(round(amount, 2))),
        paid_amount=Decimal("0.00"),
        status="pending",
        purpose=purpose or f"{ltype.title()} Loan",
    )
    db_session.add(loan)
    await db_session.commit()
    await db_session.refresh(loan)

    return {
        "success": True,
        "message": "Loan application submitted for underwriting review",
        "loan_id": loan.id,
        "amount": float(loan.amount),
        "interest_rate": float(loan.interest_rate),
        "monthly_payment": float(loan.monthly_payment),
        "term_months": loan.term_months,
        "status": loan.status,
    }


@router.post("/loans/{loan_id}/approve", response_model=dict)
async def approve_loan(
    loan_id: int,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Approve a loan request and disburse principal to user's account (admin only)."""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required to approve loans")
    from crud import get_loan

    loan_res = await db_session.execute(select(Loan).where(Loan.id == loan_id).with_for_update())
    loan = loan_res.scalar_one_or_none()
    if not loan:
        raise HTTPException(status_code=404, detail="Loan not found")
    if (loan.status or "").lower() not in ("pending", "approved"):
        raise HTTPException(status_code=400, detail=f"Loan is already '{loan.status}' and cannot be re-approved")

    loan.status = "active"
    loan.approved_at = datetime.utcnow()
    if loan.remaining_balance is None or float(loan.remaining_balance or 0) <= 0:
        loan.remaining_balance = loan.amount
    db_session.add(loan)

    # Disburse loan principal into borrower's primary account (idempotency check)
    existing_disb = await db_session.execute(
        select(Transaction.id).where(
            Transaction.user_id == loan.user_id,
            Transaction.transaction_type == "loan_disbursement",
            (Transaction.reference_number.like(f"LOAN-DISB-{loan.id}%")) | (Transaction.reference_number.like(f"LNDS-{loan.id}-%")),
        )
    )
    borrower_res = await db_session.execute(select(User).where(User.id == loan.user_id))
    borrower = borrower_res.scalar_one_or_none()
    if borrower and existing_disb.scalar_one_or_none() is None:
        acct_cand = await _get_or_create_primary_account(db_session, borrower)
        acct_res = await db_session.execute(select(Account).where(Account.id == acct_cand.id).with_for_update())
        acct = acct_res.scalar_one()
        acct.balance = Decimal(str(round(float(acct.balance or 0) + float(loan.amount or 0), 2)))
        db_session.add(acct)
        txn = Transaction(
            user_id=borrower.id,
            account_id=acct.id,
            amount=Decimal(str(loan.amount)),
            transaction_type="loan_disbursement",
            direction="credit",
            status="completed",
            description=f"Loan #{loan.id} Disbursement ({loan.loan_type})",
            reference_number=f"LNDS-{loan.id}-{uuid.uuid4().hex[:6].upper()}",
            kyc_status_at_time=borrower.kyc_status,
        )
        db_session.add(txn)
        await _record_ledger_entry(
            db_session,
            txn=txn,
            user_id=borrower.id,
            entry_type="credit",
            amount=txn.amount,
            description=txn.description,
            reference_number=txn.reference_number,
            destination_user_id=borrower.id,
        )
        try:
            from models import Notification as DBNotification
            db_session.add(DBNotification(
                user_id=borrower.id,
                title="Loan Approved & Disbursed",
                message=f"Your {loan.loan_type or 'loan'} (#{loan.id}) for ${float(loan.amount or 0):,.2f} has been approved and credited to account {acct.account_number}.",
                notification_type="transaction",
                is_read=False,
            ))
        except Exception:
            pass

    await db_session.commit()
    await db_session.refresh(loan)

    return {
        "success": True,
        "message": "Loan approved and disbursed to borrower account",
        "loan": {
            "id": loan.id,
            "amount": float(loan.amount),
            "monthly_payment": float(loan.monthly_payment),
            "status": loan.status,
        },
    }


@router.post("/loans/{loan_id}/payment", response_model=dict)
async def make_loan_payment(
    loan_id: int,
    request: Request,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    amount: Optional[float] = None,
):
    """Make a loan repayment by deducting from the user's primary checking/savings account."""
    from crud import get_loan

    if amount is None:
        try:
            body = await request.json()
            amount = float(body.get("amount", 0))
        except Exception:
            amount = 0.0

    if amount is None or not math.isfinite(float(amount)) or float(amount) <= 0:
        raise HTTPException(status_code=400, detail="Payment amount must be a finite number greater than 0")
    amount = round(float(amount), 2)

    loan_res = await db_session.execute(
        select(Loan).where(Loan.id == loan_id, Loan.user_id == current_user.id).with_for_update()
    )
    loan = loan_res.scalar_one_or_none()
    if not loan:
        raise HTTPException(status_code=404, detail="Loan not found")

    if loan.status not in ("active", "approved"):
        raise HTTPException(status_code=400, detail=f"Loan is currently '{loan.status}' and cannot accept payments yet")

    rem = float(loan.remaining_balance if loan.remaining_balance is not None else loan.amount or 0)
    if amount > rem:
        amount = rem

    # Verify and deduct from user's locked primary account balance
    primary_cand = await _get_or_create_primary_account(db_session, current_user)
    acc_res = await db_session.execute(select(Account).where(Account.id == primary_cand.id).with_for_update())
    account = acc_res.scalar_one()
    if (getattr(account, "status", "active") or "active").lower() in ("frozen", "suspended", "closed", "locked"):
        raise HTTPException(status_code=403, detail=f"Account {account.account_number} is currently {account.status}.")
    acct_bal = float(account.balance or 0)
    if acct_bal < amount:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient account balance (${acct_bal:,.2f} available) to make ${amount:,.2f} loan payment",
        )

    account.balance = Decimal(str(round(acct_bal - amount, 2)))
    db_session.add(account)

    new_rem = round(rem - amount, 2)
    new_paid = round(float(loan.paid_amount or 0) + amount, 2)
    loan.remaining_balance = Decimal(str(new_rem))
    loan.paid_amount = Decimal(str(new_paid))
    if new_rem <= 0:
        loan.status = "paid"
    db_session.add(loan)

    # Sync next pending LoanPaymentSchedule installment & LoanHistory
    try:
        from models import LoanPaymentSchedule, LoanHistory
        sched_res = await db_session.execute(
            select(LoanPaymentSchedule)
            .where(LoanPaymentSchedule.loan_id == loan.id, LoanPaymentSchedule.payment_status != "paid")
            .order_by(LoanPaymentSchedule.scheduled_date.asc())
        )
        next_sched = sched_res.scalars().first()
        if next_sched:
            next_sched.paid_amount = float(next_sched.paid_amount or 0) + float(amount)
            next_sched.paid_date = datetime.utcnow()
            next_sched.payment_status = "paid" if next_sched.paid_amount >= float(next_sched.scheduled_amount or 0) else "partial"
            db_session.add(next_sched)
        db_session.add(LoanHistory(
            loan_id=loan.id,
            change_type="payment",
            amount=float(amount),
            previous_status="active",
            new_status=loan.status,
            notes=f"Borrower repayment of ${amount:,.2f} from account {account.account_number}",
        ))
    except Exception:
        pass

    txn = Transaction(
        user_id=current_user.id,
        account_id=account.id,
        amount=Decimal(str(round(amount, 2))),
        transaction_type="loan_repayment",
        direction="debit",
        status="completed",
        description=f"Loan #{loan.id} Repayment ({loan.loan_type or 'Loan'})",
        reference_number=f"LNPY-{uuid.uuid4().hex[:10].upper()}",
        kyc_status_at_time=current_user.kyc_status,
    )
    db_session.add(txn)
    await _record_ledger_entry(
        db_session,
        txn=txn,
        user_id=current_user.id,
        entry_type="debit",
        amount=txn.amount,
        description=txn.description,
        reference_number=txn.reference_number,
        source_user_id=current_user.id,
    )
    try:
        from models import Notification as DBNotification
        db_session.add(DBNotification(
            user_id=current_user.id,
            title="Loan Payment Processed",
            message=f"Loan payment of ${amount:,.2f} for Loan #{loan.id} completed. Remaining balance: ${float(loan.remaining_balance or 0):,.2f}.",
            notification_type="transaction",
            is_read=False,
        ))
    except Exception:
        pass

    await db_session.commit()
    await db_session.refresh(loan)

    return {
        "success": True,
        "message": f"Loan payment of ${amount:,.2f} completed from account {account.account_number}",
        "payment_amount": float(amount),
        "remaining_balance": float(loan.remaining_balance or 0),
        "total_paid": float(loan.paid_amount or 0),
        "account_balance": float(account.balance or 0),
        "loan_status": loan.status,
    }


@router.get("/investments/{investment_id}/details", response_model=dict)
async def get_investment_details(
    investment_id: int,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Get detailed investment information including returns and performance."""
    from crud import get_investment

    investment = await get_investment(db_session, investment_id)
    if not investment or investment.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Investment not found")

    created_naive = investment.created_at.replace(tzinfo=None) if investment.created_at else datetime.utcnow()
    days_invested = max(0, (datetime.utcnow() - created_naive).days)
    amt = float(investment.amount or 0)
    rate = float(investment.annual_return_rate or 0)
    interest_earned = float(investment.interest_earned or 0)
    expected_interest = (amt * rate / 100.0) * (days_invested / 365.0)

    return {
        "investment_id": investment.id,
        "type": investment.investment_type,
        "amount_invested": amt,
        "current_value": float(investment.current_value or amt),
        "interest_earned": interest_earned,
        "expected_interest": round(expected_interest, 2),
        "annual_return_rate": f"{rate}%",
        "total_return": round(interest_earned + expected_interest, 2),
        "days_invested": days_invested,
        "purpose": investment.purpose,
        "status": investment.status,
        "maturity_date": investment.maturity_date.isoformat() if investment.maturity_date else None,
    }


@router.post("/cards/{card_id}/balance", response_model=dict)
async def update_card_balance(
    card_id: int,
    amount: float,
    transaction_type: str,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Transfer funds between user's primary bank account and their card balance atomically."""
    from models import Card, AccountHold
    if not math.isfinite(amount) or amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be a finite positive number greater than $0.00")
    if amount > 100000.0:
        raise HTTPException(status_code=400, detail="Single card balance transfer limit is $100,000.00")

    amt_dec = Decimal(str(round(amount, 2)))
    if amt_dec <= Decimal("0.00"):
        raise HTTPException(status_code=400, detail="Amount must be at least $0.01")

    card_res = await db_session.execute(
        select(Card).where(Card.id == card_id, Card.user_id == current_user.id).with_for_update()
    )
    card = card_res.scalar_one_or_none()
    if not card:
        raise HTTPException(status_code=404, detail="Card not found")

    primary_acc = await _get_or_create_primary_account(db_session, current_user)
    acc_res = await db_session.execute(
        select(Account).where(Account.id == primary_acc.id, Account.owner_id == current_user.id).with_for_update()
    )
    account = acc_res.scalar_one_or_none() or primary_acc
    if (getattr(account, "status", "active") or "active").lower() in ("frozen", "suspended", "closed", "locked"):
        raise HTTPException(status_code=403, detail=f"Account {account.account_number} is {account.status}")

    hold_res = await db_session.execute(
        select(AccountHold).where(AccountHold.account_id == account.id, AccountHold.released_at == None)
    )
    if hold_res.scalars().first():
        raise HTTPException(status_code=403, detail="Account has an active hold")

    acct_bal = Decimal(str(round(float(account.balance or 0), 2)))
    card_bal = Decimal(str(round(float(card.balance or 0), 2)))
    tx_type_norm = (transaction_type or "").strip().lower()
    ref_num = f"CARD-{uuid.uuid4().hex[:10].upper()}"

    if tx_type_norm == "deposit":
        if acct_bal < amt_dec:
            raise HTTPException(status_code=400, detail=f"Insufficient account balance (${float(acct_bal):,.2f})")
        account.balance = acct_bal - amt_dec
        card.balance = card_bal + amt_dec
        action = "loaded onto"
        ledger_dir = "debit"
    elif tx_type_norm == "withdrawal":
        if card_bal < amt_dec:
            raise HTTPException(status_code=400, detail="Insufficient card balance")
        card.balance = card_bal - amt_dec
        account.balance = acct_bal + amt_dec
        action = "transferred to account from"
        ledger_dir = "credit"
    else:
        raise HTTPException(status_code=400, detail="Invalid transaction type")

    txn = Transaction(
        user_id=current_user.id,
        account_id=account.id,
        amount=amt_dec,
        transaction_type=f"card_{tx_type_norm}",
        direction=ledger_dir,
        status="completed",
        description=f"Card #{card.id} balance {tx_type_norm}",
        reference_number=ref_num,
        kyc_status_at_time=getattr(current_user, "kyc_status", "approved"),
    )
    db_session.add(txn)
    db_session.add(account)
    db_session.add(card)
    await db_session.flush()
    await _record_ledger_entry(
        db_session,
        txn=txn,
        user_id=current_user.id,
        entry_type=ledger_dir,
        amount=amt_dec,
        description=txn.description,
        reference_number=ref_num,
        source_user_id=current_user.id if ledger_dir == "debit" else None,
        destination_user_id=current_user.id if ledger_dir == "credit" else None,
    )
    await db_session.commit()
    await db_session.refresh(card)
    return {
        "success": True,
        "message": f"${float(amt_dec):.2f} {action} card",
        "card_id": card.id,
        "new_balance": float(card.balance),
        "account_balance": float(account.balance),
        "transaction_type": transaction_type,
        "card_status": card.status,
        "reference_number": ref_num,
    }


# ===== SECURITY & SETTINGS ENDPOINTS =====

@router.post("/change-password")
async def change_password(
    password_data: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Change user password."""
    from auth_utils import verify_password, get_password_hash

    old_password = password_data.get("old_password")
    new_password = password_data.get("new_password")
    confirm_password = password_data.get("confirm_password", new_password)

    if new_password != confirm_password:
        raise HTTPException(status_code=400, detail="New passwords do not match")
    if not new_password or len(new_password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    if not verify_password(old_password, current_user.hashed_password):
        raise HTTPException(status_code=400, detail="Old password is incorrect")

    current_user.hashed_password = get_password_hash(new_password)
    db_session.add(current_user)
    try:
        from deps import revoke_all_user_sessions
        from models import Notification as DBNotification
        await revoke_all_user_sessions(db_session, current_user.id)
        db_session.add(DBNotification(
            user_id=current_user.id,
            title="Security Alert: Password Changed",
            message="Your account password was changed. All other active sessions have been signed out.",
            notification_type="security",
            is_read=False,
        ))
    except Exception:
        pass
    await db_session.commit()

    return {"success": True, "message": "Password changed successfully"}


@router.post("/enable-2fa")
async def enable_2fa(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Enable two-factor authentication."""
    try:
        import pyotp
        secret_key = pyotp.random_base32()
    except ImportError:
        import secrets as _secrets
        secret_key = _secrets.token_hex(20).upper()[:32]
    from mfa_service import MFAService
    current_user.mfa_secret = MFAService.encrypt_secret(secret_key)
    current_user.mfa_enabled = True
    db_session.add(current_user)
    await db_session.commit()
    return {
        "success": True,
        "message": "2FA enabled successfully",
        "secret_key": secret_key,
    }


@router.get("/login-history")
async def get_login_history(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    limit: int = 50,
):
    from models import AuditLog
    safe_lim = max(1, min(int(limit or 50), 100))
    res = await db_session.execute(
        select(AuditLog)
        .where(AuditLog.user_id == current_user.id)
        .order_by(desc(AuditLog.created_at))
        .limit(safe_lim)
    )
    rows = res.scalars().all()
    history = [
        {
            "id": r.id,
            "action": getattr(r, "action_type", None) or "LOGIN",
            "status": getattr(r, "status", "success"),
            "details": getattr(r, "details", ""),
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
    return {"login_history": history}


@router.get("/trusted-devices")
async def get_trusted_devices(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    from models import DeviceFingerprint
    res = await db_session.execute(
        select(DeviceFingerprint)
        .where(DeviceFingerprint.user_id == current_user.id)
        .order_by(desc(DeviceFingerprint.last_used))
    )
    rows = res.scalars().all()
    devices = [
        {
            "id": d.id,
            "device_id": d.device_id,
            "ip_address": getattr(d, "ip_address", None),
            "user_agent": getattr(d, "user_agent", None),
            "last_used": d.last_used.isoformat() if getattr(d, "last_used", None) else None,
        }
        for d in rows
    ]
    return {"trusted_devices": devices}


@router.delete("/trusted-devices/{device_id}")
async def remove_trusted_device(
    device_id: int,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    from models import DeviceFingerprint
    res = await db_session.execute(
        select(DeviceFingerprint).where(
            DeviceFingerprint.id == device_id,
            DeviceFingerprint.user_id == current_user.id,
        )
    )
    dev = res.scalar_one_or_none()
    if not dev:
        raise HTTPException(status_code=404, detail="Trusted device not found")
    await db_session.delete(dev)
    await db_session.commit()
    return {"success": True, "message": "Device removed successfully"}


@router.post("/trusted-devices/clear-all")
async def clear_all_trusted_devices(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    from models import DeviceFingerprint
    await db_session.execute(
        delete(DeviceFingerprint).where(DeviceFingerprint.user_id == current_user.id)
    )
    await db_session.commit()
    return {"success": True, "message": "All trusted devices cleared"}


@router.get("/security-questions")
async def get_security_questions(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    result = await db_session.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings_row = result.scalar_one_or_none()
    if settings_row and settings_row.preferences:
        try:
            prefs = json.loads(settings_row.preferences)
            raw_questions = prefs.get("security_questions", [])
            questions_only = [{"question": q["question"]} for q in raw_questions]
            return {
                "security_questions": questions_only,
                "has_security_questions": bool(questions_only),
            }
        except (json.JSONDecodeError, KeyError):
            pass
    return {"security_questions": [], "has_security_questions": False}


@router.post("/security-questions")
async def set_security_questions(
    questions_data: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    from auth_utils import get_password_hash

    questions = questions_data.get("questions", [])
    if not questions:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="No questions provided",
        )

    hashed_questions = [
        {"question": q["question"], "answer_hash": get_password_hash(str(q["answer"]))}
        for q in questions
    ]

    result = await db_session.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings_row = result.scalar_one_or_none()
    if settings_row is None:
        settings_row = UserSettings(user_id=current_user.id)
        db_session.add(settings_row)

    try:
        prefs = json.loads(settings_row.preferences) if settings_row.preferences else {}
    except json.JSONDecodeError:
        prefs = {}
    prefs["security_questions"] = hashed_questions
    settings_row.preferences = json.dumps(prefs)

    await db_session.commit()
    return {"success": True, "message": "Security questions updated successfully"}


@router.get("/notification-preferences")
async def get_notification_preferences(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    result = await db_session.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings_row = result.scalar_one_or_none()

    prefs_extra = {
        "push_notifications": True,
        "transaction_alerts": True,
        "security_alerts": True,
        "marketing_emails": False,
    }
    if settings_row and settings_row.preferences:
        try:
            stored = json.loads(settings_row.preferences)
            prefs_extra.update({k: stored[k] for k in prefs_extra if k in stored})
        except json.JSONDecodeError:
            pass

    return {
        "email_notifications": settings_row.email_notifications if settings_row else True,
        "sms_notifications": settings_row.sms_notifications if settings_row else False,
        **prefs_extra,
    }


@router.put("/notification-preferences")
async def update_notification_preferences(
    prefs: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    result = await db_session.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings_row = result.scalar_one_or_none()
    if settings_row is None:
        settings_row = UserSettings(user_id=current_user.id)
        db_session.add(settings_row)

    if "email_notifications" in prefs:
        settings_row.email_notifications = bool(prefs["email_notifications"])
    if "sms_notifications" in prefs:
        settings_row.sms_notifications = bool(prefs["sms_notifications"])

    extra_keys = ("push_notifications", "transaction_alerts", "security_alerts", "marketing_emails")
    try:
        stored_prefs = json.loads(settings_row.preferences) if settings_row.preferences else {}
    except json.JSONDecodeError:
        stored_prefs = {}
    for key in extra_keys:
        if key in prefs:
            stored_prefs[key] = bool(prefs[key])
    settings_row.preferences = json.dumps(stored_prefs)

    await db_session.commit()
    return {"success": True, "message": "Notification preferences updated successfully"}


# ===== DASHBOARD & ACCOUNT SUPPORT ENDPOINTS =====

@router.get("/balance")
async def get_user_balance(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    result = await db_session.execute(
        select(Account).filter(Account.owner_id == current_user.id)
    )
    user_accounts = result.scalars().all()
    total_balance = sum(float(a.balance) if a.balance is not None else 0.0 for a in user_accounts)
    return {
        "total_balance": round(total_balance, 2),
        "currency": "USD",
        "account_count": len(user_accounts),
        "last_updated": datetime.utcnow().isoformat(),
    }


@router.get("/accounts")
async def get_user_accounts(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    account = await _get_or_create_primary_account(db_session, current_user)
    await db_session.commit()
    result = await db_session.execute(
        select(Account).filter(Account.owner_id == current_user.id).order_by(Account.id.asc())
    )
    user_accounts = result.scalars().all()

    accounts_list = []
    for acc in user_accounts:
        acc_bal = float(acc.balance) if acc.balance is not None else 0.0
        acct_type = (acc.account_type or "checking").title()
        accounts_list.append({
            "id": acc.id,
            "name": f"{acct_type} ({acc.account_number})",
            "account_number": acc.account_number,
            "account_type": acc.account_type or "checking",
            "balance": acc_bal,
            "currency": acc.currency or "USD",
            "status": getattr(acc, "status", "active"),
            "created_at": acc.created_at.isoformat() if acc.created_at else None,
        })

    return {
        "accounts": accounts_list,
        "total": len(accounts_list),
    }


@router.get("/account-status")
async def get_user_account_status(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    is_suspended = not current_user.is_active if hasattr(current_user, "is_active") else False
    is_frozen = getattr(current_user, "is_frozen", False)
    return {
        "is_suspended": is_suspended,
        "suspension_reason": getattr(current_user, "suspension_reason", None),
        "is_frozen": is_frozen,
        "freeze_reason": getattr(current_user, "freeze_reason", None),
        "is_active": current_user.is_active if hasattr(current_user, "is_active") else True,
    }


@router.post("/close-account")
async def close_account(
    password_data: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    from auth_utils import verify_password
    password = password_data.get("password")
    if not verify_password(password, current_user.hashed_password):
        raise HTTPException(status_code=400, detail="Password is incorrect")
    return {
        "success": True,
        "message": "Account closure request submitted. Our compliance team will process it within 24 hours.",
    }


@router.post("/upload-profile-picture")
async def upload_profile_picture(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    file: Optional[UploadFile] = File(None),
):
    """Upload user's profile picture (validated via Pillow) and persist URL in UserSettings."""
    import io
    import uuid
    from PIL import Image, UnidentifiedImageError

    upload_dir = _Path("static") / "uploads" / "profile_pics"
    upload_dir.mkdir(parents=True, exist_ok=True)

    if file and file.filename:
        contents = await file.read()
        if not contents or len(contents) > 5 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Image must be non-empty and under 5 MB")
        try:
            with Image.open(io.BytesIO(contents)) as img:
                img.verify()
            with Image.open(io.BytesIO(contents)) as img2:
                fmt = (img2.format or "").upper()
        except (UnidentifiedImageError, Exception):
            raise HTTPException(status_code=400, detail="Invalid image file")
        ext_map = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}
        ext = ext_map.get(fmt)
        if not ext:
            raise HTTPException(status_code=400, detail="Unsupported image format")
        safe_name = f"user_{current_user.id}_{uuid.uuid4().hex[:12]}.{ext}"
        save_path = upload_dir / safe_name
        save_path.write_bytes(contents)
        public_url = f"/static/uploads/profile_pics/{safe_name}"
        from routers.account import encode_avatar_for_db
        avatar_b64, avatar_mime = encode_avatar_for_db(contents, ext)
    else:
        public_url = "/static/img/team-1.jpg"
        avatar_b64, avatar_mime = "", ""

    result = await db_session.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings_row = result.scalar_one_or_none()
    if settings_row is None:
        settings_row = UserSettings(user_id=current_user.id)
        db_session.add(settings_row)
    try:
        prefs = json.loads(settings_row.preferences) if settings_row.preferences else {}
    except Exception:
        prefs = {}
    prefs["avatar_url"] = public_url
    prefs["profile_picture_url"] = public_url
    if avatar_b64:
        prefs["profile_picture_data"] = avatar_b64
        prefs["profile_picture_mime"] = avatar_mime
    settings_row.preferences = json.dumps(prefs)
    await db_session.commit()

    return {
        "success": True,
        "message": "Profile picture uploaded successfully",
        "url": public_url,
        "picture_url": public_url,
    }


@router.get("/transactions/{transaction_id}/receipt")
async def get_transaction_receipt(
    transaction_id: int,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    txn = await get_user_transactions(db_session, current_user.id, limit=500)
    receipt_txn = next((t for t in txn if t.id == transaction_id), None)
    if not receipt_txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return {
        "transaction_id": receipt_txn.id,
        "reference_number": getattr(receipt_txn, "reference_number", f"TXN-{receipt_txn.id}"),
        "amount": float(receipt_txn.amount or 0),
        "type": getattr(receipt_txn, "transaction_type", "transfer"),
        "direction": getattr(receipt_txn, "direction", "debit"),
        "description": getattr(receipt_txn, "description", ""),
        "date": receipt_txn.created_at.isoformat() if receipt_txn.created_at else None,
        "status": receipt_txn.status,
    }


# ============= RECIPIENTS & TRANSFERS (DOMESTIC, P2P, INTERNATIONAL, BILL PAY) =============

@router.get("/recipients")
async def list_saved_recipients(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Get user's saved transfer recipients stored in UserSettings.preferences."""
    result = await db_session.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings_row = result.scalar_one_or_none()
    recipients = []
    if settings_row and settings_row.preferences:
        try:
            prefs = json.loads(settings_row.preferences)
            recipients = prefs.get("saved_recipients", [])
        except Exception:
            recipients = []
    return recipients


@router.post("/recipients")
async def add_saved_recipient(
    recipient_data: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Save a transfer recipient for quick reuse."""
    result = await db_session.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id).limit(1)
    )
    settings_row = result.scalars().first()
    if settings_row is None:
        settings_row = UserSettings(user_id=current_user.id)
        db_session.add(settings_row)
    try:
        prefs = json.loads(settings_row.preferences) if settings_row.preferences else {}
        if not isinstance(prefs, dict):
            prefs = {}
    except Exception:
        prefs = {}

    recipients = prefs.get("saved_recipients")
    if not isinstance(recipients, list):
        recipients = []
    new_rec = {
        "id": len(recipients) + 1,
        "name": (recipient_data.get("name") or recipient_data.get("recipient_name") or "Recipient").strip(),
        "email": (recipient_data.get("email") or "").strip(),
        "account_number": (recipient_data.get("account_number") or "").strip(),
        "routing_number": (recipient_data.get("routing_number") or "").strip(),
        "account_type": (recipient_data.get("account_type") or "checking").strip(),
        "bank_name": (recipient_data.get("bank_name") or "Finanza / Domestic Bank").strip(),
        "country": (recipient_data.get("country") or "US").strip(),
    }
    recipients.append(new_rec)
    prefs["saved_recipients"] = recipients
    settings_row.preferences = json.dumps(prefs)
    await db_session.commit()
    return {"success": True, "recipient": new_rec}


@router.get("/transfers")
async def list_user_transfers(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    limit: int = 50,
):
    """Return user's transfer history from the Transaction ledger."""
    result = await db_session.execute(
        select(Transaction)
        .where(Transaction.user_id == current_user.id)
        .order_by(Transaction.created_at.desc())
        .limit(limit)
    )
    txns = result.scalars().all()
    items = []
    for t in txns:
        ttype = (t.transaction_type or "").lower()
        if any(k in ttype for k in ("transfer", "wire", "ach", "bill", "p2p", "international", "payment")):
            items.append({
                "id": t.id,
                "type": t.transaction_type,
                "recipient_name": t.description or "Transfer Recipient",
                "amount": float(t.amount or 0),
                "direction": t.direction or "debit",
                "status": t.status or "completed",
                "reference_number": t.reference_number or f"TXN-{t.id}",
                "created_at": t.created_at.isoformat() if t.created_at else None,
            })
    return items


@router.post("/transfers")
async def execute_user_transfer(
    payload: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_step_up_token: Optional[str] = Header(default=None, alias="X-Step-Up-Token"),
):
    """
    Execute a Domestic Transfer, Finanza-to-Finanza P2P Transfer, International Wire, or Bill Payment.
    Enforces email verification, finite positive amount validation, MFA/Biometric step-up (>= $2,500),
    Idempotency-Key deduplication, deterministic row locking, balance checks, and ledger entries.
    """
    import webauthn_service as _wa
    from otp_service import otp_service as _otp_svc

    if not getattr(current_user, "is_verified", True) and not getattr(current_user, "is_admin", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Please verify your email address before initiating transfers.",
        )
    if (
        getattr(current_user, "is_frozen", False)
        or getattr(current_user, "is_suspended", False)
        or not getattr(current_user, "is_active", True)
    ):
        raise HTTPException(status_code=403, detail="Your account is currently restricted from outbound transfers.")
    _require_kyc_approved(current_user)

    try:
        raw_amount = payload.get("amount")
        amount = float(raw_amount) if raw_amount is not None else 0.0
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid transfer amount")
    if not math.isfinite(amount) or amount <= 0:
        raise HTTPException(status_code=400, detail="Transfer amount must be a finite number greater than $0.00")
    if not getattr(current_user, "is_admin", False) and amount > 250000.0:
        raise HTTPException(status_code=400, detail="Single outbound transfer limit is $250,000.00. Contact Treasury Desk for larger settlements.")

    amount_dec = Decimal(str(round(amount, 2)))
    if amount_dec <= Decimal("0.00"):
        raise HTTPException(status_code=400, detail="Transfer amount must be at least $0.01")

    transfer_type = (payload.get("transfer_type") or "domestic_transfer").strip().lower()
    from_account_id = payload.get("from_account_id")
    recipient_name = (payload.get("recipient_name") or payload.get("biller") or "Recipient").strip()
    recipient_account = (payload.get("recipient_account") or payload.get("account_number") or "").strip()
    recipient_email = (payload.get("recipient_email") or "").strip()
    routing_number = (payload.get("routing_number") or "").strip()
    country = (payload.get("country") or "US").strip()
    currency = (payload.get("currency") or "USD").strip().upper()
    memo = (payload.get("memo") or "").strip()
    save_recipient = bool(payload.get("save_recipient", False))

    # Idempotency check (24h window) to prevent duplicate transfers on retries
    idem_store_key = None
    idem_req_hash = hashlib.sha256(
        f"{current_user.id}:{transfer_type}:{from_account_id}:{recipient_account}:{recipient_email}:{amount_dec}:{currency}:{memo}".encode("utf-8")
    ).hexdigest()
    if idempotency_key:
        clean_idem = idempotency_key.strip()[:128]
        idem_store_key = f"finanza:idem:utr:{current_user.id}:{clean_idem}"
        cached_raw = _otp_svc._get(idem_store_key)
        if cached_raw:
            cached = json.loads(cached_raw)
            if cached.get("req_hash") != idem_req_hash:
                raise HTTPException(status_code=409, detail="Idempotency-Key reused with different transfer parameters.")
            return cached["response"]

    from jurisdiction_policy import enforce_jurisdiction_policy
    j_profile = await enforce_jurisdiction_policy(
        db_session,
        current_user,
        rail=transfer_type,
        amount_usd=amount_dec,
        destination_country=country,
        recipient_name=recipient_name,
        allow_compliance_queue=True,
        is_admin_override=bool(getattr(current_user, "is_admin", False)),
    )

    # Enforce Transfer PIN (always when set) or Device Biometrics / TOTP (above regional SCA threshold)
    from transfer_auth import enforce_transfer_step_up
    await enforce_transfer_step_up(
        db_session,
        current_user,
        amount_dec=amount_dec,
        sca_threshold=j_profile.sca_step_up_threshold_usd,
        x_step_up_token=x_step_up_token,
        country_code=j_profile.country_code,
    )

    # Fee calculation (0 for domestic/P2P/bill_pay, 1.5% for international wire)
    fee = round(float(amount_dec) * 0.015, 2) if "international" in transfer_type else 0.0
    total_debit = round(float(amount_dec) + fee, 2)

    # Identify candidate source and internal recipient accounts before acquiring ascending FOR UPDATE locks
    if from_account_id is not None and str(from_account_id).strip() != "":
        try:
            parsed_from_id = int(from_account_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid source account ID")
        res = await db_session.execute(select(Account).where(Account.id == parsed_from_id))
        source_candidate = res.scalar_one_or_none()
        if not source_candidate:
            raise HTTPException(status_code=404, detail="Source account not found")
        if source_candidate.owner_id != current_user.id and not getattr(current_user, "is_admin", False):
            raise HTTPException(status_code=403, detail="Not authorized to transfer from this account")
    else:
        source_candidate = await _get_or_create_primary_account(db_session, current_user)

    internal_recipient_user = None
    internal_recipient_candidate = None
    if recipient_account:
        r_acc = await db_session.execute(select(Account).where(Account.account_number == recipient_account))
        internal_recipient_candidate = r_acc.scalar_one_or_none()
        if internal_recipient_candidate:
            r_usr = await db_session.execute(select(User).where(User.id == internal_recipient_candidate.owner_id))
            internal_recipient_user = r_usr.scalar_one_or_none()
    if not internal_recipient_user and recipient_email:
        r_usr = await db_session.execute(select(User).where(User.email == recipient_email))
        internal_recipient_user = r_usr.scalar_one_or_none()
        if internal_recipient_user:
            internal_recipient_candidate = await _get_or_create_primary_account(db_session, internal_recipient_user)

    from_currency = (payload.get("from_currency") or getattr(source_candidate, "currency", None) or "USD").strip().upper()
    if transfer_type == "fx_currency_exchange":
        fx_target_res = await db_session.execute(
            select(Account).where(
                Account.owner_id == current_user.id,
                Account.currency == currency,
                Account.id != source_candidate.id,
            ).order_by(Account.id.asc())
        )
        fx_target_acc = fx_target_res.scalars().first()
        if not fx_target_acc and currency != from_currency:
            fx_target_acc = Account(
                owner_id=current_user.id,
                account_number=f"40{uuid.uuid4().hex[:8].upper()}",
                account_type="multi_currency",
                balance=Decimal("0.00"),
                currency=currency,
                status="active",
            )
            db_session.add(fx_target_acc)
            await db_session.flush()
        if fx_target_acc:
            internal_recipient_candidate = fx_target_acc
            internal_recipient_user = current_user

    if internal_recipient_candidate is not None and internal_recipient_candidate.id == source_candidate.id:
        raise HTTPException(status_code=400, detail="Source and destination accounts cannot be the same")

    lock_ids = sorted({a.id for a in (source_candidate, internal_recipient_candidate) if a is not None})
    locked_res = await db_session.execute(
        select(Account).where(Account.id.in_(lock_ids)).order_by(Account.id.asc()).with_for_update()
    )
    locked_map = {a.id: a for a in locked_res.scalars().all()}
    source_account = locked_map.get(source_candidate.id, source_candidate)
    internal_recipient_account = (
        locked_map.get(internal_recipient_candidate.id, internal_recipient_candidate)
        if internal_recipient_candidate
        else None
    )

    # Enforce per-account frozen/restricted status and active AccountHold records
    if (getattr(source_account, "status", "active") or "active").lower() in ("frozen", "suspended", "closed", "locked"):
        raise HTTPException(
            status_code=403,
            detail=f"Account {source_account.account_number} is currently {source_account.status} and cannot send transfers.",
        )
    try:
        from models import AccountHold
        async with db_session.begin_nested():
            hold_res = await db_session.execute(
                select(AccountHold).where(
                    AccountHold.account_id == source_account.id,
                    AccountHold.released_at == None,
                )
            )
            active_hold = hold_res.scalars().first()
        if active_hold:
            raise HTTPException(
                status_code=403,
                detail=f"Outbound transfers are blocked due to an active account hold: {active_hold.reason}",
            )
    except HTTPException:
        raise
    except Exception:
        pass

    available = float(source_account.balance or 0)
    if available < total_debit:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient funds in account {source_account.account_number}. Available: ${available:,.2f}, Required: ${total_debit:,.2f}",
        )

    # Deduct from locked sender account
    source_account.balance = Decimal(str(round(available - total_debit, 2)))
    db_session.add(source_account)

    ref_num = f"TRF-{uuid.uuid4().hex[:10].upper()}"
    desc = f"{transfer_type.replace('_', ' ').title()} to {recipient_name}"
    if recipient_account:
        desc += f" ({recipient_account[-4:]})"
    if memo:
        desc += f" — {memo}"
    desc = desc[:250]

    requires_compliance_review = (not getattr(current_user, "is_admin", False)) and (amount >= 10000.0)
    txn_status = "pending_compliance" if requires_compliance_review else "completed"

    sender_txn = Transaction(
        user_id=current_user.id,
        account_id=source_account.id,
        recipient_user_id=internal_recipient_user.id if internal_recipient_user else None,
        amount=Decimal(str(total_debit)),
        transaction_type=transfer_type[:50],
        direction="debit",
        status=txn_status,
        description=desc,
        reference_number=ref_num,
        kyc_status_at_time=current_user.kyc_status,
    )
    db_session.add(sender_txn)
    await _record_ledger_entry(
        db_session,
        txn=sender_txn,
        user_id=current_user.id,
        entry_type="debit",
        amount=sender_txn.amount,
        description=sender_txn.description,
        reference_number=sender_txn.reference_number,
        source_user_id=current_user.id,
        destination_user_id=internal_recipient_user.id if internal_recipient_user else None,
    )

    if requires_compliance_review:
        try:
            from models import FlaggedTransaction
            async with db_session.begin_nested():
                db_session.add(FlaggedTransaction(
                    transaction_id=sender_txn.id,
                    user_id=current_user.id,
                    status="pending",
                    risk_level="high" if amount >= 25000.0 else "medium",
                    reason=(
                        f"High-value {transfer_type} (${amount:,.2f}) flagged for CTR/AML compliance review"
                        + (f" [dest_account_id={internal_recipient_account.id}]" if internal_recipient_account else "")
                    ),
                ))
        except Exception:
            pass
    else:
        # Auto-score transfer with FraudDetectionEngine (non-blocking)
        try:
            from fraud_detection_service import FraudDetectionEngine
            from models import FlaggedTransaction
            from ws_manager import manager as _ws_mgr
            import json as _json
            tx_payload = {
                "user_id": current_user.id,
                "transaction_id": sender_txn.id,
                "amount": float(amount),
            }
            risk_res = await FraudDetectionEngine.calculate_risk_score(db_session, tx_payload)
            score_val = float((risk_res or {}).get("score") or 0)
            if score_val >= 70:
                async with db_session.begin_nested():
                    db_session.add(FlaggedTransaction(
                        transaction_id=sender_txn.id,
                        user_id=current_user.id,
                        status="pending",
                        risk_level="high" if score_val >= 85 else "medium",
                        reason=f"Auto fraud score {score_val:.1f}/100 on {transfer_type} (${amount:,.2f})",
                    ))
                try:
                    await _ws_mgr.broadcast(_json.dumps({
                        "type": "fraud_alert",
                        "event": "fraud_alert",
                        "transaction_id": sender_txn.id,
                        "user_id": current_user.id,
                        "threat_type": "velocity" if score_val >= 85 else "behavior",
                        "risk_score": score_val,
                        "amount": float(amount),
                    }))
                except Exception:
                    pass
        except Exception:
            pass

    # Compute live FX rate before crediting own sub-account / recording audit row
    fx_rates_fallback = {
        "USD": 1.0, "EUR": 0.9245, "GBP": 0.7890, "NGN": 1585.50,
        "CAD": 1.3620, "CHF": 0.8815, "JPY": 154.80, "AUD": 1.5230,
        "ZAR": 18.450, "USDC": 1.0000,
    }
    fx_rate = fx_rates_fallback.get(currency, 1.0)
    if currency != from_currency:
        if from_currency != "USD":
            base_rate = fx_rates_fallback.get(from_currency, 1.0)
            target_rate = fx_rates_fallback.get(currency, 1.0)
            fx_rate = round(target_rate / base_rate, 6) if base_rate else 1.0
        try:
            from models import ExchangeRate
            async with db_session.begin_nested():
                rate_res = await db_session.execute(
                    select(ExchangeRate)
                    .where(ExchangeRate.from_currency == from_currency, ExchangeRate.to_currency == currency)
                    .order_by(ExchangeRate.updated_at.desc())
                )
                db_rate = rate_res.scalars().first()
            if db_rate and getattr(db_rate, "rate", None):
                fx_rate = float(db_rate.rate)
        except Exception:
            pass
    converted_amount = round(amount * fx_rate, 2)

    # Credit internal Finanza recipient (or user's FX sub-account) atomically if matched and cleared
    if not requires_compliance_review and internal_recipient_user and internal_recipient_account and internal_recipient_account.id != source_account.id:
        is_fx_self = (transfer_type == "fx_currency_exchange" and internal_recipient_user.id == current_user.id)
        credit_amt = converted_amount if is_fx_self else amount
        rec_bal = float(internal_recipient_account.balance or 0)
        internal_recipient_account.balance = Decimal(str(round(rec_bal + credit_amt, 2)))
        db_session.add(internal_recipient_account)

        rec_txn = Transaction(
            user_id=internal_recipient_user.id,
            account_id=internal_recipient_account.id,
            recipient_user_id=current_user.id,
            amount=Decimal(str(round(credit_amt, 2))),
            transaction_type="cross_currency_transfer_in" if is_fx_self else "transfer_received",
            direction="credit",
            status="completed",
            description=(
                (f"FX Conversion Credited ({amount:,.2f} {from_currency} -> {credit_amt:,.2f} {currency})"
                 if is_fx_self
                 else f"Transfer from {current_user.full_name or current_user.email}" + (f" — {memo}" if memo else ""))
            )[:250],
            reference_number=f"{ref_num}-CR",
            kyc_status_at_time=internal_recipient_user.kyc_status,
        )
        db_session.add(rec_txn)
        await _record_ledger_entry(
            db_session,
            txn=rec_txn,
            user_id=internal_recipient_user.id,
            entry_type="credit",
            amount=rec_txn.amount,
            description=rec_txn.description,
            reference_number=rec_txn.reference_number,
            source_user_id=current_user.id,
            destination_user_id=internal_recipient_user.id,
        )

    # Push in-app notifications to sender and internal Finanza recipient (savepoint-isolated)
    try:
        from models import Notification as DBNotification
        async with db_session.begin_nested():
            db_session.add(DBNotification(
                user_id=current_user.id,
                title="Transfer Held for Compliance Review" if requires_compliance_review else "Transfer Sent",
                message=(
                    f"Your ${total_debit:,.2f} transfer to {recipient_name} (Ref: {ref_num}) is held for high-value AML/CTR compliance review."
                    if requires_compliance_review
                    else f"${total_debit:,.2f} sent to {recipient_name} (Ref: {ref_num})."
                ),
                notification_type="alert" if requires_compliance_review else "transaction",
                is_read=False,
            ))
            if not requires_compliance_review and internal_recipient_user and internal_recipient_account and internal_recipient_account.id != source_account.id:
                db_session.add(DBNotification(
                    user_id=internal_recipient_user.id,
                    title="Transfer Received",
                    message=f"You received ${amount:,.2f} from {current_user.full_name or current_user.email} (Ref: {ref_num}-CR).",
                    notification_type="transaction",
                    is_read=False,
                ))
    except Exception:
        pass

    await db_session.commit()
    await db_session.refresh(sender_txn)

    # Snapshot scalar values BEFORE optional post-commit sync/recipient saves (prevents MissingGreenlet if rollback occurs)
    committed_txn_id = sender_txn.id
    committed_txn_status = sender_txn.status
    committed_new_balance = float(source_account.balance or 0)
    committed_src_acct_id = source_account.id
    committed_src_acct_num = source_account.account_number
    committed_dest_acct_id = internal_recipient_account.id if internal_recipient_account else committed_src_acct_id

    if save_recipient and recipient_name:
        try:
            await add_saved_recipient(
                {
                    "name": recipient_name,
                    "email": recipient_email,
                    "account_number": recipient_account,
                    "routing_number": routing_number,
                    "country": country,
                },
                db_session,
                current_user,
            )
        except Exception as rec_err:
            log.warning("Non-fatal saved recipient update skipped for ref=%s: %s", ref_num, rec_err)
            try:
                await db_session.rollback()
            except Exception:
                pass

    # Cross-portal sync: populate BillPayment / CurrencyTransfer tables for Admin consoles
    try:
        async with db_session.begin_nested():
            if transfer_type == "bill_pay":
                from models import Payee, BillPayment
                payee_res = await db_session.execute(
                    select(Payee).where(
                        Payee.account_id == committed_src_acct_id,
                        Payee.payee_name == recipient_name,
                    )
                )
                payee = payee_res.scalars().first()
                if not payee:
                    payee = Payee(
                        account_id=committed_src_acct_id,
                        payee_name=recipient_name,
                        payee_type="utility",
                        account_number=recipient_account or f"BILL-{current_user.id}",
                        status="active",
                        last_payment_date=datetime.utcnow(),
                        created_by=current_user.id,
                    )
                    db_session.add(payee)
                    await db_session.flush()
                else:
                    payee.last_payment_date = datetime.utcnow()
                bill_payment = BillPayment(
                    account_id=committed_src_acct_id,
                    payee_id=payee.id,
                    amount=float(amount),
                    payment_date=datetime.utcnow(),
                    status="completed",
                    memo=(memo or desc)[:250],
                    processed_at=datetime.utcnow(),
                    transaction_id=committed_txn_id,
                    created_by=current_user.id,
                )
                db_session.add(bill_payment)
            elif "fx" in transfer_type or "currency" in transfer_type or currency != "USD":
                from models import CurrencyTransfer
                fx_transfer = CurrencyTransfer(
                    from_account_id=committed_src_acct_id,
                    to_account_id=committed_dest_acct_id,
                    from_currency=from_currency[:10],
                    to_currency=currency[:10],
                    from_amount=float(amount),
                    to_amount=float(converted_amount),
                    exchange_rate=float(fx_rate),
                    fx_fee=float(fee),
                    fee_type="standard_fx",
                    from_transaction_id=committed_txn_id,
                    transfer_date=datetime.utcnow(),
                )
                db_session.add(fx_transfer)
        await db_session.commit()
    except Exception as sync_err:
        log.warning("Non-fatal transfer auxiliary sync skipped for ref=%s: %s", ref_num, sync_err)
        try:
            await db_session.rollback()
        except Exception:
            pass
    rail_label = "Payrail FX & Cross-Border Switch" if "international" in transfer_type or currency != "USD" else (
        "Finanza Internal Book Transfer" if internal_recipient_user else "Payrail Interbank ACH / FedNow"
    )
    settlement_steps = [
        {
            "step": 1,
            "name": "OFAC & AML Sanctions Screening",
            "status": "completed",
            "detail": f"Beneficiary '{recipient_name}' cleared via US Treasury SDN screening",
        },
        {
            "step": 2,
            "name": "Sender Account & Liquidity Lock",
            "status": "completed",
            "detail": f"Debited ${total_debit:,.2f} USD from account {committed_src_acct_num}",
        },
        {
            "step": 3,
            "name": "FX Corridor Conversion" if currency != "USD" else "Clearing Pool Allocation",
            "status": "completed",
            "detail": (
                f"Converted ${amount:,.2f} USD -> {converted_amount:,.2f} {currency} @ {fx_rate}"
                if currency != "USD"
                else f"Routed ${amount:,.2f} USD via Finanza Primary Reserve (SYS-RESERVE-0001)"
            ),
        },
        {
            "step": 4,
            "name": "Payrail Settlement Dispatch",
            "status": "completed",
            "detail": f"Dispatched via {rail_label} (Ref: {ref_num})",
        },
    ]

    resp_payload = {
        "success": True,
        "message": (
            f"Cross-border remittance of ${amount:,.2f} USD ({converted_amount:,.2f} {currency}) to {recipient_name} settled via {rail_label}."
            if currency != "USD"
            else f"Transfer of ${amount:,.2f} to {recipient_name} completed via {rail_label}."
        ),
        "reference_number": ref_num,
        "transaction_id": committed_txn_id,
        "amount": amount,
        "fee": fee,
        "total_debited": total_debit,
        "currency": currency,
        "fx_rate": fx_rate,
        "converted_amount": converted_amount,
        "rail": rail_label,
        "settlement_steps": settlement_steps,
        "new_balance": committed_new_balance,
        "status": committed_txn_status,
    }
    if idem_store_key:
        try:
            _otp_svc._set(idem_store_key, json.dumps({"req_hash": idem_req_hash, "response": resp_payload}), 86400)
        except Exception:
            pass
    return resp_payload


# ============= CREATE CARD, DEPOSIT, LOAN, INVESTMENT =============

@router.post("/cards")
async def create_card_endpoint(
    card_data: dict,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """Issue a Debit/Savings card or submit a Credit Card application for underwriting approval."""
    _require_kyc_approved(current_user)
    from card_processing_service import CardProcessingService
    from models import Notification as DBNotification
    from datetime import timedelta

    card_type = (card_data.get("card_type") or "debit").lower()
    card_number = CardProcessingService.generate_card_number("542523" if card_type == "credit" else ("491650" if card_type == "savings" else "453201"))
    expiry_date = (datetime.utcnow() + timedelta(days=365 * 4)).strftime("%m/%y")
    account = await _get_or_create_primary_account(db_session, current_user)

    # Credit cards require underwriting approval (no instant $10,000 auto-grant)
    is_credit = card_type == "credit"
    credit_limit = 0.0
    initial_bal = 0.0
    card_status = "pending_approval" if is_credit else "active"

    new_card = Card(
        user_id=current_user.id,
        card_number=card_number,
        card_type=card_type,
        card_holder_name=current_user.full_name or current_user.email,
        expiry_date=expiry_date,
        balance=Decimal(str(round(initial_bal, 2))),
        credit_limit=Decimal(str(credit_limit)),
        transaction_limit=Decimal("5000.00"),
        status=card_status,
    )
    db_session.add(new_card)
    try:
        db_session.add(DBNotification(
            user_id=current_user.id,
            title="Credit Card Application Submitted" if is_credit else "New Card Issued",
            message=(
                "Your credit card application has been submitted for underwriting and admin approval."
                if is_credit
                else f"Your {card_type} card ending in {card_number[-4:]} is now active."
            ),
            notification_type="alert",
            is_read=False,
        ))
    except Exception:
        pass
    await db_session.commit()
    await db_session.refresh(new_card)

    return {
        "id": new_card.id,
        "user_id": new_card.user_id,
        "card_number": new_card.card_number,
        "card_type": new_card.card_type,
        "card_holder_name": new_card.card_holder_name,
        "expiry_date": new_card.expiry_date,
        "balance": float(new_card.balance or 0),
        "credit_limit": float(new_card.credit_limit or 0),
        "transaction_limit": float(new_card.transaction_limit or 0),
        "status": new_card.status,
        "created_at": new_card.created_at.isoformat() if new_card.created_at else None,
    }


@router.post("/deposits")
async def create_deposit_endpoint(
    deposit_data: dict,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """
    Create a new Term / Savings Deposit.
    - Uses official Bank APY Tiers (cannot be manipulated by client).
    - If funding_source == 'account_balance' (default): verifies and deducts from user's primary Account.balance.
    - If funding_source == 'external_gateway': creates a 'pending_payment' deposit awaiting gateway webhook confirmation.
    """
    _require_kyc_approved(current_user)
    from datetime import timedelta

    try:
        amount = float(deposit_data.get("amount") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid deposit amount")
    if not math.isfinite(amount) or amount < 100:
        raise HTTPException(status_code=400, detail="Minimum deposit amount is $100.00")
    amount = round(amount, 2)

    try:
        term_months = int(deposit_data.get("term_months") or 12)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid deposit term")
    if term_months <= 0 or term_months > 120:
        raise HTTPException(status_code=400, detail="Deposit term must be between 1 and 120 months")

    deposit_type = (deposit_data.get("deposit_type") or "savings").lower()
    funding_source = (deposit_data.get("funding_source") or "account_balance").lower()
    gateway_provider = (deposit_data.get("gateway_provider") or "stripe").lower()

    # Official Bank APY lookup
    interest_rate = BANK_DEPOSIT_APY_TIERS.get((deposit_type, term_months), 4.25)
    maturity_date = datetime.utcnow() + timedelta(days=term_months * 30)

    primary_cand = await _get_or_create_primary_account(db_session, current_user)
    acc_res = await db_session.execute(select(Account).where(Account.id == primary_cand.id).with_for_update())
    account = acc_res.scalar_one()

    if funding_source == "external_gateway":
        dep_status = "pending_payment"
    else:
        if (getattr(account, "status", "active") or "active").lower() in ("frozen", "suspended", "closed", "locked"):
            raise HTTPException(status_code=403, detail=f"Account {account.account_number} is currently {account.status}.")
        available = float(account.balance or 0)
        if available < amount:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Insufficient account balance (${available:,.2f} available) to fund a ${amount:,.2f} deposit. "
                    f"Select 'Fund via External Payment Gateway' or add funds to your account first."
                ),
            )
        account.balance = Decimal(str(round(available - amount, 2)))
        db_session.add(account)
        dep_status = "active"

        txn = Transaction(
            user_id=current_user.id,
            account_id=account.id,
            amount=Decimal(str(round(amount, 2))),
            transaction_type="deposit_lock",
            direction="debit",
            status="completed",
            description=f"Opened {term_months}M {deposit_type.replace('_', ' ').title()} Deposit @ {interest_rate}% APY",
            reference_number=f"DEPL-{uuid.uuid4().hex[:10].upper()}",
            kyc_status_at_time=current_user.kyc_status,
        )
        db_session.add(txn)
        await _record_ledger_entry(
            db_session,
            txn=txn,
            user_id=current_user.id,
            entry_type="debit",
            amount=txn.amount,
            description=txn.description,
            reference_number=txn.reference_number,
            source_user_id=current_user.id,
        )

    deposit = Deposit(
        user_id=current_user.id,
        amount=Decimal(str(round(amount, 2))),
        current_balance=Decimal(str(round(amount, 2))) if dep_status == "active" else Decimal("0.00"),
        currency="USD",
        interest_rate=Decimal(str(interest_rate)),
        term_months=term_months,
        maturity_date=maturity_date,
        status=dep_status,
    )
    db_session.add(deposit)
    await db_session.commit()
    await db_session.refresh(deposit)

    return {
        "id": deposit.id,
        "user_id": deposit.user_id,
        "deposit_type": deposit_type,
        "amount": float(deposit.amount or 0),
        "current_balance": float(deposit.current_balance or 0),
        "account_balance": float(account.balance or 0),
        "currency": "USD",
        "interest_rate": float(deposit.interest_rate or interest_rate),
        "term_months": term_months,
        "funding_source": funding_source,
        "gateway_provider": gateway_provider if funding_source == "external_gateway" else None,
        "maturity_date": maturity_date.isoformat() if maturity_date else None,
        "status": deposit.status,
        "created_at": deposit.created_at.isoformat() if deposit.created_at else None,
    }


@router.post("/loans")
async def create_loan_endpoint(
    loan_data: dict,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """Submit a new loan application using official bank APR tiers."""
    _require_kyc_approved(current_user)
    try:
        amount = float(loan_data.get("amount") or 0)
        term_months = int(loan_data.get("term_months") or 12)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid loan parameters")
    loan_type = (loan_data.get("loan_type") or "personal").lower()
    purpose = loan_data.get("purpose") or f"{loan_type.title()} Loan"

    if not math.isfinite(amount) or amount <= 0:
        raise HTTPException(status_code=400, detail="Loan amount must be a finite number greater than 0")
    if term_months <= 0 or term_months > 360:
        raise HTTPException(status_code=400, detail="Loan term must be between 1 and 360 months")

    interest_rate = BANK_LOAN_APR_TIERS.get(loan_type, 8.50)
    monthly_rate = interest_rate / 100 / 12
    monthly_payment = (amount * monthly_rate) / (1 - (1 + monthly_rate) ** (-term_months)) if monthly_rate > 0 else (amount / term_months)

    loan = Loan(
        user_id=current_user.id,
        loan_type=loan_type,
        amount=Decimal(str(round(amount, 2))),
        remaining_balance=Decimal(str(round(amount, 2))),
        interest_rate=Decimal(str(interest_rate)),
        term_months=term_months,
        monthly_payment=Decimal(str(round(monthly_payment, 2))),
        paid_amount=Decimal("0.00"),
        purpose=purpose,
        status="pending",
    )
    db_session.add(loan)
    await db_session.flush()
    try:
        from models import LoanHistory, HMDAApplication
        db_session.add(LoanHistory(
            loan_id=loan.id,
            change_type="application_submitted",
            amount=float(amount),
            previous_status=None,
            new_status="pending",
            notes=f"Borrower submitted {loan_type} loan application for ${amount:,.2f} ({term_months} months)",
        ))
        if loan_type in ("home", "mortgage", "refinance", "home_improvement"):
            db_session.add(HMDAApplication(
                loan_id=loan.id,
                applicant_name=current_user.full_name or current_user.email,
                loan_amount=Decimal(str(round(amount, 2))),
                property_address=getattr(current_user, "address", None) or "Primary Residence",
                application_date=datetime.utcnow(),
                loan_purpose="purchase" if loan_type in ("home", "mortgage") else loan_type,
                fair_lending_flagged=False,
                action_taken="application_submitted",
            ))
    except Exception:
        pass
    await db_session.commit()
    await db_session.refresh(loan)

    return {
        "id": loan.id,
        "loan_id": loan.id,
        "user_id": loan.user_id,
        "loan_type": loan_type,
        "amount": float(loan.amount),
        "remaining_balance": float(loan.remaining_balance),
        "interest_rate": float(loan.interest_rate),
        "term_months": term_months,
        "monthly_payment": float(loan.monthly_payment),
        "paid_amount": 0.0,
        "purpose": purpose,
        "status": "pending",
        "created_at": loan.created_at.isoformat() if loan.created_at else None,
    }


@router.post("/investments")
async def create_investment_endpoint(
    investment_data: dict,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None,
):
    """
    Purchase a new Investment product.
    Verifies and deducts the investment principal from the user's primary Account.balance.
    """
    from datetime import timedelta

    try:
        amount = float(investment_data.get("amount") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid investment amount")
    if not math.isfinite(amount) or amount <= 0:
        raise HTTPException(status_code=400, detail="Investment amount must be a finite number greater than $0.00")
    amount = round(amount, 2)

    investment_type = (investment_data.get("investment_type") or "stocks").lower()
    purpose = investment_data.get("purpose") or f"{investment_type.replace('_', ' ').title()} Portfolio"
    annual_return_rate = BANK_INVESTMENT_RETURN_TIERS.get(investment_type, 7.00)

    primary_cand = await _get_or_create_primary_account(db_session, current_user)
    acc_res = await db_session.execute(select(Account).where(Account.id == primary_cand.id).with_for_update())
    account = acc_res.scalar_one()
    if (getattr(account, "status", "active") or "active").lower() in ("frozen", "suspended", "closed", "locked"):
        raise HTTPException(status_code=403, detail=f"Account {account.account_number} is currently {account.status}.")
    available = float(account.balance or 0)
    if available < amount:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient account balance (${available:,.2f} available) to invest ${amount:,.2f}.",
        )

    # Deduct investment amount from primary account
    account.balance = Decimal(str(round(available - amount, 2)))
    db_session.add(account)

    maturity_date = datetime.utcnow() + timedelta(days=365) if investment_type in ("term_deposit", "bond", "bonds", "insurance") else None

    investment = Investment(
        user_id=current_user.id,
        investment_type=investment_type,
        amount=Decimal(str(round(amount, 2))),
        current_value=Decimal(str(round(amount, 2))),
        annual_return_rate=Decimal(str(annual_return_rate)),
        interest_earned=Decimal("0.00"),
        purpose=purpose,
        maturity_date=maturity_date,
        status="active",
    )
    db_session.add(investment)

    txn = Transaction(
        user_id=current_user.id,
        account_id=account.id,
        amount=Decimal(str(round(amount, 2))),
        transaction_type="investment_purchase",
        direction="debit",
        status="completed",
        description=f"Invested in {investment_type.replace('_', ' ').title()} ({annual_return_rate}% Est. Return)",
        reference_number=f"INV-{uuid.uuid4().hex[:10].upper()}",
        kyc_status_at_time=current_user.kyc_status,
    )
    db_session.add(txn)
    await _record_ledger_entry(
        db_session,
        txn=txn,
        user_id=current_user.id,
        entry_type="debit",
        amount=txn.amount,
        description=txn.description,
        reference_number=txn.reference_number,
        source_user_id=current_user.id,
    )

    await db_session.commit()
    await db_session.refresh(investment)

    return {
        "id": investment.id,
        "user_id": investment.user_id,
        "investment_type": investment.investment_type,
        "amount": float(investment.amount),
        "current_value": float(investment.current_value),
        "annual_return_rate": float(investment.annual_return_rate),
        "interest_earned": 0.0,
        "account_balance": float(account.balance),
        "purpose": purpose,
        "maturity_date": maturity_date.isoformat() if maturity_date else None,
        "status": "active",
        "created_at": investment.created_at.isoformat() if investment.created_at else None,
    }


# ============= ADDITIONAL DIGITAL BANKING ENDPOINTS =============

@router.post("/accounts")
async def open_sub_account(
    payload: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Open an additional Checking, High-Yield Savings, Business, Investment, Money Market, or Multi-Currency sub-account."""
    _require_kyc_approved(current_user)
    raw_type = (payload.get("account_type") or "savings").strip().lower()
    type_aliases = {"business_checking": "business"}
    account_type = type_aliases.get(raw_type, raw_type)
    allowed_types = {"checking", "savings", "business", "investment", "money_market", "multi_currency"}
    if account_type not in allowed_types:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid account_type '{raw_type}'. Allowed types: {', '.join(sorted(allowed_types))}.",
        )
    currency = (payload.get("currency") or "USD").strip().upper()
    try:
        raw_deposit = payload.get("initial_deposit")
        initial_deposit = float(raw_deposit) if raw_deposit not in (None, "") else 0.0
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid initial deposit amount")
    if not math.isfinite(initial_deposit) or initial_deposit < 0:
        raise HTTPException(status_code=400, detail="Initial deposit must be a finite non-negative number")
    initial_deposit = round(initial_deposit, 2)

    try:
        from account_number_generator import generate_unique_account_number
        acct_num = await generate_unique_account_number(db_session)
    except Exception:
        import secrets
        acct_num = "40" + "".join(str(secrets.randbelow(10)) for _ in range(8))

    primary = await _get_or_create_primary_account(db_session, current_user)
    if initial_deposit > 0:
        locked_primary_res = await db_session.execute(
            select(Account).where(Account.id == primary.id).with_for_update()
        )
        primary = locked_primary_res.scalar_one_or_none() or primary
        avail = float(primary.balance or 0)
        if avail < initial_deposit:
            raise HTTPException(
                status_code=400,
                detail=f"Insufficient balance in primary account (${avail:,.2f}) to fund initial deposit of ${initial_deposit:,.2f}.",
            )
        primary.balance = Decimal(str(round(avail - initial_deposit, 2)))
        db_session.add(primary)

    # acct_num generated above
    new_acc = Account(
        owner_id=current_user.id,
        account_number=acct_num,
        account_type=account_type,
        balance=Decimal(str(round(initial_deposit, 2))),
        currency=currency,
        status="active",
        kyc_level="full" if (current_user.kyc_status or "").lower() == "approved" else "basic",
    )
    db_session.add(new_acc)
    await db_session.flush()

    if account_type == "multi_currency":
        try:
            from models import MultiCurrencyAccount
            async with db_session.begin_nested():
                db_session.add(MultiCurrencyAccount(
                    account_id=new_acc.id,
                    base_currency=currency,
                    secondary_currencies="EUR,GBP,CAD",
                    is_active=True,
                    created_by=current_user.id,
                ))
        except Exception:
            pass

    if initial_deposit > 0:
        txn = Transaction(
            user_id=current_user.id,
            account_id=new_acc.id,
            amount=Decimal(str(round(initial_deposit, 2))),
            transaction_type="internal_transfer",
            direction="credit",
            status="completed",
            description=f"Initial funding for new {currency} {account_type.title()} Account ({acct_num})",
            reference_number=f"ACC-{uuid.uuid4().hex[:10].upper()}",
            kyc_status_at_time=current_user.kyc_status,
        )
        db_session.add(txn)

    await db_session.commit()
    await db_session.refresh(new_acc)
    return {
        "success": True,
        "message": f"New {currency} {account_type.title()} account ({acct_num}) opened successfully.",
        "account": {
            "id": new_acc.id,
            "account_number": new_acc.account_number,
            "account_type": new_acc.account_type,
            "balance": float(new_acc.balance or 0),
            "currency": new_acc.currency,
            "status": new_acc.status,
        },
    }


@router.post("/accounts/fund")
async def initiate_account_funding(
    payload: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """
    Record an external funding request (Payment Gateway Pay-In or Mobile Check Deposit).
    External funds are marked 'pending' until webhook or back-office clearing confirms settlement.
    """
    try:
        amount = float(payload.get("amount") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid deposit amount")
    if not math.isfinite(amount) or amount <= 0:
        raise HTTPException(status_code=400, detail="Deposit amount must be a finite number greater than $0.00")
    amount = round(amount, 2)

    method = (payload.get("method") or "payment_gateway").strip().lower()
    provider = (payload.get("provider") or "stripe").strip()
    check_number = (payload.get("check_number") or "").strip()
    notes = (payload.get("notes") or "").strip()

    req_account_id = payload.get("account_id")
    if req_account_id is not None and str(req_account_id).strip() != "":
        try:
            parsed_acc_id = int(req_account_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid target account ID")
        acc_res = await db_session.execute(
            select(Account).where(Account.id == parsed_acc_id, Account.owner_id == current_user.id)
        )
        account = acc_res.scalar_one_or_none()
        if not account:
            raise HTTPException(status_code=404, detail="Target account not found")
    else:
        account = await _get_or_create_primary_account(db_session, current_user)

    if (getattr(account, "status", "active") or "active").lower() == "closed":
        raise HTTPException(status_code=400, detail="Cannot deposit into a closed account")

    ref_num = f"FND-{uuid.uuid4().hex[:10].upper()}"

    if method == "mobile_check":
        desc = f"Mobile Check Deposit #{check_number or 'N/A'} (Pending Clearing Verification)"
    else:
        desc = f"External Deposit via {provider.title()} Gateway (Awaiting Settlement Webhook)"
    if notes:
        desc += f" — {notes}"

    txn = Transaction(
        user_id=current_user.id,
        account_id=account.id,
        amount=Decimal(str(round(amount, 2))),
        transaction_type="external_deposit",
        direction="credit",
        status="pending",
        description=desc,
        reference_number=ref_num,
        kyc_status_at_time=current_user.kyc_status,
    )
    db_session.add(txn)

    mobile_dep = None
    if method == "mobile_check":
        from models import MobileDeposit
        mobile_dep = MobileDeposit(
            user_id=current_user.id,
            account_id=account.id,
            amount=Decimal(str(round(amount, 2))),
            check_number=check_number or None,
            issuer_name=notes or None,
            status="pending_review",
            review_notes=f"REF:{ref_num}",
        )
        db_session.add(mobile_dep)

    await db_session.commit()
    await db_session.refresh(txn)

    return {
        "success": True,
        "reference_number": ref_num,
        "transaction_id": txn.id,
        "mobile_deposit_id": mobile_dep.id if mobile_dep else None,
        "account_id": account.id,
        "amount": amount,
        "status": "pending",
        "message": (
            f"Mobile check deposit of ${amount:,.2f} submitted for clearing (Ref: {ref_num})."
            if method == "mobile_check"
            else f"Payment gateway session initialized for ${amount:,.2f} via {provider.title()} (Ref: {ref_num}). Your balance will credit automatically upon gateway webhook confirmation."
        ),
    }


@router.post("/mobile-deposits/{deposit_id}/upload-image")
async def upload_user_mobile_deposit_image(
    deposit_id: int,
    db_session: SessionDep,
    side: str = Form("front"),
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """Persist front/back check image bytes in PostgreSQL (CheckImage) for admin review."""
    import hashlib
    from models import CheckImage, MobileDeposit

    clean_side = (side or "front").strip().lower()
    if clean_side not in ("front", "back"):
        raise HTTPException(status_code=400, detail="side must be 'front' or 'back'")

    deposit = await db_session.get(MobileDeposit, deposit_id)
    if not deposit:
        raise HTTPException(status_code=404, detail="Mobile deposit not found")
    if deposit.user_id != current_user.id and not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Not authorized to upload images for this deposit")

    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Check image must be 10 MB or smaller")

    img_hash = hashlib.sha256(raw).hexdigest()
    img_row = CheckImage(
        deposit_id=deposit.id,
        image_side=clean_side,
        image_data=raw,
        image_hash=img_hash,
        image_size=len(raw),
    )
    db_session.add(img_row)
    await db_session.flush()

    content_url = f"/api/v1/mobile-deposit/images/{img_row.id}/content"
    if clean_side == "front":
        deposit.front_image_url = content_url
    else:
        deposit.back_image_url = content_url
    db_session.add(deposit)
    await db_session.commit()
    return {
        "success": True,
        "image_id": img_row.id,
        "deposit_id": deposit.id,
        "side": clean_side,
        "size": len(raw),
        "url": content_url,
    }


@router.put("/cards/{card_id}/status")
async def toggle_card_status(
    card_id: int,
    payload: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Freeze or unfreeze a user's card."""
    res = await db_session.execute(
        select(Card).where(Card.id == card_id, Card.user_id == current_user.id)
    )
    card = res.scalar_one_or_none()
    if not card:
        raise HTTPException(status_code=404, detail="Card not found")

    new_status = (payload.get("status") or ("frozen" if card.status == "active" else "active")).lower()
    if new_status not in ("active", "frozen", "blocked", "inactive"):
        new_status = "frozen"
    card.status = new_status
    db_session.add(card)
    await db_session.commit()
    await db_session.refresh(card)
    return {
        "success": True,
        "id": card.id,
        "user_id": card.user_id,
        "card_number": card.card_number,
        "card_type": card.card_type,
        "card_holder_name": card.card_holder_name,
        "expiry_date": card.expiry_date,
        "balance": float(card.balance or 0),
        "credit_limit": float(card.credit_limit or 0),
        "transaction_limit": float(card.transaction_limit or 5000),
        "status": card.status,
        "message": f"Card ending in {str(card.card_number)[-4:]} is now {card.status.upper()}.",
    }


@router.put("/cards/{card_id}/limits")
async def update_card_limits(
    card_id: int,
    payload: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Update daily/per-transaction spending limit on a user's card."""
    res = await db_session.execute(
        select(Card).where(Card.id == card_id, Card.user_id == current_user.id)
    )
    card = res.scalar_one_or_none()
    if not card:
        raise HTTPException(status_code=404, detail="Card not found")

    new_limit = float(payload.get("transaction_limit") or payload.get("daily_limit") or 5000.0)
    if new_limit < 100 or new_limit > 100000:
        raise HTTPException(status_code=400, detail="Spending limit must be between $100 and $100,000")

    card.transaction_limit = Decimal(str(round(new_limit, 2)))
    db_session.add(card)
    await db_session.commit()
    return {
        "success": True,
        "id": card.id,
        "transaction_limit": float(card.transaction_limit), "daily_limit": float(card.transaction_limit),
        "message": f"Spending limit updated to ${new_limit:,.2f}.",
    }


@router.post("/investments/{investment_id}/liquidate")
async def liquidate_investment_endpoint(
    investment_id: int,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Sell/liquidate an active investment and credit its current value back to the user's primary account."""
    res = await db_session.execute(
        select(Investment).where(Investment.id == investment_id, Investment.user_id == current_user.id).with_for_update()
    )
    inv = res.scalar_one_or_none()
    if not inv:
        raise HTTPException(status_code=404, detail="Investment not found")
    if (inv.status or "").lower() != "active":
        raise HTTPException(status_code=400, detail=f"Only active investments can be liquidated (current status: {inv.status}).")

    payout = round(float(inv.current_value or inv.amount or 0), 2)
    primary_cand = await _get_or_create_primary_account(db_session, current_user)
    acc_res = await db_session.execute(select(Account).where(Account.id == primary_cand.id).with_for_update())
    account = acc_res.scalar_one()
    account.balance = Decimal(str(round(float(account.balance or 0) + payout, 2)))
    inv.status = "liquidated"
    db_session.add(account)
    db_session.add(inv)

    ref_num = f"LIQ-{uuid.uuid4().hex[:10].upper()}"
    txn = Transaction(
        user_id=current_user.id,
        account_id=account.id,
        amount=Decimal(str(round(payout, 2))),
        transaction_type="investment_liquidation",
        direction="credit",
        status="completed",
        description=f"Liquidated {inv.purpose or inv.investment_type.title()} Investment #{inv.id}",
        reference_number=ref_num,
        kyc_status_at_time=current_user.kyc_status,
    )
    db_session.add(txn)
    await _record_ledger_entry(
        db_session,
        txn=txn,
        user_id=current_user.id,
        entry_type="credit",
        amount=txn.amount,
        description=txn.description,
        reference_number=ref_num,
        source_user_id=1,
        destination_user_id=current_user.id,
    )
    await db_session.commit()

    return {
        "success": True,
        "investment_id": inv.id,
        "credited_amount": payout,
        "new_account_balance": float(account.balance),
        "reference_number": ref_num,
        "message": f"${payout:,.2f} credited to your primary account ({account.account_number}).",
    }


@router.get("/support-tickets")
async def list_support_tickets(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Return user's support tickets & complaints from the authoritative support_tickets SQL table."""
    from models import SupportTicket as DBSupportTicket

    sql_res = await db_session.execute(
        select(DBSupportTicket)
        .where(DBSupportTicket.user_id == current_user.id)
        .order_by(DBSupportTicket.created_at.desc())
    )
    tickets = [
        {
            "id": t.ticket_number or f"TKT-{t.id}",
            "db_id": t.id,
            "subject": t.subject,
            "category": getattr(t, "category", None) or "general",
            "priority": t.priority or "normal",
            "message": t.message,
            "transaction_ref": getattr(t, "transaction_ref", None),
            "admin_response": getattr(t, "admin_response", None),
            "status": t.status or "open",
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "updated_at": t.updated_at.isoformat() if getattr(t, "updated_at", None) else None,
            "resolved_at": t.resolved_at.isoformat() if t.resolved_at else None,
        }
        for t in sql_res.scalars().all()
    ]

    # Include any legacy tickets stored in UserSettings.preferences
    res = await db_session.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings_row = res.scalar_one_or_none()
    if settings_row and settings_row.preferences:
        try:
            prefs = json.loads(settings_row.preferences)
            seen = {t["id"] for t in tickets}
            for legacy in prefs.get("support_tickets", []):
                if legacy.get("id") not in seen:
                    tickets.append(legacy)
        except Exception:
            pass
    return tickets


@router.post("/support-tickets")
async def create_support_ticket(
    payload: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Create a support ticket or formal complaint in the authoritative support_tickets SQL table."""
    from audit_service import AuditService
    from models import SupportTicket as DBSupportTicket, Notification as DBNotification
    from routers.support import _normalize_category, _normalize_priority

    subject = (payload.get("subject") or "Account Inquiry").strip()[:200]
    category = _normalize_category(payload.get("category"))
    priority = _normalize_priority(payload.get("priority"), category)
    message = (payload.get("message") or "").strip()[:4000]
    transaction_ref = (payload.get("transaction_ref") or "").strip()[:100] or None

    if not message:
        raise HTTPException(status_code=400, detail="Please provide a message describing your request.")

    ticket_num = f"TKT-{uuid.uuid4().hex[:8].upper()}"
    db_ticket = DBSupportTicket(
        ticket_number=ticket_num,
        user_id=current_user.id,
        subject=subject,
        message=message,
        category=category,
        transaction_ref=transaction_ref,
        contact_name=current_user.full_name,
        contact_email=current_user.email,
        source="portal",
        status="open",
        priority=priority,
    )
    db_session.add(db_ticket)
    try:
        db_session.add(DBNotification(
            user_id=current_user.id,
            title="Support Ticket Opened" if category != "complaint" else "Formal Complaint Logged",
            message=f"Ticket {ticket_num} ('{subject}') has been submitted to Finanza Customer Care.",
            notification_type="alert",
            is_read=False,
        ))
    except Exception:
        pass
    await db_session.commit()
    await db_session.refresh(db_ticket)
    try:
        await AuditService.log_action(
            db_session,
            action="create_support_ticket",
            entity_type="support_ticket",
            entity_id=db_ticket.id,
            user_id=current_user.id,
            new_value={"ticket_number": ticket_num, "category": category, "priority": priority},
            reason="Portal support/complaint ticket logged",
        )
    except Exception:
        pass

    ticket = {
        "id": db_ticket.ticket_number,
        "db_id": db_ticket.id,
        "subject": db_ticket.subject,
        "category": db_ticket.category,
        "priority": db_ticket.priority,
        "message": db_ticket.message,
        "transaction_ref": db_ticket.transaction_ref,
        "admin_response": None,
        "status": db_ticket.status,
        "created_at": db_ticket.created_at.isoformat() if db_ticket.created_at else datetime.utcnow().isoformat(),
    }

    return {
        "success": True,
        "ticket": ticket,
        "message": f"Support ticket {ticket['id']} created. A private banking specialist will respond shortly.",
    }


@router.get("/statements/official")
async def get_official_bank_statement(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    days: str = Query("30"),
    account_id: Optional[int] = Query(None),
    format: str = Query("html"),
    autoprint: int = Query(1),
):
    """
    Generate a Certified Official Bank Statement (HTML printable PDF or JSON)
    with opening/closing balances, total credits/debits, and running balance ledger.
    """
    from fastapi.responses import HTMLResponse
    from models import Transaction
    import html as _html

    acct_res = await db_session.execute(
        select(Account).where(Account.owner_id == current_user.id).order_by(Account.id.asc())
    )
    accounts = acct_res.scalars().all()
    if not accounts:
        primary = await _get_or_create_primary_account(db_session, current_user)
        accounts = [primary]

    selected_accounts = [a for a in accounts if account_id is None or a.id == account_id] or accounts
    closing_balance = sum(float(a.balance or 0) for a in selected_accounts)
    primary_acc = selected_accounts[0]

    txn_stmt = select(Transaction).where(Transaction.user_id == current_user.id)
    if account_id is not None:
        txn_stmt = txn_stmt.where(Transaction.account_id == account_id)

    now = datetime.utcnow()
    period_label = "All-Time Statement"
    if days != "all":
        try:
            d_int = max(1, int(days))
            cutoff = now - timedelta(days=d_int)
            txn_stmt = txn_stmt.where(Transaction.created_at >= cutoff)
            period_label = f"Last {d_int} Days ({cutoff.strftime('%b %d, %Y')} – {now.strftime('%b %d, %Y')})"
        except ValueError:
            pass

    tx_res = await db_session.execute(txn_stmt.order_by(Transaction.created_at.desc()).limit(500))
    txns_desc = tx_res.scalars().all()

    from services.settlement_helper import is_credit_transaction as _is_credit

    total_credits = 0.0
    total_debits = 0.0
    for t in txns_desc:
        if (t.status or "").lower() != "completed":
            continue
        amt = abs(float(t.amount or 0))
        if _is_credit(t):
            total_credits += amt
        else:
            total_debits += amt

    net_change = round(total_credits - total_debits, 2)
    opening_balance = round(closing_balance - net_change, 2)

    # Compute running balance chronologically (only completed transactions alter running balance)
    running = opening_balance
    chronological_items = []
    for t in reversed(txns_desc):
        amt = abs(float(t.amount or 0))
        is_cr = _is_credit(t)
        if (t.status or "").lower() == "completed":
            running = round(running + (amt if is_cr else -amt), 2)
        chronological_items.append({
            "id": t.id,
            "date": (t.created_at or now).strftime("%Y-%m-%d %H:%M UTC"),
            "reference": t.reference_number or f"TXN-{t.id}",
            "description": t.description or "Ledger Transaction",
            "category": (t.transaction_type or "transfer").replace("_", " ").title(),
            "status": (t.status or "completed").upper(),
            "direction": "CREDIT" if is_cr else "DEBIT",
            "amount": amt,
            "signed_amount": amt if is_cr else -amt,
            "running_balance": running,
        })

    # Display newest first
    statement_rows = list(reversed(chronological_items))
    stmt_ref = f"STMT-{now.strftime('%Y%m%d')}-{current_user.id:04d}"

    if format.lower() == "json":
        return {
            "success": True,
            "statement_reference": stmt_ref,
            "generated_at": now.isoformat(),
            "period_label": period_label,
            "customer": {
                "full_name": current_user.full_name or current_user.email,
                "email": current_user.email,
                "account_number": primary_acc.account_number,
                "routing_number": "021000021",
                "swift_bic": "FNZAUS33XXX",
            },
            "summary": {
                "opening_balance": opening_balance,
                "total_credits": round(total_credits, 2),
                "total_debits": round(total_debits, 2),
                "net_change": net_change,
                "closing_balance": round(closing_balance, 2),
            },
            "transactions": statement_rows,
        }

    rows_html = ""
    if not statement_rows:
        rows_html = '<tr><td colspan="7" style="text-align:center;padding:28px;color:#64748b;">No posted transactions during this statement period.</td></tr>'
    else:
        for r in statement_rows:
            amt_color = "#059669" if r["direction"] == "CREDIT" else "#0f172a"
            sign = "+" if r["direction"] == "CREDIT" else "-"
            rows_html += f"""
            <tr>
                <td style="white-space:nowrap;">{_html.escape(r['date'])}</td>
                <td><code style="font-family:monospace;font-size:11px;">{_html.escape(r['reference'])}</code></td>
                <td><strong>{_html.escape(r['description'])}</strong></td>
                <td>{_html.escape(r['category'])}</td>
                <td><span style="font-size:10px;font-weight:700;padding:2px 6px;border-radius:4px;background:#f1f5f9;color:#334155;">{_html.escape(r['status'])}</span></td>
                <td style="text-align:right;font-weight:700;color:{amt_color};">{sign}${r['amount']:,.2f}</td>
                <td style="text-align:right;font-family:monospace;color:#334155;">${r['running_balance']:,.2f}</td>
            </tr>
            """

    auto_print_script = "window.addEventListener('load', () => setTimeout(() => window.print(), 350));" if autoprint else ""
    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Finanza Bank Official Statement — {stmt_ref}</title>
<style>
    * {{ box-sizing: border-box; }}
    body {{
        font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
        color: #0f172a;
        background: #f8fafc;
        margin: 0;
        padding: 24px;
    }}
    .toolbar {{
        max-width: 960px;
        margin: 0 auto 16px auto;
        display: flex;
        justify-content: space-between;
        align-items: center;
        background: #0f172a;
        color: #fff;
        padding: 12px 20px;
        border-radius: 10px;
    }}
    .toolbar button {{
        background: #2563eb;
        color: #fff;
        border: none;
        padding: 8px 16px;
        border-radius: 6px;
        font-weight: 600;
        cursor: pointer;
        margin-left: 8px;
    }}
    .toolbar button.secondary {{ background: #334155; }}
    .sheet {{
        max-width: 960px;
        margin: 0 auto;
        background: #ffffff;
        border: 1px solid #cbd5e1;
        border-radius: 12px;
        padding: 40px;
        box-shadow: 0 10px 25px rgba(15,23,42,0.06);
    }}
    .header {{
        display: flex;
        justify-content: space-between;
        align-items: flex-start;
        border-bottom: 2px solid #0f172a;
        padding-bottom: 20px;
        margin-bottom: 24px;
    }}
    .brand {{
        font-size: 22px;
        font-weight: 800;
        letter-spacing: -0.5px;
        color: #0f172a;
    }}
    .brand-sub {{ font-size: 12px; color: #475569; margin-top: 4px; }}
    .meta-box {{ text-align: right; font-size: 12px; line-height: 1.6; color: #334155; }}
    .info-grid {{
        display: grid;
        grid-template-columns: 1fr 1fr;
        gap: 20px;
        margin-bottom: 24px;
        background: #f8fafc;
        border: 1px solid #e2e8f0;
        border-radius: 8px;
        padding: 16px 20px;
        font-size: 13px;
    }}
    .summary-grid {{
        display: grid;
        grid-template-columns: repeat(5, 1fr);
        gap: 12px;
        margin-bottom: 28px;
    }}
    .summary-card {{
        border: 1px solid #e2e8f0;
        border-radius: 8px;
        padding: 12px 14px;
        background: #fff;
    }}
    .summary-card .lbl {{ font-size: 11px; text-transform: uppercase; color: #64748b; font-weight: 700; }}
    .summary-card .val {{ font-size: 16px; font-weight: 800; margin-top: 4px; color: #0f172a; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
    th {{
        text-align: left;
        padding: 10px 12px;
        background: #f1f5f9;
        border-bottom: 2px solid #cbd5e1;
        font-size: 11px;
        text-transform: uppercase;
        color: #475569;
    }}
    td {{ padding: 10px 12px; border-bottom: 1px solid #e2e8f0; vertical-align: middle; }}
    .footer {{
        margin-top: 32px;
        padding-top: 16px;
        border-top: 1px solid #cbd5e1;
        font-size: 11px;
        color: #64748b;
        display: flex;
        justify-content: space-between;
    }}
    @media print {{
        body {{ background: #fff; padding: 0; }}
        .toolbar {{ display: none !important; }}
        .sheet {{ border: none; box-shadow: none; padding: 16px; max-width: 100%; }}
    }}
</style>
</head>
<body>
    <div class="toolbar">
        <div><strong>Finanza Bank Certified Statement</strong> • {_html.escape(stmt_ref)}</div>
        <div>
            <button onclick="window.print()">Print / Save as PDF</button>
            <button class="secondary" onclick="window.close()">Close Window</button>
        </div>
    </div>
    <div class="sheet">
        <div class="header">
            <div>
                <div class="brand">FINANZA BANK, N.A.</div>
                <div class="brand-sub">Institutional & Private Banking Division • New York, NY 10001 • Member FDIC</div>
            </div>
            <div class="meta-box">
                <div><strong>OFFICIAL STATEMENT OF ACCOUNT</strong></div>
                <div>Statement Ref: <strong>{_html.escape(stmt_ref)}</strong></div>
                <div>Period: <strong>{_html.escape(period_label)}</strong></div>
                <div>Generated: {_html.escape(now.strftime('%b %d, %Y %H:%M UTC'))}</div>
            </div>
        </div>

        <div class="info-grid">
            <div>
                <div style="font-size:11px;text-transform:uppercase;color:#64748b;font-weight:700;margin-bottom:4px;">Account Holder</div>
                <div><strong>{_html.escape(current_user.full_name or 'Valued Client')}</strong></div>
                <div>{_html.escape(current_user.email)}</div>
                <div>KYC Verification Status: <strong>{_html.escape((current_user.kyc_status or 'approved').upper())}</strong></div>
            </div>
            <div>
                <div style="font-size:11px;text-transform:uppercase;color:#64748b;font-weight:700;margin-bottom:4px;">Depository Coordinates</div>
                <div>Primary Account Number: <strong>{_html.escape(primary_acc.account_number)}</strong> ({_html.escape(primary_acc.currency or 'USD')})</div>
                <div>ABA Routing Number: <strong>021000021</strong></div>
                <div>SWIFT / BIC Code: <strong>FNZAUS33XXX</strong></div>
            </div>
        </div>

        <div class="summary-grid">
            <div class="summary-card">
                <div class="lbl">Opening Balance</div>
                <div class="val">${opening_balance:,.2f}</div>
            </div>
            <div class="summary-card">
                <div class="lbl">Total Credits (+)</div>
                <div class="val" style="color:#059669;">+${total_credits:,.2f}</div>
            </div>
            <div class="summary-card">
                <div class="lbl">Total Debits (-)</div>
                <div class="val" style="color:#dc2626;">-${total_debits:,.2f}</div>
            </div>
            <div class="summary-card">
                <div class="lbl">Net Period Change</div>
                <div class="val">{'+' if net_change >= 0 else ''}${net_change:,.2f}</div>
            </div>
            <div class="summary-card" style="background:#eff6ff;border-color:#bfdbfe;">
                <div class="lbl" style="color:#1d4ed8;">Closing Balance</div>
                <div class="val" style="color:#1e40af;">${closing_balance:,.2f}</div>
            </div>
        </div>

        <table>
            <thead>
                <tr>
                    <th>Date (UTC)</th>
                    <th>Reference #</th>
                    <th>Description</th>
                    <th>Category</th>
                    <th>Status</th>
                    <th style="text-align:right;">Amount</th>
                    <th style="text-align:right;">Running Balance</th>
                </tr>
            </thead>
            <tbody>
                {rows_html}
            </tbody>
        </table>

        <div class="footer">
            <div>Finanza Bank, N.A. • Certified Electronic Statement • Member FDIC • Equal Housing Lender</div>
            <div>Page 1 of 1 • Verification Hash: {stmt_ref}</div>
        </div>
    </div>
    <script>{auto_print_script}</script>
</body>
</html>"""
    return HTMLResponse(content=html_doc)


# ============================================================================
# USER NOTIFICATIONS (Standard Banking Alerts - Persisted in Database)
# ============================================================================

@router.get("/notifications")
async def get_user_notifications_endpoint(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
    skip: int = 0,
    limit: int = 50,
):
    """
    Get user's real persistent banking notifications.
    If user has zero notifications in DB, generates baseline real alerts from account & history.
    """
    result = await db_session.execute(
        select(DBNotification)
        .where(DBNotification.user_id == current_user.id)
        .order_by(DBNotification.created_at.desc())
        .offset(skip)
        .limit(limit)
    )
    notifications = result.scalars().all()
    if notifications:
        return [
            {
                "id": n.id,
                "user_id": n.user_id,
                "title": n.title,
                "message": n.message,
                "notification_type": n.notification_type or "alert",
                "is_read": bool(n.is_read),
                "created_at": n.created_at.isoformat() if n.created_at else datetime.utcnow().isoformat()
            }
            for n in notifications
        ]

    # Generate initial real baseline alerts if user has 0 notifications
    created = []
    now = datetime.utcnow()

    # 1. Welcome & Security Notice
    notif_welcome = DBNotification(
        user_id=current_user.id,
        title="Welcome to Finanza Online Banking",
        message="Your banking profile is established with multi-layered encryption. 24/7 transaction monitoring is active.",
        notification_type="security",
        is_read=False,
        created_at=current_user.created_at or now
    )
    db_session.add(notif_welcome)
    created.append(notif_welcome)

    # 2. Account Alert
    accts_res = await db_session.execute(
        select(Account).where(Account.owner_id == current_user.id)
    )
    for acct in accts_res.scalars().all():
        acct_notif = DBNotification(
            user_id=current_user.id,
            title=f"{acct.account_type.capitalize()} Account #{acct.account_number} Active",
            message=f"Your {acct.account_type} account (#{acct.account_number}) is ready with currency {acct.currency}.",
            notification_type="alert",
            is_read=False,
            created_at=acct.created_at or now
        )
        db_session.add(acct_notif)
        created.append(acct_notif)

    # 3. KYC Status Notice
    kyc_st = getattr(current_user, 'kyc_status', 'not_started')
    if kyc_st and kyc_st != 'not_started':
        title = "KYC Verification Approved" if kyc_st == "approved" else f"KYC Status: {kyc_st.capitalize()}"
        msg = "Your identity verification documents have been approved. All higher transaction limits are unlocked." if kyc_st == "approved" else f"Your identity verification is currently {kyc_st}."
        kyc_notif = DBNotification(
            user_id=current_user.id,
            title=title,
            message=msg,
            notification_type="kyc",
            is_read=False,
            created_at=now
        )
        db_session.add(kyc_notif)
        created.append(kyc_notif)

    # 4. Recent Transactions
    tx_res = await db_session.execute(
        select(Transaction)
        .where(Transaction.user_id == current_user.id)
        .order_by(Transaction.created_at.desc())
        .limit(5)
    )
    for tx in tx_res.scalars().all():
        direction_label = "Credit" if tx.direction == "credit" else "Debit"
        tx_notif = DBNotification(
            user_id=current_user.id,
            title=f"Transaction: {tx.transaction_type.capitalize()}",
            message=f"{direction_label} of ${float(tx.amount):,.2f} ({tx.status.capitalize()}). Ref: {tx.reference_number or tx.id}",
            notification_type="transaction",
            is_read=False,
            created_at=tx.created_at or now
        )
        db_session.add(tx_notif)
        created.append(tx_notif)

    try:
        await db_session.commit()
        for item in created:
            await db_session.refresh(item)
    except Exception:
        await db_session.rollback()
        return []

    return [
        {
            "id": n.id,
            "user_id": n.user_id,
            "title": n.title,
            "message": n.message,
            "notification_type": n.notification_type or "alert",
            "is_read": bool(n.is_read),
            "created_at": n.created_at.isoformat() if n.created_at else now.isoformat()
        }
        for n in sorted(created, key=lambda x: x.created_at or now, reverse=True)
    ]


@router.post("/notifications/{notification_id}/read")
async def mark_user_notification_read_api(
    notification_id: int,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Mark a notification as read in the database."""
    res = await db_session.execute(
        select(DBNotification).where(
            DBNotification.id == notification_id,
            DBNotification.user_id == current_user.id
        )
    )
    notif = res.scalar_one_or_none()
    if not notif:
        raise HTTPException(status_code=404, detail="Notification not found")

    notif.is_read = True
    db_session.add(notif)
    await db_session.commit()
    await db_session.refresh(notif)
    return {"success": True, "id": notif.id, "is_read": True}


@router.delete("/notifications")
async def clear_all_notifications_endpoint(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Clear all notifications for the authenticated user from the database."""
    await db_session.execute(
        delete(DBNotification).where(DBNotification.user_id == current_user.id)
    )
    await db_session.commit()
    return {"success": True, "message": "All notifications cleared"}


@router.delete("/notifications/{notification_id}")
async def delete_single_notification_endpoint(
    notification_id: int,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Delete a single notification from the database."""
    res = await db_session.execute(
        select(DBNotification).where(
            DBNotification.id == notification_id,
            DBNotification.user_id == current_user.id
        )
    )
    notif = res.scalar_one_or_none()
    if not notif:
        raise HTTPException(status_code=404, detail="Notification not found")
    await db_session.delete(notif)
    await db_session.commit()
    return {"success": True, "id": notification_id}


@router.get("/notifications/unread-count")
@router.get("/notifications/unread/count")
async def get_user_notifications_unread_count(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Get count of unread notifications for navbar bell icon."""
    res = await db_session.execute(
        select(func.count(DBNotification.id)).where(
            DBNotification.user_id == current_user.id,
            DBNotification.is_read == False
        )
    )
    count = res.scalar() or 0
    return {"unread_count": count}


# ============================================================================
# USER KYC SUBMISSIONS & SUBMIT (/api/user/kyc-submissions & /api/user/kyc/submit)
# ============================================================================

async def handle_unified_kyc_submission(
    request: Request,
    db_session: AsyncSession,
    current_user: User,
) -> dict:
    """
    Unified KYC submission handler supporting both multipart/form-data (file uploads)
    and application/json. Updates User, KYCInfo, AND creates/updates KYCSubmission
    so the submission is immediately visible in both User History and Admin KYC Review.
    """
    import os
    import time
    from pathlib import Path as _KycPath

    import secrets as _ksec
    from security_validators import (
        sanitize_kyc_upload, mask_document_number, hash_document_fingerprint
    )
    from config import settings as _app_settings
    from otp_service import otp_service as _otp_svc

    upload_dir = _KycPath("private") / "uploads" / "kyc"
    upload_dir.mkdir(parents=True, exist_ok=True)

    full_name = ""
    date_of_birth_str = ""
    document_type = "passport"
    document_number = ""
    address = ""
    front_url = None
    back_url = None
    selfie_url = None
    liveness_verified = False
    liveness_key_to_consume = None

    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await request.form()
        full_name = str(form.get("full_name") or "").strip()
        date_of_birth_str = str(form.get("date_of_birth") or "").strip()
        document_type = str(form.get("document_type") or "passport").strip()
        document_number = str(form.get("document_number") or "").strip()
        address = str(form.get("address") or "").strip()
        liveness_token = str(form.get("liveness_token") or "").strip()

        doc_front = form.get("document_front") or form.get("file") or form.get("id_front")
        doc_back = form.get("document_back") or form.get("id_back") or form.get("proof_of_address")
        doc_selfie = form.get("selfie") or form.get("selfie_liveness")

        ts = int(time.time())
        if doc_front and hasattr(doc_front, "read") and getattr(doc_front, "filename", None):
            raw_c = await doc_front.read()
            if raw_c:
                ok_f, err_f, clean_f, ext_f = sanitize_kyc_upload(raw_c, doc_front.filename, allow_pdf=True, min_image_dim=100)
                if not ok_f:
                    raise HTTPException(status_code=400, detail=f"Front ID rejected: {err_f}")
                fname = f"kyc_u{current_user.id}_front_{ts}_{_ksec.token_hex(4)}{ext_f}"
                (upload_dir / fname).write_bytes(clean_f)
                front_url = f"/api/v1/kyc/files/{current_user.id}/{fname}"

        if doc_back and hasattr(doc_back, "read") and getattr(doc_back, "filename", None):
            raw_b = await doc_back.read()
            if raw_b:
                ok_b, err_b, clean_b, ext_b = sanitize_kyc_upload(raw_b, doc_back.filename, allow_pdf=True, min_image_dim=100)
                if not ok_b:
                    raise HTTPException(status_code=400, detail=f"Back ID / Proof rejected: {err_b}")
                fname = f"kyc_u{current_user.id}_back_{ts}_{_ksec.token_hex(4)}{ext_b}"
                (upload_dir / fname).write_bytes(clean_b)
                back_url = f"/api/v1/kyc/files/{current_user.id}/{fname}"

        if doc_selfie and hasattr(doc_selfie, "read") and getattr(doc_selfie, "filename", None):
            raw_s = await doc_selfie.read()
            if raw_s:
                ok_s, err_s, clean_s, ext_s = sanitize_kyc_upload(raw_s, doc_selfie.filename, allow_pdf=False, min_image_dim=120)
                if not ok_s:
                    raise HTTPException(status_code=400, detail=f"Selfie liveness image rejected: {err_s}")
                if liveness_token:
                    l_key = f"finanza:liveness:{liveness_token}"
                    l_raw = _otp_svc._get(l_key)
                    if not l_raw:
                        raise HTTPException(status_code=400, detail="Liveness challenge expired. Please recapture selfie.")
                    l_rec = json.loads(l_raw)
                    if l_rec.get("user_id") != current_user.id:
                        raise HTTPException(status_code=403, detail="Invalid liveness challenge token.")
                    liveness_key_to_consume = l_key
                    liveness_verified = True
                fname = f"kyc_u{current_user.id}_selfie_{ts}_{_ksec.token_hex(4)}{ext_s}"
                (upload_dir / fname).write_bytes(clean_s)
                selfie_url = f"/api/v1/kyc/files/{current_user.id}/{fname}"
    else:
        try:
            body = await request.json()
        except Exception:
            body = {}
        full_name = str(body.get("full_name") or current_user.full_name or "").strip()
        date_of_birth_str = str(body.get("date_of_birth") or "").strip()
        document_type = str(body.get("document_type") or "passport").strip()
        document_number = str(body.get("document_number") or "").strip()
        address = str(body.get("address") or getattr(current_user, "address", "") or "").strip()
        front_url = body.get("document_front_url") or body.get("id_front_path")
        back_url = body.get("document_back_url") or body.get("id_back_path")
        selfie_url = body.get("selfie_url")

    if not document_type:
        document_type = "passport"
    if not document_number:
        raise HTTPException(status_code=400, detail="Document / Passport Number is required.")

    now = datetime.utcnow()
    parsed_dob = None
    if date_of_birth_str:
        try:
            parsed_dob = datetime.fromisoformat(date_of_birth_str[:10])
            age_years = (now - parsed_dob).days / 365.25
            if age_years < 18:
                raise HTTPException(status_code=400, detail="Applicants must be at least 18 years old.")
        except HTTPException:
            raise
        except Exception:
            parsed_dob = None

    doc_fp = hash_document_fingerprint(document_type, document_number, _app_settings.SECRET_KEY)
    dup_res = await db_session.execute(
        select(KYCInfo).where(
            KYCInfo.document_number == document_number,
            KYCInfo.user_id != current_user.id,
        )
    )
    if dup_res.scalars().first():
        raise HTTPException(status_code=409, detail="This identity document number is already associated with another account.")

    # 1. Update User record
    if full_name:
        current_user.full_name = full_name
    if address and hasattr(current_user, "address"):
        current_user.address = address
    current_user.kyc_status = "pending"
    db_session.add(current_user)

    # 2. Update UserSettings address/dob if present
    us_res = await db_session.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    user_settings = us_res.scalars().first()
    if not user_settings:
        user_settings = UserSettings(user_id=current_user.id, preferences="{}")
        db_session.add(user_settings)
    if address:
        user_settings.address = address
    try:
        prefs = json.loads(user_settings.preferences) if user_settings.preferences else {}
    except Exception:
        prefs = {}
    if address:
        prefs["address"] = address
    if date_of_birth_str:
        prefs["date_of_birth"] = date_of_birth_str
    prefs["id_type"] = document_type
    prefs["id_number"] = mask_document_number(document_number)
    prefs["doc_fingerprint"] = doc_fp
    if selfie_url:
        prefs["kyc_selfie_url"] = selfie_url
        prefs["kyc_liveness_verified"] = liveness_verified
    user_settings.preferences = json.dumps(prefs)
    db_session.add(user_settings)

    # 3. Upsert KYCInfo record
    info_res = await db_session.execute(select(KYCInfo).where(KYCInfo.user_id == current_user.id))
    kyc_info = info_res.scalars().first()
    if not kyc_info:
        kyc_info = KYCInfo(user_id=current_user.id)
        db_session.add(kyc_info)

    kyc_info.email = current_user.email
    kyc_info.document_type = document_type
    kyc_info.document_number = document_number
    if parsed_dob:
        kyc_info.date_of_birth = parsed_dob
    if front_url:
        kyc_info.id_front_path = front_url
        kyc_info.id_front_uploaded = True
    elif not kyc_info.id_front_path:
        kyc_info.id_front_uploaded = True
    if back_url:
        kyc_info.id_back_path = back_url
        kyc_info.id_back_uploaded = True
        kyc_info.proof_of_address_path = back_url
        kyc_info.proof_of_address_uploaded = True
    elif front_url and not kyc_info.proof_of_address_path:
        kyc_info.proof_of_address_path = front_url
        kyc_info.proof_of_address_uploaded = True

    kyc_info.status = "pending"
    kyc_info.kyc_status = "pending"
    kyc_info.rejection_reason = None
    kyc_info.kyc_submitted = True
    kyc_info.submission_locked = True
    kyc_info.submitted_at = now
    kyc_info.documents_submitted_at = now
    kyc_info.submission_timestamp = now
    db_session.add(kyc_info)

    # 4. Create or update KYCSubmission record (so Admin KYC portal sees it immediately)
    sub_res = await db_session.execute(
        select(KYCSubmission)
        .where(KYCSubmission.user_id == current_user.id, KYCSubmission.status == "pending")
        .order_by(KYCSubmission.submitted_at.desc())
    )
    kyc_sub = sub_res.scalars().first()
    if not kyc_sub:
        kyc_sub = KYCSubmission(
            user_id=current_user.id,
            document_type=document_type,
            document_file_path=front_url or kyc_info.id_front_path or "/img/logo.png",
            status="pending",
            submitted_at=now,
        )
        db_session.add(kyc_sub)
    else:
        kyc_sub.document_type = document_type
        if front_url:
            kyc_sub.document_file_path = front_url
        kyc_sub.status = "pending"
        kyc_sub.submitted_at = now
        kyc_sub.reviewed_at = None
        db_session.add(kyc_sub)

    # 5. Create persistent notification for user
    notif = DBNotification(
        user_id=current_user.id,
        title="KYC Verification Submitted",
        message=f"Your {document_type.replace('_', ' ').title()} ({document_number}) has been submitted to Finanza Compliance for review.",
        notification_type="kyc",
        is_read=False,
        created_at=now,
    )
    db_session.add(notif)

    await db_session.commit()
    if liveness_key_to_consume:
        try:
            _otp_svc._delete(liveness_key_to_consume)
        except Exception:
            pass
    await db_session.refresh(kyc_info)
    await db_session.refresh(kyc_sub)

    return {
        "success": True,
        "status": "success",
        "message": "Your KYC identity verification has been submitted for compliance review.",
        "kyc_id": kyc_sub.id,
        "submission_id": kyc_sub.id,
        "kyc_status": "pending",
        "kyc_submitted": True,
        "submission_locked": True,
        "submission_timestamp": now.isoformat(),
        "user_email": current_user.email,
        "document_type": document_type,
        "document_number": mask_document_number(document_number),
        "document_front_url": kyc_sub.document_file_path,
        "document_back_url": kyc_info.id_back_path,
        "selfie_url": selfie_url,
        "liveness_verified": liveness_verified,
    }


@router.post("/kyc/submit")
@router.post("/kyc-submissions")
async def submit_user_kyc_endpoint(
    request: Request,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Submit KYC verification documents and personal information from the User Portal."""
    return await handle_unified_kyc_submission(request, db_session, current_user)


@router.get("/kyc-submissions")
async def get_user_kyc_submissions(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """
    Get user's identity verification (KYC) submissions history.
    Combines records from KYCSubmission and KYCInfo so user and admin views are 100% synchronized.
    """
    info_res = await db_session.execute(
        select(KYCInfo).where(KYCInfo.user_id == current_user.id)
    )
    kyc_info = info_res.scalars().first()

    sub_res = await db_session.execute(
        select(KYCSubmission)
        .where(KYCSubmission.user_id == current_user.id)
        .order_by(KYCSubmission.submitted_at.desc())
    )
    submissions = sub_res.scalars().all()

    results = []
    if submissions:
        for s in submissions:
            results.append({
                "id": s.id,
                "user_id": s.user_id,
                "document_type": s.document_type or (kyc_info.document_type if kyc_info else "Government ID"),
                "document_number": ("*" * max(0, len(kyc_info.document_number) - 4) + kyc_info.document_number[-4:]) if (kyc_info and kyc_info.document_number) else f"DOC-{s.id:06d}",
                "status": s.status or "pending",
                "rejection_reason": (kyc_info.rejection_reason if kyc_info and s.status == "rejected" else None),
                "submitted_at": s.submitted_at.isoformat() if s.submitted_at else datetime.utcnow().isoformat(),
                "reviewed_at": s.reviewed_at.isoformat() if s.reviewed_at else None,
                "approved_at": (kyc_info.approved_at.isoformat() if kyc_info and kyc_info.approved_at else (s.reviewed_at.isoformat() if s.reviewed_at and s.status == "approved" else None)),
                "document_front_url": s.document_file_path or (kyc_info.id_front_path if kyc_info else None),
                "document_back_url": kyc_info.id_back_path if kyc_info else None,
                "id_front_uploaded": bool(s.document_file_path or (kyc_info and kyc_info.id_front_uploaded)),
                "id_back_uploaded": bool(kyc_info and kyc_info.id_back_uploaded),
                "proof_of_address_uploaded": bool(kyc_info and kyc_info.proof_of_address_uploaded),
            })
        return results

    if kyc_info and (kyc_info.kyc_submitted or kyc_info.document_type or kyc_info.document_number):
        return [{
            "id": kyc_info.id,
            "user_id": kyc_info.user_id,
            "document_type": kyc_info.document_type or "Government ID",
            "document_number": kyc_info.document_number or "",
            "status": kyc_info.status or current_user.kyc_status or "pending",
            "rejection_reason": kyc_info.rejection_reason,
            "submitted_at": kyc_info.submitted_at.isoformat() if kyc_info.submitted_at else datetime.utcnow().isoformat(),
            "reviewed_at": kyc_info.reviewed_at.isoformat() if kyc_info.reviewed_at else None,
            "approved_at": kyc_info.approved_at.isoformat() if kyc_info.approved_at else None,
            "document_front_url": kyc_info.id_front_path,
            "document_back_url": kyc_info.id_back_path,
            "id_front_uploaded": bool(kyc_info.id_front_uploaded),
            "id_back_uploaded": bool(kyc_info.id_back_uploaded),
            "proof_of_address_uploaded": bool(kyc_info.proof_of_address_uploaded),
        }]

    if getattr(current_user, 'kyc_status', None) == 'approved' or getattr(current_user, 'is_verified', False):
        return [{
            "id": 1,
            "user_id": current_user.id,
            "document_type": "Government Photo ID",
            "document_number": getattr(current_user, 'account_number', 'VERIFIED'),
            "status": "approved",
            "rejection_reason": None,
            "submitted_at": current_user.created_at.isoformat() if current_user.created_at else datetime.utcnow().isoformat(),
            "approved_at": datetime.utcnow().isoformat(),
        }]
    return []


# ============================================================================
# USER SETTINGS (/api/user/settings)
# ============================================================================

@router.get("/settings")
async def get_user_settings_endpoint(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """
    Get current user's security & notification settings.
    """
    res = await db_session.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings_obj = res.scalars().first()
    two_factor = bool(
        getattr(current_user, 'mfa_enabled', False) or
        (settings_obj and settings_obj.two_factor_enabled)
    )
    return {
        "user_id": current_user.id,
        "two_factor_enabled": two_factor,
        "email_notifications": settings_obj.email_notifications if settings_obj else True,
        "sms_notifications": settings_obj.sms_notifications if settings_obj else False,
        "phone_number": getattr(current_user, 'phone_number', None) or (settings_obj.phone_number if settings_obj else None),
        "address": getattr(current_user, 'address', None) or (settings_obj.address if settings_obj else None),
    }


@router.post("/2fa/enable")
async def enable_user_two_factor(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Enable two-factor authentication (TOTP + backup codes) for the current user."""
    from mfa_service import MFAService
    from models import Notification as DBNotification
    from auth_utils import get_password_hash

    secret = MFAService.decrypt_secret(getattr(current_user, "mfa_secret", None))
    if not secret:
        secret = MFAService.generate_secret()
        current_user.mfa_secret = MFAService.encrypt_secret(secret)

    backup_codes = MFAService.generate_backup_codes(8)
    hashed_codes = [get_password_hash(c) for c in backup_codes]
    current_user.mfa_backup_codes = ",".join(hashed_codes)
    current_user.mfa_enabled = True
    current_user.mfa_enabled_at = datetime.utcnow()

    res = await db_session.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings_obj = res.scalars().first()
    if settings_obj:
        settings_obj.two_factor_enabled = True
    else:
        db_session.add(UserSettings(user_id=current_user.id, two_factor_enabled=True))

    try:
        db_session.add(DBNotification(
            user_id=current_user.id,
            title="Two-Factor Authentication Enabled",
            message="2FA / MFA protection is now active on your account. Future logins will require verification.",
            notification_type="security",
            is_read=False,
        ))
    except Exception:
        pass

    await db_session.commit()

    qr_code = None
    provisioning_uri = MFAService.get_provisioning_uri(secret, current_user.email, app_name="Finanza Bank")
    try:
        qr_code = MFAService.generate_qr_code(provisioning_uri)
    except Exception:
        pass

    return {
        "success": True,
        "two_factor_enabled": True,
        "secret": secret,
        "provisioning_uri": provisioning_uri,
        "qr_code": qr_code,
        "backup_codes": backup_codes,
        "message": "Two-factor authentication enabled. Scan the QR code or save your secret key and backup codes.",
    }


@router.post("/2fa/disable")
async def disable_user_two_factor(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Disable two-factor authentication for the current user."""
    current_user.mfa_enabled = False
    res = await db_session.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings_obj = res.scalars().first()
    if settings_obj:
        settings_obj.two_factor_enabled = False
    await db_session.commit()
    return {"success": True, "two_factor_enabled": False, "message": "Two-factor authentication disabled"}


@router.get("/policies")
async def list_user_insurance_policies(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """List the user's active insurance policies from the Policy table (plus any legacy insurance investments)."""
    from models import Policy, Investment

    res = await db_session.execute(
        select(Policy).where(Policy.user_id == current_user.id).order_by(Policy.id.desc())
    )
    policies = res.scalars().all()
    items = [
        {
            "id": p.id,
            "policy_number": p.policy_number or f"POL-{1000 + p.id}",
            "policy_type": p.policy_type or "Protection Policy",
            "coverage_amount": float(p.coverage_amount or 500000.0),
            "premium": float(p.premium or 0.0),
            "amount": float(p.premium or 0.0),
            "purpose": p.policy_type or "Protection Policy",
            "status": p.status or "active",
            "start_date": p.start_date.isoformat() if p.start_date else None,
            "renewal_date": p.renewal_date.isoformat() if p.renewal_date else None,
            "created_at": p.created_at.isoformat() if p.created_at else datetime.utcnow().isoformat(),
        }
        for p in policies
    ]

    # Backward compatibility: include any legacy insurance rows stored in Investment
    inv_res = await db_session.execute(
        select(Investment).where(
            Investment.user_id == current_user.id,
            func.lower(Investment.investment_type) == "insurance",
        )
    )
    for inv in inv_res.scalars().all():
        items.append({
            "id": inv.id,
            "policy_number": f"POL-{1000 + inv.id}",
            "policy_type": inv.purpose or "Protection Policy",
            "coverage_amount": 500000.0,
            "premium": float(inv.amount or 0.0),
            "amount": float(inv.amount or 0.0),
            "purpose": inv.purpose or "Protection Policy",
            "status": inv.status or "active",
            "created_at": inv.created_at.isoformat() if inv.created_at else datetime.utcnow().isoformat(),
        })
    return items


@router.post("/policies")
async def create_user_insurance_policy(
    payload: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Bind a new insurance policy, debit the initial premium from the user's primary account, and record Policy + Transaction + Ledger."""
    from decimal import Decimal
    import uuid
    from models import Policy, Ledger

    plan_type = (payload.get("policy_type") or payload.get("purpose") or "Executive Life & Family Shield").strip()
    beneficiary = (payload.get("beneficiary") or "").strip()
    if beneficiary and beneficiary not in plan_type:
        full_policy_title = f"{plan_type} (Beneficiary: {beneficiary})"
    else:
        full_policy_title = plan_type

    BANK_INSURANCE_PLANS = {
        "executive life & family shield": (150.0, 500000.0),
        "premier global health & medical": (240.0, 1000000.0),
        "residential property & casualty": (180.0, 750000.0),
        "cyber, wire & identity protection": (45.0, 250000.0),
        "comprehensive health & travel": (240.0, 1000000.0),
        "commercial & cyber liability": (45.0, 250000.0),
    }
    plan_key = plan_type.lower()
    if plan_key in BANK_INSURANCE_PLANS:
        premium, coverage_amount = BANK_INSURANCE_PLANS[plan_key]
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported insurance plan: {plan_type}")

    primary_cand = await _get_or_create_primary_account(db_session, current_user)
    acc_res = await db_session.execute(select(Account).where(Account.id == primary_cand.id).with_for_update())
    source_account = acc_res.scalar_one()
    if (getattr(source_account, "status", "active") or "active").lower() in ("frozen", "suspended", "closed", "locked"):
        raise HTTPException(status_code=403, detail=f"Account {source_account.account_number} is currently {source_account.status}.")
    available = float(source_account.balance or 0)
    if available < premium:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient funds in account {source_account.account_number}. Available: ${available:,.2f}, Required: ${premium:,.2f}",
        )

    source_account.balance = Decimal(str(round(available - premium, 2)))
    db_session.add(source_account)

    now = datetime.utcnow()
    policy_num = f"POL-{now.strftime('%Y%m')}-{uuid.uuid4().hex[:6].upper()}"
    policy = Policy(
        user_id=current_user.id,
        policy_number=policy_num,
        policy_type=full_policy_title,
        coverage_amount=Decimal(str(round(coverage_amount, 2))),
        premium=Decimal(str(round(premium, 2))),
        start_date=now,
        renewal_date=now + timedelta(days=365),
        status="active",
    )
    db_session.add(policy)
    await db_session.flush()

    txn = Transaction(
        user_id=current_user.id,
        account_id=source_account.id,
        amount=Decimal(str(round(premium, 2))),
        transaction_type="insurance_premium",
        direction="debit",
        status="completed",
        description=f"Insurance Policy Bound: {full_policy_title} ({policy_num})",
        reference_number=policy_num,
        kyc_status_at_time=current_user.kyc_status,
    )
    db_session.add(txn)
    await db_session.flush()

    ledger_entry = Ledger(
        user_id=current_user.id,
        entry_type="debit",
        amount=Decimal(str(round(premium, 2))),
        transaction_id=txn.id,
        destination_user_id=1,
        description=f"Insurance premium for {policy_num}",
        status="posted",
        posted_at=now,
    )
    db_session.add(ledger_entry)
    await db_session.commit()
    await db_session.refresh(policy)

    return {
        "success": True,
        "id": policy.id,
        "policy_number": policy.policy_number,
        "policy_type": policy.policy_type,
        "coverage_amount": float(policy.coverage_amount or coverage_amount),
        "premium": float(policy.premium or premium),
        "status": policy.status,
        "new_balance": float(source_account.balance or 0),
        "created_at": policy.created_at.isoformat() if policy.created_at else now.isoformat(),
    }


@router.get("/claims")
async def list_user_insurance_claims(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """List insurance claims filed by the current user."""
    from models import Policy, Claim

    res = await db_session.execute(
        select(Claim, Policy)
        .join(Policy, Claim.policy_id == Policy.id)
        .where(Policy.user_id == current_user.id)
        .order_by(Claim.id.desc())
    )
    rows = res.all()
    return [
        {
            "id": c.id,
            "policy_id": c.policy_id,
            "policy_number": p.policy_number,
            "claim_number": c.claim_number,
            "amount": float(c.amount or 0),
            "status": c.status,
            "description": c.description,
            "submitted_at": c.submitted_at.isoformat() if c.submitted_at else None,
        }
        for c, p in rows
    ]


@router.post("/claims")
async def create_user_insurance_claim(
    payload: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """File a new claim against one of the user's insurance policies."""
    from decimal import Decimal
    import uuid
    from models import Policy, Claim

    policy_id = payload.get("policy_id")
    res = await db_session.execute(
        select(Policy).where(Policy.id == int(policy_id), Policy.user_id == current_user.id)
    ) if policy_id else await db_session.execute(
        select(Policy).where(Policy.user_id == current_user.id).order_by(Policy.id.desc())
    )
    policy = res.scalars().first()
    if not policy:
        raise HTTPException(status_code=404, detail="Active insurance policy not found")

    amount = float(payload.get("amount") or 0)
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Claim amount must be greater than $0.00")

    claim_num = f"CLM-{uuid.uuid4().hex[:8].upper()}"
    claim = Claim(
        policy_id=policy.id,
        claim_number=claim_num,
        amount=Decimal(str(round(amount, 2))),
        status="pending",
        description=(payload.get("description") or "Insurance claim submission").strip(),
    )
    db_session.add(claim)
    await db_session.commit()
    await db_session.refresh(claim)

    return {
        "success": True,
        "id": claim.id,
        "claim_number": claim.claim_number,
        "policy_id": policy.id,
        "policy_number": policy.policy_number,
        "amount": float(claim.amount),
        "status": claim.status,
    }
