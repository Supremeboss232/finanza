"""Transfers and money movement API routes."""

from fastapi import APIRouter, Depends, Header, HTTPException, status, Body
import hashlib
import math
from typing import List, Optional
from datetime import datetime
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from decimal import Decimal
import uuid
import json

from deps import get_current_user, SessionDep, CurrentUserDep
from database import SessionLocal
from models import User as DBUser, Transaction as DBTransaction, Account as DBAccount, Notification as DBNotification
from schemas import TransactionCreate, User
from pydantic import BaseModel
import crud
from transaction_validator import TransactionValidator
from balance_service_ledger import BalanceServiceLedger
from ledger_service import LedgerService
from ws_manager import manager
from account_id_enforcement import account_id_enforcement

router = APIRouter(
    prefix="/api",
    tags=["transfers"],
    dependencies=[Depends(get_current_user)]
)

class TransferRequest(BaseModel):
    recipient_id: int
    amount: float
    description: Optional[str] = None

@router.post("/transfers", status_code=status.HTTP_201_CREATED)
async def create_transfer(
    transfer_data: TransferRequest = Body(...),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    x_step_up_token: Optional[str] = Header(None, alias="X-Step-Up-Token"),
    current_user: DBUser = Depends(get_current_user),
    db_session: SessionDep = None
):
    """
    Create a new transfer between users.
    
    [FIX] CRITICAL FIX: Creates TWO transaction records (sender debit, recipient credit)
    
    Validates:
    - Amount must be positive and within limits
    - Sender must have account (RULE 1)
    - Recipient must have account (RULE 1)
    - Sender must have sufficient balance (RULE 3)
    - Both must have valid KYC status (RULE 2)
    
    IMPORTANT: Transfer creates:
    1. Debit transaction for sender (reduces balance)
    2. Credit transaction for recipient (increases balance)
    3. Ledger entries for both
    4. Both synced atomically
    """
    try:
        from decimal import InvalidOperation
        from config import settings as _tr_settings
        from otp_service import otp_service as _otp_svc
        import webauthn_service as _wa

        is_admin_user = current_user.email == _tr_settings.ADMIN_EMAIL or bool(getattr(current_user, "is_admin", False))
        if not is_admin_user and not bool(getattr(current_user, "is_verified", False)):
            raise HTTPException(
                status_code=403,
                detail="Email verification is required before initiating transfers. Please verify your email first."
            )

        recipient_id = transfer_data.recipient_id
        if recipient_id == current_user.id:
            raise HTTPException(status_code=400, detail="Cannot transfer to yourself")
        try:
            amount_dec = Decimal(str(transfer_data.amount)).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError, TypeError):
            raise HTTPException(status_code=400, detail="Invalid transfer amount")
        if not amount_dec.is_finite() or amount_dec <= Decimal("0"):
            raise HTTPException(status_code=400, detail="Amount must be greater than 0")
        amount = float(amount_dec)
        description = (transfer_data.description or "Transfer between users")[:255]

        from jurisdiction_policy import enforce_jurisdiction_policy
        profile = await enforce_jurisdiction_policy(
            db_session,
            current_user,
            rail="internal",
            amount_usd=amount_dec,
            is_admin_override=bool(getattr(current_user, "is_admin", False)),
        )

        from transfer_auth import enforce_transfer_step_up
        await enforce_transfer_step_up(
            db_session,
            current_user,
            amount_dec=amount_dec,
            sca_threshold=profile.sca_step_up_threshold_usd,
            x_step_up_token=x_step_up_token,
            country_code=profile.country_code,
        )

        # Idempotency check (24h window) to prevent duplicate transfers on retries
        idem_store_key = None
        idem_req_hash = hashlib.sha256(
            f"{current_user.id}:{recipient_id}:{amount_dec}:{description}".encode("utf-8")
        ).hexdigest()
        if idempotency_key:
            clean_idem = idempotency_key.strip()[:128]
            idem_store_key = f"finanza:idem:tr:{current_user.id}:{clean_idem}"
            cached_raw = _otp_svc._get(idem_store_key)
            if cached_raw:
                cached = json.loads(cached_raw)
                if cached.get("req_hash") != idem_req_hash:
                    raise HTTPException(status_code=409, detail="Idempotency-Key reused with different transfer parameters.")
                return cached["response"]

        # Validate transfer using TransactionValidator
        is_valid, reason = await TransactionValidator.validate_transfer(
            db=db_session,
            sender_id=current_user.id,
            recipient_id=recipient_id,
            amount=amount
        )
        if not is_valid:
            raise HTTPException(status_code=400, detail=reason)

        # Look up account IDs first, then acquire FOR UPDATE locks in ascending Account.id order (deadlock-free)
        sender_id_res = await db_session.execute(
            select(DBAccount.id).where(DBAccount.owner_id == current_user.id).order_by(DBAccount.id.asc()).limit(1)
        )
        sender_acc_id = sender_id_res.scalar_one_or_none()
        if not sender_acc_id:
            raise HTTPException(status_code=400, detail="Sender has no account")

        recipient_result = await db_session.execute(
            select(DBUser).where(DBUser.id == recipient_id)
        )
        recipient = recipient_result.scalar_one_or_none()
        if not recipient:
            raise HTTPException(status_code=404, detail="Recipient not found")

        recipient_id_res = await db_session.execute(
            select(DBAccount.id).where(DBAccount.owner_id == recipient_id).order_by(DBAccount.id.asc()).limit(1)
        )
        recipient_acc_id = recipient_id_res.scalar_one_or_none()
        if not recipient_acc_id:
            raise HTTPException(status_code=400, detail="Recipient has no account")

        ordered_ids = sorted({sender_acc_id, recipient_acc_id})
        locked_res = await db_session.execute(
            select(DBAccount).where(DBAccount.id.in_(ordered_ids)).order_by(DBAccount.id.asc()).with_for_update()
        )
        locked_map = {a.id: a for a in locked_res.scalars().all()}
        sender_account = locked_map.get(sender_acc_id)
        recipient_account = locked_map.get(recipient_acc_id)

        if not sender_account:
            raise HTTPException(status_code=400, detail="Sender has no account")

        is_valid, reason = await account_id_enforcement.validate_account_ownership(
            db=db_session,
            user_id=current_user.id,
            account_id=sender_account.id
        )
        if not is_valid:
            raise HTTPException(status_code=403, detail=f"Account validation failed: {reason}")
        
        if not recipient_account:
            raise HTTPException(status_code=400, detail="Recipient has no account")
        
        # [FIX] ENFORCEMENT: Validate recipient account ownership
        is_valid, reason = await account_id_enforcement.validate_account_ownership(
            db=db_session,
            user_id=recipient_id,
            account_id=recipient_account.id
        )
        if not is_valid:
            raise HTTPException(status_code=403, detail=f"Recipient account validation failed: {reason}")

        # Enforce account status, active holds, and balance UNDER the FOR UPDATE lock (eliminates TOCTOU double-spend)
        if (getattr(sender_account, "status", "active") or "active").lower() in ("frozen", "suspended", "closed", "locked"):
            raise HTTPException(status_code=403, detail=f"Sender account is {sender_account.status}")
        if (getattr(recipient_account, "status", "active") or "active").lower() in ("frozen", "suspended", "closed", "locked"):
            raise HTTPException(status_code=403, detail=f"Recipient account is {recipient_account.status}")

        hold_total = Decimal("0.00")
        try:
            from models import AccountHold, DepositHold
            from sqlalchemy import func as _sql_func
            acct_hold_res = await db_session.execute(
                select(AccountHold).where(
                    AccountHold.account_id == sender_account.id,
                    AccountHold.released_at == None,
                )
            )
            active_acct_hold = acct_hold_res.scalars().first()
            if active_acct_hold:
                raise HTTPException(
                    status_code=403,
                    detail=f"Outbound transfers are blocked due to an active account hold: {active_acct_hold.reason}",
                )
            dep_hold_res = await db_session.execute(
                select(_sql_func.coalesce(_sql_func.sum(DepositHold.hold_amount), 0)).where(
                    DepositHold.account_id == sender_account.id,
                    DepositHold.status == "active",
                )
            )
            hold_total = Decimal(str(dep_hold_res.scalar() or 0)).quantize(Decimal("0.01"))
        except HTTPException:
            raise
        except Exception:
            pass

        locked_bal = Decimal(str(sender_account.balance or 0)).quantize(Decimal("0.01"))
        if (locked_bal - hold_total) < amount_dec:
            raise HTTPException(status_code=400, detail="Insufficient available balance after holds")
        
        # Generate reference number for audit trail
        reference_number = str(uuid.uuid4())
        
        # Determine transaction status based on sender's KYC
        # (recipient KYC also checked, but sender's matters for availability)
        status_to_set = "completed" if current_user.kyc_status == "approved" else "blocked"
        
        # [FIX] CRITICAL: Create TWO transaction records
        
        # 1. Debit transaction for sender (money going out)
        sender_transaction = DBTransaction(
            user_id=current_user.id,           # [OK] Sender
            account_id=sender_account.id,      # [OK] From where
            recipient_user_id=recipient_id,
            transaction_type="transfer",       # [OK] What type
            amount=-amount,                    # [OK] NEGATIVE (money out)
            status=status_to_set,              # [OK] Completed or blocked
            direction="debit",                 # [OK] Money out
            description=f"Transfer to {recipient.email}: {description}",
            reference_number=reference_number, # [OK] Audit trail
            kyc_status_at_time=current_user.kyc_status
        )
        db_session.add(sender_transaction)
        await db_session.flush()
        
        # 2. Credit transaction for recipient (money coming in)
        recipient_transaction = DBTransaction(
            user_id=recipient_id,              # [OK] Recipient
            account_id=recipient_account.id,   # [OK] To where
            transaction_type="transfer",       # [OK] What type
            amount=amount,                     # [OK] POSITIVE (money in)
            status=status_to_set,              # [OK] Same status
            direction="credit",                # [OK] Money in
            description=f"Transfer from {current_user.email}: {description}",
            reference_number=reference_number, # [OK] Same reference for audit
            kyc_status_at_time=recipient.kyc_status
        )
        db_session.add(recipient_transaction)
        await db_session.flush()
        
        # If transfer is completing, create atomic double-entry ledger entries AND sync Account.balance
        if status_to_set == "completed":
            _, _ = await LedgerService.create_atomic_transfer(
                db=db_session,
                transaction=sender_transaction,
                from_user_id=current_user.id,
                to_user_id=recipient_id,
                amount=Decimal(str(round(float(amount), 2))),
                description=description,
                reference_number=reference_number,
            )
            sender_account.balance = Decimal(str(round(float(sender_account.balance or 0) - float(amount), 2)))
            recipient_account.balance = Decimal(str(round(float(recipient_account.balance or 0) + float(amount), 2)))
            db_session.add(sender_account)
            db_session.add(recipient_account)
        
        # Commit everything atomically
        await db_session.commit()
        await db_session.refresh(sender_transaction)
        await db_session.refresh(recipient_transaction)
        
        # Record real persistent banking notifications in the database
        try:
            sender_title = "Transfer Sent" if status_to_set == "completed" else "Transfer Pending"
            db_session.add(DBNotification(
                user_id=current_user.id,
                title=sender_title,
                message=f"Outgoing transfer of ${amount:,.2f} to user #{recipient_id} ({status_to_set}). Reference: {reference_number}",
                notification_type="transaction",
                is_read=False
            ))
            recipient_title = "Funds Received" if status_to_set == "completed" else "Incoming Transfer Pending"
            db_session.add(DBNotification(
                user_id=recipient_id,
                title=recipient_title,
                message=f"Incoming transfer of ${amount:,.2f} from {current_user.full_name or current_user.email} ({status_to_set}). Reference: {reference_number}",
                notification_type="transaction",
                is_read=False
            ))
            await db_session.commit()
        except Exception:
            pass
        
        # Broadcast notifications to both users
        try:
            sender_balance = await BalanceServiceLedger.get_user_balance(db_session, current_user.id) if status_to_set == "completed" else 0
            recipient_balance_val = await BalanceServiceLedger.get_user_balance(db_session, recipient_id) if status_to_set == "completed" else 0
            
            await manager.broadcast(json.dumps({
                "event": "transfer:completed",
                "sender_id": current_user.id,
                "recipient_id": recipient_id,
                "amount": amount,
                "sender_new_balance": sender_balance,
                "recipient_new_balance": recipient_balance_val,
                "status": status_to_set,
                "reference": reference_number,
                "timestamp": sender_transaction.created_at.isoformat() if sender_transaction.created_at else None
            }))
        except Exception:
            pass  # Don't fail the transaction if broadcast fails
        
        resp_payload = {
            "id": sender_transaction.id,
            "reference_id": reference_number,
            "sender_id": current_user.id,
            "recipient_id": recipient_id,
            "amount": amount,
            "status": status_to_set,
            "message": f"Transfer of ${amount:.2f} initiated to {recipient.email}",
            "created_at": sender_transaction.created_at.isoformat() if sender_transaction.created_at else None
        }
        if idem_store_key:
            _otp_svc._set(idem_store_key, json.dumps({"req_hash": idem_req_hash, "response": resp_payload}), 86400)
        return resp_payload
        
    except HTTPException:
        raise
    except Exception as e:
        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process transfer"
        )


