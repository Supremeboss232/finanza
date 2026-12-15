# account_management_service.py
# Account lifecycle management, statements, holds, sweeps, interest accrual

from datetime import datetime, timedelta
from decimal import Decimal
import json
import secrets
from typing import Any, Dict, List, Optional

from sqlalchemy import and_, desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from models import (
    Account,
    AccountClosure,
    AccountHold,
    InterestAccrual,
    Statement,
    SweepRule,
    Transaction,
    TransactionHistory,
    User,
)

VALID_ACCOUNT_TYPES: Dict[str, float] = {
    "checking": 0.50,
    "savings": 4.25,
    "business": 2.50,
    "investment": 5.00,
    "money_market": 4.75,
}


async def _exec(db: Any, stmt: Any):
    if isinstance(db, AsyncSession):
        return await db.execute(stmt)
    return db.execute(stmt)


async def _commit(db: Any) -> None:
    if isinstance(db, AsyncSession):
        await db.commit()
    else:
        db.commit()


async def _rollback(db: Any) -> None:
    if isinstance(db, AsyncSession):
        await db.rollback()
    else:
        db.rollback()


async def _flush(db: Any) -> None:
    if isinstance(db, AsyncSession):
        await db.flush()
    else:
        db.flush()


def _parse_hold_reason(raw_reason: Optional[str]) -> Dict[str, Any]:
    if not raw_reason:
        return {"hold_type": "administrative", "amount": None, "reason": "", "expires_at": None}
    try:
        parsed = json.loads(raw_reason)
        if isinstance(parsed, dict) and "reason" in parsed:
            return parsed
    except Exception:
        pass
    return {"hold_type": "administrative", "amount": None, "reason": raw_reason, "expires_at": None}


