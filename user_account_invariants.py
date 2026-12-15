"""
User-Account Invariant Enforcer
===============================

Enforces fundamental financial invariant:
- User MUST exist
- User MUST have an active (non-closed) account
- Multi-account ownership verified when `account_id` is supplied
- Balances computed using credit minus debit on completed transactions
"""

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from models import User as DBUser, Account as DBAccount, Transaction as DBTransaction
from typing import Optional, Tuple, Dict, Any
import logging

log = logging.getLogger(__name__)


class UserAccountInvariantError(Exception):
    """Raised when fundamental user-account invariant is violated"""
    pass


class InvariantValidator:
    """Enforces user-account invariant across all banking operations"""

    @staticmethod
    async def ensure_user_has_account(
        db: AsyncSession,
        user_id: int,
        error_prefix: str = "Operation failed",
        account_id: Optional[int] = None,
    ) -> DBAccount:
        result = await db.execute(select(DBUser).filter(DBUser.id == user_id))
        user = result.scalar_one_or_none()
        if not user:
            raise UserAccountInvariantError(f"{error_prefix}: User {user_id} does not exist")

        query = select(DBAccount).filter(
            DBAccount.owner_id == user_id,
            DBAccount.status != "closed",
        )
        if account_id is not None:
            query = query.filter(DBAccount.id == account_id)
        else:
            query = query.order_by(DBAccount.is_admin_account.asc(), DBAccount.id.asc())

        acc_res = await db.execute(query)
        account = acc_res.scalars().first()
        if not account:
            if account_id is not None:
                raise UserAccountInvariantError(
                    f"{error_prefix}: Active account {account_id} does not belong to user {user_id}."
                )
            raise UserAccountInvariantError(
                f"{error_prefix}: User {user_id} has no active account."
            )
        return account

    @staticmethod
    async def validate_transaction_operation(
        db: AsyncSession,
        user_id: int,
        account_id: Optional[int] = None,
        operation: str = "transaction",
    ) -> Tuple[DBUser, DBAccount]:
        account = await InvariantValidator.ensure_user_has_account(
            db,
            user_id,
            error_prefix=f"Cannot perform {operation}",
            account_id=account_id,
        )
        result = await db.execute(select(DBUser).filter(DBUser.id == user_id))
        user = result.scalar_one_or_none()
        return user, account

    @staticmethod
    async def validate_balance_query(
        db: AsyncSession,
        user_id: int,
        account_id: Optional[int] = None,
    ) -> Tuple[DBUser, DBAccount, float]:
        user, account = await InvariantValidator.validate_transaction_operation(
            db, user_id, account_id, "balance query"
        )
        result = await db.execute(
            select(DBTransaction).filter(
                (DBTransaction.account_id == account.id) & (DBTransaction.status == "completed")
            )
        )
        transactions = result.scalars().all()
        balance = 0.0
        for t in transactions:
            amt = float(t.amount or 0)
            if getattr(t, "direction", "credit") == "debit":
                balance -= amt
            else:
                balance += amt
        return user, account, balance

    @staticmethod
    async def validate_user_kyc_status(
        db: AsyncSession,
        user_id: int,
    ) -> Tuple[DBUser, str]:
        result = await db.execute(select(DBUser).filter(DBUser.id == user_id))
        user = result.scalar_one_or_none()
        if not user:
            raise UserAccountInvariantError(f"User {user_id} not found")
        return user, user.kyc_status

    @staticmethod
    async def log_invariant_violation(
        user_id: int,
        account_id: Optional[int],
        violation_type: str,
        details: str,
    ) -> None:
        log.critical(
            f"INVARIANT VIOLATION: type={violation_type} user_id={user_id} "
            f"account_id={account_id} details={details}"
        )


async def ensure_operation_has_account(
    db: AsyncSession,
    user_id: int,
    operation_name: str = "operation",
    account_id: Optional[int] = None,
) -> DBAccount:
    try:
        return await InvariantValidator.ensure_user_has_account(
            db,
            user_id,
            error_prefix=f"{operation_name} blocked",
            account_id=account_id,
        )
    except UserAccountInvariantError as e:
        await InvariantValidator.log_invariant_violation(
            user_id=user_id,
            account_id=account_id,
            violation_type="missing_account",
            details=str(e),
        )
        raise


async def validate_balance_calculation(
    db: AsyncSession,
    user_id: int,
    account_id: Optional[int] = None,
) -> float:
    _, _, balance = await InvariantValidator.validate_balance_query(db, user_id, account_id)
    return balance


async def check_user_account_invariant_middleware(
    user_id: int,
    db: AsyncSession,
    endpoint_name: str = "endpoint",
    account_id: Optional[int] = None,
) -> Dict[str, Any]:
    try:
        account = await InvariantValidator.ensure_user_has_account(
            db, user_id, error_prefix=endpoint_name, account_id=account_id
        )
        return {
            "valid": True,
            "user_id": user_id,
            "account": account,
            "account_id": account.id,
            "error": None,
        }
    except UserAccountInvariantError as e:
        return {
            "valid": False,
            "user_id": user_id,
            "account": None,
            "account_id": None,
            "error": str(e),
        }