@router.get("/transfers")
async def get_transfers(
    current_user: DBUser = Depends(get_current_user),
    db_session: SessionDep = None,
    skip: int = 0,
    limit: int = 10
):
    """Get transfer history for current user."""
    try:
        # Get transactions belonging strictly to current_user (never substring-match description)
        result = await db_session.execute(
            select(DBTransaction)
            .filter(
                (DBTransaction.user_id == current_user.id) |
                (DBTransaction.recipient_user_id == current_user.id)
            )
            .order_by(DBTransaction.created_at.desc())
            .offset(skip)
            .limit(limit)
        )
        transactions = result.scalars().all()
        
        if not transactions:
            return []
        
        return [
            {
                "id": tx.id,
                "type": tx.transaction_type or "transfer",
                "amount": float(tx.amount),
                "status": tx.status or "completed",
                "recipient_name": tx.description or "Unknown",
                "created_at": tx.created_at.isoformat() if tx.created_at else None
            }
            for tx in transactions
        ]
    except Exception as e:
        print(f"Error fetching transfers: {e}")
        return []


@router.get("/transfers/{transfer_id}")
async def get_transfer(
    transfer_id: int,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None
):
    """Get transfer details (owner, recipient, or admin only)."""
    tx = await db_session.get(DBTransaction, transfer_id)
    if not tx:
        raise HTTPException(status_code=404, detail="Transfer not found")
    if (
        not getattr(current_user, "is_admin", False)
        and tx.user_id != current_user.id
        and getattr(tx, "recipient_user_id", None) != current_user.id
    ):
        raise HTTPException(status_code=403, detail="Not authorized to view this transfer")
    return {
        "id": tx.id,
        "type": tx.transaction_type or "transfer",
        "amount": float(tx.amount),
        "status": tx.status,
        "reference_id": tx.reference_number,
        "description": tx.description,
        "created_at": tx.created_at.isoformat() if tx.created_at else None,
    }