class AccountManagementService:
    """Core account management operations backed by SQLAlchemy models."""

    @staticmethod
    async def open_account(
        db: Any,
        owner_id: int,
        account_type_name: str,
        initial_deposit: float = 0.0,
    ) -> Dict[str, Any]:
        """Open a new normalized lowercase account for an existing user."""
        try:
            normalized_type = (account_type_name or "checking").strip().lower()
            if normalized_type not in VALID_ACCOUNT_TYPES:
                return {
                    "success": False,
                    "error": f"Invalid account type '{account_type_name}'. Allowed: {sorted(VALID_ACCOUNT_TYPES.keys())}",
                }
            if initial_deposit < 0:
                return {"success": False, "error": "Initial deposit cannot be negative"}

            user_res = await _exec(db, select(User).where(User.id == owner_id))
            owner = user_res.scalar_one_or_none()
            if not owner:
                return {"success": False, "error": "Owner user not found"}

            acc_num = f"ACC-{secrets.token_hex(5).upper()}"
            account = Account(
                account_number=acc_num,
                account_type=normalized_type,
                balance=Decimal(str(round(float(initial_deposit), 2))),
                owner_id=owner_id,
                status="active",
                kyc_level="full" if getattr(owner, "kyc_status", "") == "approved" else "basic",
            )
            db.add(account)
            await _flush(db)

            if initial_deposit > 0:
                txn = Transaction(
                    user_id=owner_id,
                    account_id=account.id,
                    amount=Decimal(str(round(float(initial_deposit), 2))),
                    transaction_type="deposit",
                    direction="credit",
                    status="completed",
                    description="Initial deposit",
                )
                db.add(txn)

            await _commit(db)
            return {
                "success": True,
                "account_id": account.id,
                "account_number": account.account_number,
                "account_type": account.account_type,
                "balance": float(account.balance or 0),
            }
        except Exception as e:
            await _rollback(db)
            return {"success": False, "error": str(e)}

    @staticmethod
    async def close_account(
        db: Any,
        account_id: int,
        closure_reason: str,
        initiated_by: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Close an active non-system account and generate a final statement."""
        try:
            res = await _exec(db, select(Account).where(Account.id == account_id))
            account = res.scalar_one_or_none()
            if not account:
                return {"success": False, "error": "Account not found"}
            if getattr(account, "is_system_account", False):
                return {"success": False, "error": "System reserve accounts cannot be closed"}
            if account.status == "closed":
                return {"success": False, "error": "Account is already closed"}

            await StatementGenerationService.generate_statement(db, account_id)

            final_bal = float(account.balance or 0)
            closure = AccountClosure(
                account_id=account_id,
                closure_reason=closure_reason,
                final_balance=Decimal(str(round(final_bal, 2))),
                closed_by=initiated_by,
            )
            account.status = "closed"
            db.add(closure)
            await _commit(db)

            return {
                "success": True,
                "account_id": account_id,
                "final_balance": final_bal,
            }
        except Exception as e:
            await _rollback(db)
            return {"success": False, "error": str(e)}

    @staticmethod
    async def place_hold(
        db: Any,
        account_id: int,
        hold_type: str,
        amount: Optional[float],
        reason: str,
        applied_by: Optional[int],
        expires_in_days: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Place a hold on an active account using `account_holds`."""
        try:
            res = await _exec(db, select(Account).where(Account.id == account_id))
            account = res.scalar_one_or_none()
            if not account:
                return {"success": False, "error": "Account not found"}
            if account.status == "closed":
                return {"success": False, "error": "Cannot place hold on a closed account"}

            expires_at = (
                (datetime.utcnow() + timedelta(days=expires_in_days)).isoformat()
                if expires_in_days
                else None
            )
            payload = {
                "hold_type": hold_type,
                "amount": float(amount) if amount is not None else None,
                "reason": reason,
                "applied_by": applied_by,
                "expires_at": expires_at,
            }
            hold = AccountHold(
                account_id=account_id,
                reason=json.dumps(payload),
            )
            db.add(hold)
            await _commit(db)

            return {
                "success": True,
                "hold_id": hold.id,
                "hold_type": hold_type,
                "amount": payload["amount"],
                "expires_at": expires_at,
            }
        except Exception as e:
            await _rollback(db)
            return {"success": False, "error": str(e)}

    @staticmethod
    async def release_hold(
        db: Any,
        hold_id: int,
        release_reason: str,
        account_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Release an active account hold."""
        try:
            stmt = select(AccountHold).where(AccountHold.id == hold_id)
            if account_id is not None:
                stmt = stmt.where(AccountHold.account_id == account_id)
            res = await _exec(db, stmt)
            hold = res.scalar_one_or_none()
            if not hold:
                return {"success": False, "error": "Hold not found"}

            parsed = _parse_hold_reason(hold.reason)
            parsed["release_reason"] = release_reason
            hold.reason = json.dumps(parsed)
            hold.released_at = datetime.utcnow()
            await _commit(db)

            return {"success": True, "hold_id": hold_id}
        except Exception as e:
            await _rollback(db)
            return {"success": False, "error": str(e)}

    @staticmethod
    async def list_active_holds(db: Any, account_id: int) -> List[Dict[str, Any]]:
        res = await _exec(
            db,
            select(AccountHold).where(
                and_(AccountHold.account_id == account_id, AccountHold.released_at.is_(None))
            ).order_by(desc(AccountHold.created_at)),
        )
        items = []
        for h in res.scalars().all():
            meta = _parse_hold_reason(h.reason)
            items.append({
                "hold_id": h.id,
                "hold_type": meta.get("hold_type", "administrative"),
                "amount": meta.get("amount"),
                "reason": meta.get("reason", ""),
                "expires_at": meta.get("expires_at"),
                "created_at": h.created_at.isoformat() if h.created_at else None,
            })
        return items

    @staticmethod
    async def get_account_balance(db: Any, account_id: int) -> Dict[str, Any]:
        """Get account balance."""
        try:
            res = await _exec(db, select(Account).where(Account.id == account_id))
            account = res.scalar_one_or_none()
            if not account:
                return {"success": False, "error": "Account not found"}

            return {
                "success": True,
                "account_id": account_id,
                "account_number": account.account_number,
                "account_type": account.account_type,
                "status": account.status,
                "balance": float(account.balance or 0),
                "last_updated": account.updated_at.isoformat() if account.updated_at else None,
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    @staticmethod
    async def get_available_balance(db: Any, account_id: int) -> Dict[str, Any]:
        """Get available balance excluding active holds."""
        try:
            res = await _exec(db, select(Account).where(Account.id == account_id))
            account = res.scalar_one_or_none()
            if not account:
                return {"success": False, "error": "Account not found"}

            holds = await AccountManagementService.list_active_holds(db, account_id)
            held_amount = sum(float(h["amount"]) for h in holds if h.get("amount") is not None)
            bal = float(account.balance or 0)
            available_balance = max(0.0, round(bal - held_amount, 2))

            return {
                "success": True,
                "account_id": account_id,
                "balance": bal,
                "held_amount": held_amount,
                "available_balance": available_balance,
            }
        except Exception as e:
            return {"success": False, "error": str(e)}


class StatementGenerationService:
    """Statement generation and retrieval aligned with `models.Statement`."""

    @staticmethod
    async def generate_statement(
        db: Any,
        account_id: int,
        period_start: Optional[datetime] = None,
        period_end: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        try:
            if period_end is None:
                period_end = datetime.utcnow()
            if period_start is None:
                period_start = period_end - timedelta(days=30)

            res = await _exec(db, select(Account).where(Account.id == account_id))
            account = res.scalar_one_or_none()
            if not account:
                return {"success": False, "error": "Account not found"}

            tx_res = await _exec(
                db,
                select(Transaction).where(
                    and_(
                        Transaction.account_id == account_id,
                        Transaction.created_at >= period_start,
                        Transaction.created_at <= period_end,
                        Transaction.status == "completed",
                    )
                ),
            )
            txns = tx_res.scalars().all()
            total_credits = sum(
                float(t.amount or 0) for t in txns if getattr(t, "direction", "credit") == "credit"
            )
            total_debits = sum(
                float(t.amount or 0) for t in txns if getattr(t, "direction", "") == "debit"
            )
            total_interest = sum(
                float(t.amount or 0) for t in txns if t.transaction_type == "interest"
            )

            closing_balance = float(account.balance or 0)
            opening_balance = round(closing_balance - total_credits + total_debits, 2)

            statement = Statement(
                account_id=account_id,
                start_date=period_start,
                end_date=period_end,
                beginning_balance=Decimal(str(round(opening_balance, 2))),
                ending_balance=Decimal(str(round(closing_balance, 2))),
            )
            db.add(statement)
            await _commit(db)

            return {
                "success": True,
                "statement_id": statement.id,
                "account_id": account_id,
                "period_start": period_start.isoformat(),
                "period_end": period_end.isoformat(),
                "opening_balance": opening_balance,
                "closing_balance": closing_balance,
                "total_debits": round(total_debits, 2),
                "total_credits": round(total_credits, 2),
                "interest_earned": round(total_interest, 2),
            }
        except Exception as e:
            await _rollback(db)
            return {"success": False, "error": str(e)}

    @staticmethod
    async def get_statement(db: Any, statement_id: int, account_id: Optional[int] = None) -> Dict[str, Any]:
        try:
            stmt = select(Statement).where(Statement.id == statement_id)
            if account_id is not None:
                stmt = stmt.where(Statement.account_id == account_id)
            res = await _exec(db, stmt)
            statement = res.scalar_one_or_none()
            if not statement:
                return {"success": False, "error": "Statement not found"}

            return {
                "success": True,
                "statement_id": statement.id,
                "account_id": statement.account_id,
                "period_start": statement.start_date.isoformat() if statement.start_date else None,
                "period_end": statement.end_date.isoformat() if statement.end_date else None,
                "opening_balance": float(statement.beginning_balance or 0),
                "closing_balance": float(statement.ending_balance or 0),
                "generated_at": statement.created_at.isoformat() if statement.created_at else None,
            }
        except Exception as e:
            return {"success": False, "error": str(e)}


class InterestAccrualService:
    """Interest calculation and accrual aligned with `models.InterestAccrual`."""

    @staticmethod
    async def accrue_daily_interest(db: Any, account_id: int) -> Dict[str, Any]:
        try:
            res = await _exec(db, select(Account).where(Account.id == account_id))
            account = res.scalar_one_or_none()
            if not account:
                return {"success": False, "error": "Account not found"}
            if account.status != "active":
                return {"success": False, "error": f"Cannot accrue interest on {account.status} account"}

            acc_type = (account.account_type or "checking").strip().lower()
            annual_rate = VALID_ACCOUNT_TYPES.get(acc_type, 0.0)
            bal = float(account.balance or 0)
            if annual_rate <= 0 or bal <= 0:
                return {
                    "success": True,
                    "message": "No interest accrued",
                    "accrued_amount": 0.0,
                    "annual_rate": annual_rate,
                }

            accrued_amount = round(bal * (annual_rate / 100.0) / 365.0, 2)
            accrual = InterestAccrual(
                account_id=account_id,
                amount=Decimal(str(accrued_amount)),
                rate=Decimal(str(annual_rate)),
                posted=False,
            )
            db.add(accrual)
            await _commit(db)

            return {
                "success": True,
                "account_id": account_id,
                "daily_balance": bal,
                "accrued_amount": accrued_amount,
                "annual_rate": annual_rate,
            }
        except Exception as e:
            await _rollback(db)
            return {"success": False, "error": str(e)}

    @staticmethod
    async def post_monthly_interest(db: Any, account_id: int) -> Dict[str, Any]:
        try:
            res = await _exec(db, select(Account).where(Account.id == account_id))
            account = res.scalar_one_or_none()
            if not account:
                return {"success": False, "error": "Account not found"}
            if account.status != "active":
                return {"success": False, "error": f"Cannot post interest on {account.status} account"}

            acc_res = await _exec(
                db,
                select(InterestAccrual).where(
                    and_(
                        InterestAccrual.account_id == account_id,
                        InterestAccrual.posted == False,
                    )
                ),
            )
            unposted = acc_res.scalars().all()
            accrued = round(sum(float(a.amount or 0) for a in unposted), 2)
            if accrued <= 0:
                return {"success": True, "message": "No interest to post", "posted_amount": 0.0}

            txn = Transaction(
                user_id=account.owner_id,
                account_id=account_id,
                amount=Decimal(str(accrued)),
                transaction_type="interest",
                direction="credit",
                status="completed",
                description="Monthly interest posting",
            )
            current_bal = Decimal(str(account.balance or 0))
            account.balance = current_bal + Decimal(str(accrued))
            for a in unposted:
                a.posted = True

            db.add(txn)
            await _commit(db)

            return {
                "success": True,
                "account_id": account_id,
                "posted_amount": accrued,
                "new_balance": float(account.balance or 0),
            }
        except Exception as e:
            await _rollback(db)
            return {"success": False, "error": str(e)}


class SweepService:
    """Automatic sweep management aligned with `models.SweepRule`."""

    @staticmethod
    async def setup_sweep(
        db: Any,
        account_id: int,
        target_account_id: int,
        frequency: str,
        minimum_threshold: float,
        maximum_amount: Optional[float] = None,
    ) -> Dict[str, Any]:
        try:
            if account_id == target_account_id:
                return {"success": False, "error": "Source and target accounts must differ"}

            src_res = await _exec(db, select(Account).where(Account.id == account_id))
            tgt_res = await _exec(db, select(Account).where(Account.id == target_account_id))
            source = src_res.scalar_one_or_none()
            target = tgt_res.scalar_one_or_none()
            if not source or not target:
                return {"success": False, "error": "Account not found"}
            if source.status != "active" or target.status != "active":
                return {"success": False, "error": "Both source and target accounts must be active"}

            sweep = SweepRule(
                account_id=target_account_id,
                source_account_id=account_id,
                sweep_type=frequency,
                threshold_amount=Decimal(str(round(float(minimum_threshold), 2))),
                enabled=True,
            )
            db.add(sweep)
            await _commit(db)

            return {
                "success": True,
                "sweep_id": sweep.id,
                "source_account_id": account_id,
                "target_account_id": target_account_id,
                "frequency": frequency,
                "minimum_threshold": float(minimum_threshold),
            }
        except Exception as e:
            await _rollback(db)
            return {"success": False, "error": str(e)}

    @staticmethod
    async def execute_sweep(db: Any, sweep_id: int, account_id: Optional[int] = None) -> Dict[str, Any]:
        try:
            stmt = select(SweepRule).where(SweepRule.id == sweep_id)
            if account_id is not None:
                stmt = stmt.where(SweepRule.source_account_id == account_id)
            res = await _exec(db, stmt)
            sweep = res.scalar_one_or_none()
            if not sweep or not sweep.enabled:
                return {"success": False, "error": "Sweep not found or inactive"}

            src_res = await _exec(db, select(Account).where(Account.id == sweep.source_account_id))
            tgt_res = await _exec(db, select(Account).where(Account.id == sweep.account_id))
            source = src_res.scalar_one_or_none()
            target = tgt_res.scalar_one_or_none()
            if not source or not target:
                return {"success": False, "error": "Account not found"}
            if source.status != "active" or target.status != "active":
                return {"success": False, "error": "Cannot execute sweep on non-active accounts"}

            src_bal = float(source.balance or 0)
            threshold = float(sweep.threshold_amount or 0)
            if src_bal <= threshold:
                return {
                    "success": False,
                    "message": "Below minimum threshold",
                    "current_balance": src_bal,
                }

            sweep_amount = round(src_bal - threshold, 2)
            dec_amt = Decimal(str(sweep_amount))
            source.balance = Decimal(str(src_bal)) - dec_amt
            target.balance = Decimal(str(float(target.balance or 0))) + dec_amt

            txn1 = Transaction(
                user_id=source.owner_id,
                account_id=sweep.source_account_id,
                amount=dec_amt,
                transaction_type="sweep",
                direction="debit",
                status="completed",
                description="Automatic sweep out",
            )
            txn2 = Transaction(
                user_id=target.owner_id,
                account_id=sweep.account_id,
                amount=dec_amt,
                transaction_type="sweep",
                direction="credit",
                status="completed",
                description="Automatic sweep in",
            )
            db.add_all([txn1, txn2])
            await _commit(db)

            return {
                "success": True,
                "sweep_amount": sweep_amount,
                "source_new_balance": float(source.balance or 0),
                "target_new_balance": float(target.balance or 0),
            }
        except Exception as e:
            await _rollback(db)
            return {"success": False, "error": str(e)}


class TransactionHistoryService:
    """Transaction history tracking and export backed by `transactions`."""

    @staticmethod
    async def record_transaction_history(
        db: Any,
        transaction_id: int,
        account_id: int,
        transaction_type: str,
        amount: float,
        description: str,
        merchant_category: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            res = await _exec(db, select(Account).where(Account.id == account_id))
            account = res.scalar_one_or_none()
            if not account:
                return {"success": False, "error": "Account not found"}

            history = TransactionHistory(
                transaction_id=transaction_id,
                user_id=account.owner_id,
                account_id=account_id,
                amount=Decimal(str(round(float(amount), 2))),
                transaction_type=transaction_type,
                status="completed",
            )
            db.add(history)
            await _commit(db)
            return {"success": True, "history_id": history.id}
        except Exception as e:
            await _rollback(db)
            return {"success": False, "error": str(e)}

    @staticmethod
    async def get_transaction_history(
        db: Any,
        account_id: int,
        days: int = 90,
        limit: int = 100,
    ) -> Dict[str, Any]:
        try:
            start_date = datetime.utcnow() - timedelta(days=days)
            res = await _exec(
                db,
                select(Transaction)
                .where(
                    and_(
                        Transaction.account_id == account_id,
                        Transaction.created_at >= start_date,
                    )
                )
                .order_by(desc(Transaction.created_at))
                .limit(limit),
            )
            txns = res.scalars().all()
            return {
                "success": True,
                "account_id": account_id,
                "period_days": days,
                "transaction_count": len(txns),
                "transactions": [
                    {
                        "id": t.id,
                        "date": t.created_at.isoformat() if t.created_at else None,
                        "type": t.transaction_type,
                        "direction": t.direction,
                        "amount": float(t.amount or 0.0),
                        "status": t.status,
                        "description": t.description or "",
                        "reference_number": t.reference_number,
                    }
                    for t in txns
                ],
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    @staticmethod
    async def export_transactions(
        db: Any,
        account_id: int,
        format_type: str = "csv",
        days: int = 90,
    ) -> Dict[str, Any]:
        res = await TransactionHistoryService.get_transaction_history(
            db=db, account_id=account_id, days=days, limit=5000
        )
        if not res.get("success"):
            return res
        rows = res["transactions"]
        if format_type == "csv":
            csv_lines = ["Date,Type,Direction,Amount,Status,Description"]
            for h in rows:
                desc_str = (h.get("description") or "").replace('"', '""')
                csv_lines.append(
                    f"{h.get('date') or ''},{h.get('type') or ''},{h.get('direction') or ''},"
                    f'{h.get("amount", 0.0)},{h.get("status") or ""},"{desc_str}"'
                )
            return {"success": True, "format": "csv", "data": "\n".join(csv_lines)}
        if format_type == "json":
            return {"success": True, "format": "json", "data": rows}
        return {"success": False, "error": "Unsupported format"}