@router.post("/transfers/{transfer_id}/confirm", status_code=status.HTTP_200_OK)
async def confirm_transfer(
    transfer_id: int,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None
):
    """Inspect/confirm ownership of a transfer (completed transfers settle atomically at creation)."""
    tx = await db_session.get(DBTransaction, transfer_id)
    if not tx:
        raise HTTPException(status_code=404, detail="Transfer not found")
    if tx.user_id != current_user.id and not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Not authorized to confirm this transfer")
    if tx.status in ("blocked", "pending_compliance") and not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Compliance/KYC review is required before completing this transfer")
    if tx.status == "cancelled":
        raise HTTPException(status_code=400, detail="Cannot confirm a cancelled transfer")
    return {
        "id": tx.id,
        "status": tx.status,
        "message": f"Transfer status is {tx.status}",
        "reference_id": tx.reference_number,
    }


@router.post("/transfers/{transfer_id}/cancel", status_code=status.HTTP_200_OK)
async def cancel_transfer(
    transfer_id: int,
    current_user: User = Depends(get_current_user),
    db_session: SessionDep = None
):
    """Cancel a pending/blocked transfer (owner or admin only)."""
    tx = await db_session.get(DBTransaction, transfer_id)
    if not tx:
        raise HTTPException(status_code=404, detail="Transfer not found")
    if tx.user_id != current_user.id and not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Not authorized to cancel this transfer")
    if tx.status in ("completed", "settled"):
        raise HTTPException(status_code=400, detail="Completed transfers cannot be cancelled")
    if tx.status == "cancelled":
        return {"id": tx.id, "status": "cancelled", "message": "Transfer already cancelled"}
    tx.status = "cancelled"
    db_session.add(tx)
    await db_session.commit()
    return {
        "id": tx.id,
        "status": "cancelled",
        "message": "Transfer cancelled successfully",
    }


@router.get("/accounts")
async def get_accounts(
    current_user: DBUser = Depends(get_current_user),
    db_session: SessionDep = None
):
    """Get user's accounts for transfers."""
    try:
        # Get all accounts owned by the current user
        result = await db_session.execute(
            select(DBAccount).filter(DBAccount.owner_id == current_user.id)
        )
        accounts = result.scalars().all()
        
        if not accounts:
            return []
        
        return [
            {
                "id": account.id,
                "name": f"{account.account_type.capitalize()} Account",
                "account_number": account.account_number,
                "account_type": account.account_type,
                "balance": float(account.balance),
                "currency": account.currency or "USD"
            }
            for account in accounts
        ]
    except Exception as e:
        print(f"Error fetching accounts: {e}")
        return []


@router.get("/recipients")
async def get_recipients(
    current_user: DBUser = Depends(get_current_user),
    db_session: SessionDep = None
):
    """Get saved recipients for transfers."""
    from models import UserSettings
    saved_recipients = []
    try:
        us_res = await db_session.execute(
            select(UserSettings).where(UserSettings.user_id == current_user.id)
        )
        user_settings = us_res.scalar_one_or_none()
        if user_settings and user_settings.preferences:
            prefs = json.loads(user_settings.preferences)
            saved_recipients = prefs.get("saved_recipients", [])
    except Exception:
        saved_recipients = []

    return saved_recipients


@router.post("/bills", status_code=status.HTTP_201_CREATED)
async def pay_bill(
    bill_data: dict,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    x_step_up_token: Optional[str] = Header(None, alias="X-Step-Up-Token"),
    current_user: DBUser = Depends(get_current_user),
    db_session: SessionDep = None
):
    """Create a locked, KYC-gated, ledger-backed bill payment."""
    if not getattr(current_user, "is_active", True) or getattr(current_user, "is_frozen", False) or getattr(current_user, "is_suspended", False):
        raise HTTPException(status_code=403, detail="Account is restricted from outbound payments")
    if not getattr(current_user, "is_admin", False) and not bool(getattr(current_user, "is_verified", False)):
        raise HTTPException(status_code=403, detail="Email verification is required before paying bills")
    if not getattr(current_user, "is_admin", False) and (getattr(current_user, "kyc_status", "") or "").lower() != "approved":
        raise HTTPException(status_code=403, detail="KYC approval is required before paying bills")

    try:
        amount = float(bill_data.get("amount") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid bill payment amount")
    if not math.isfinite(amount) or amount <= 0:
        raise HTTPException(status_code=400, detail="Bill payment amount must be a finite number greater than $0.00")

    amount_dec = Decimal(str(amount)).quantize(Decimal("0.01"))
    if amount_dec <= Decimal("0.00"):
        raise HTTPException(status_code=400, detail="Bill payment amount must be at least $0.01")

    biller = (bill_data.get("biller") or bill_data.get("payee_name") or "Utility Biller").strip()
    from_account_id = bill_data.get("from_account_id")

    from idempotency_helper import check_idempotency, save_idempotency
    from jurisdiction_policy import enforce_jurisdiction_policy
    from transfer_auth import enforce_transfer_step_up

    bill_profile = await enforce_jurisdiction_policy(
        db_session,
        current_user,
        rail="bill_pay",
        amount_usd=amount_dec,
        recipient_name=biller,
        is_admin_override=bool(getattr(current_user, "is_admin", False)),
    )
    await enforce_transfer_step_up(
        db_session,
        current_user,
        amount_dec=amount_dec,
        sca_threshold=bill_profile.sca_step_up_threshold_usd,
        x_step_up_token=x_step_up_token,
        country_code=bill_profile.country_code,
    )

    fp = f"bill:{from_account_id}:{biller}:{amount_dec}"
    store_key, cached = check_idempotency("bill_pay_legacy", current_user.id, idempotency_key, fp)
    if cached is not None:
        return cached

    acct_stmt = select(DBAccount).where(DBAccount.owner_id == current_user.id)
    if from_account_id:
        try:
            acct_stmt = select(DBAccount).where(
                DBAccount.id == int(from_account_id),
                DBAccount.owner_id == current_user.id,
            )
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="Invalid source account ID")

    acct_res = await db_session.execute(acct_stmt.order_by(DBAccount.id.asc()).with_for_update())
    sender_account = acct_res.scalars().first()
    if not sender_account:
        raise HTTPException(status_code=400, detail="No active bank account found")
    if (getattr(sender_account, "status", "active") or "active").lower() in ("frozen", "suspended", "closed", "locked"):
        raise HTTPException(status_code=403, detail=f"Account {sender_account.account_number} is {sender_account.status}")

    bal_dec = Decimal(str(sender_account.balance or 0)).quantize(Decimal("0.01"))
    if bal_dec < amount_dec:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient account balance (${float(bal_dec):,.2f}) to pay bill of ${float(amount_dec):,.2f}",
        )

    sender_account.balance = (bal_dec - amount_dec).quantize(Decimal("0.01"))
    db_session.add(sender_account)

    ref_num = f"BILL-{uuid.uuid4().hex[:10].upper()}-{current_user.id}"
    tx = DBTransaction(
        user_id=current_user.id,
        account_id=sender_account.id,
        amount=float(amount_dec),
        transaction_type="bill_pay",
        direction="debit",
        status="completed",
        description=f"Bill Payment to {biller}",
        reference_number=ref_num,
    )
    db_session.add(tx)
    await db_session.flush()
    await LedgerService.record_external_rail_debit_async(
        db_session,
        user_id=current_user.id,
        transaction_id=tx.id,
        amount=amount_dec,
        description=tx.description,
        reference_number=ref_num,
    )
    await db_session.commit()
    await db_session.refresh(tx)

    resp = {
        "id": tx.id,
        "type": "bill_pay",
        "amount": float(amount_dec),
        "biller": biller,
        "reference_number": ref_num,
        "new_balance": float(sender_account.balance),
        "status": "completed",
        "message": f"Bill payment of ${float(amount_dec):,.2f} to {biller} completed",
    }
    save_idempotency(store_key, fp, resp)
    return resp


@router.get("/bills")
async def get_bill_payments(
    current_user: DBUser = Depends(get_current_user),
    db_session: SessionDep = None,
    skip: int = 0,
    limit: int = 20
):
    """Get bill payment history."""
    res = await db_session.execute(
        select(DBTransaction)
        .where(
            DBTransaction.user_id == current_user.id,
            DBTransaction.transaction_type == "bill_pay",
        )
        .order_by(DBTransaction.created_at.desc())
        .offset(skip)
        .limit(limit)
    )
    txns = res.scalars().all()
    return [
        {
            "id": t.id,
            "type": "bill_pay",
            "amount": abs(float(t.amount or 0)),
            "biller": (t.description or "Bill Payment").replace("Bill Payment to ", ""),
            "status": t.status or "completed",
            "reference_number": t.reference_number or f"BILL-{t.id}",
            "created_at": t.created_at.isoformat() if t.created_at else None,
        }
        for t in txns
    ]
