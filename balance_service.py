"""
Balance Calculation Service
==========================

Provides the SINGLE SOURCE OF TRUTH for all balance calculations.

PRINCIPLE: Never store balance as a primary value.
Balance = sum(completed transactions) filtered by user_id + account_id

This ensures Admin and User dashboards always read the same reality.
"""

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, and_, distinct
from decimal import Decimal
from typing import Dict, List, Optional
from models import Transaction as DBTransaction, Account as DBAccount, User as DBUser, Ledger as DBLedger
from balance_service_ledger import BalanceServiceLedger


class BalanceService:
    """Service for calculating balances from transactions (source of truth)"""
    
    @staticmethod
    async def get_user_balance(db: AsyncSession, user_id: int) -> float:
        """
        Calculate a user's total balance from:
        1. COMPLETED transactions (legacy system)
        2. POSTED ledger entries (double-entry accounting system)
        
        RULE 3: Balance is derived from transactions/ledger, never stored.
        Pending/blocked transactions are HELD FUNDS, not balance.
        
        Formula: 
        - From Transactions: sum(amount) where status="completed"
        - From Ledger: sum(credits) - sum(debits) where status="posted"
        
        Returns: float balance
        """
        # Prefer the ledger-based balance as the single source of truth for
        # account balances. The legacy transaction path is kept only as a
        # fallback for environments that have not yet migrated all ledger data.
        try:
            return await BalanceServiceLedger.get_user_balance(db, user_id)
        except Exception:
            # Fallback to the legacy transaction-based calculation if the ledger
            # query is unavailable or incomplete.
            result = await db.execute(
                select(func.sum(DBTransaction.amount)).where(
                    and_(
                        DBTransaction.user_id == user_id,
                        DBTransaction.status == "completed"
                    )
                )
            )
            tx_balance = result.scalar() or Decimal("0")
            return float(tx_balance)
    
    @staticmethod
    async def get_account_balance(db: AsyncSession, account_id: int) -> float:
        """
        Calculate an account's balance from completed transactions.
        
        Formula: sum(amount) of all completed transactions for this account
        
        Returns: float balance
        """
        try:
            return await BalanceServiceLedger.get_account_balance(db, account_id)
        except Exception:
            result = await db.execute(
                select(func.sum(DBTransaction.amount)).where(
                    and_(
                        DBTransaction.account_id == account_id,
                        DBTransaction.status == "completed"
                    )
                )
            )
            balance = result.scalar() or 0
            return float(balance)
    
    @staticmethod
    async def get_user_deposit_total(db: AsyncSession, user_id: int) -> float:
        """
        Calculate total deposits (inbound money) for a user.
        
        Formula: sum(amount) of completed deposit transactions
        
        Returns: float total deposits
        """
        try:
            return await BalanceServiceLedger.get_user_deposit_total(db, user_id)
        except Exception:
            result = await db.execute(
                select(func.sum(DBTransaction.amount)).where(
                    and_(
                        DBTransaction.user_id == user_id,
                        DBTransaction.transaction_type == "deposit",
                        DBTransaction.status == "completed"
                    )
                )
            )
            total = result.scalar() or Decimal("0")
            return float(total)
    
    @staticmethod
    async def get_user_withdrawal_total(db: AsyncSession, user_id: int) -> float:
        """
        Calculate total withdrawals (outbound money) for a user.
        
        Formula: sum(amount) of completed withdrawal transactions
        
        Returns: float total withdrawals (as positive number)
        """
        try:
            return await BalanceServiceLedger.get_user_withdrawal_total(db, user_id)
        except Exception:
            result = await db.execute(
                select(func.sum(DBTransaction.amount)).where(
                    and_(
                        DBTransaction.user_id == user_id,
                        DBTransaction.transaction_type == "withdrawal",
                        DBTransaction.status == "completed"
                    )
                )
            )
            total = result.scalar() or Decimal("0")
            return float(total)
    
    @staticmethod
    async def get_user_transfer_received(db: AsyncSession, user_id: int) -> float:
        """
        Calculate total transfers received by a user.
        
        Formula: sum(amount) of completed fund_transfer transactions (positive amounts)
        
        Returns: float total transfers received
        """
        try:
            return await BalanceServiceLedger.get_user_transfer_received(db, user_id)
        except Exception:
            result = await db.execute(
                select(func.sum(DBTransaction.amount)).where(
                    and_(
                        DBTransaction.user_id == user_id,
                        DBTransaction.transaction_type == "fund_transfer",
                        DBTransaction.status == "completed"
                    )
                )
            )
            total = result.scalar() or Decimal("0")
            return float(total)
    
    @staticmethod
    async def get_all_user_balances(db: AsyncSession) -> Dict[int, float]:
        """
        Calculate balances for ALL users.
        
        Returns: Dict mapping user_id -> balance
        """
        # Get all users
        users_result = await db.execute(select(DBUser.id))
        user_ids = [row[0] for row in users_result.fetchall()]
        
        balances = {}
        for user_id in user_ids:
            balances[user_id] = await BalanceService.get_user_balance(db, user_id)
        
        return balances
    
    @staticmethod
    async def get_admin_total_deposits(db: AsyncSession) -> float:
        """
        Calculate TOTAL deposits across ALL users.
        
        Formula: sum(amount) of all completed deposit transactions in system
        
        Returns: float total deposits
        """
        try:
            return await BalanceServiceLedger.get_admin_total_deposits(db)
        except Exception:
            result = await db.execute(
                select(func.sum(DBTransaction.amount)).where(
                    and_(
                        DBTransaction.transaction_type == "deposit",
                        DBTransaction.status == "completed"
                    )
                )
            )
            total = result.scalar() or 0
            return float(total)
    
    @staticmethod
    async def get_admin_total_volume(db: AsyncSession) -> float:
        """
        Calculate TOTAL transaction volume (sum of all completed transactions).
        
        Formula: sum(amount) of all completed transactions
        
        Returns: float total volume
        """
        try:
            return await BalanceServiceLedger.get_admin_total_volume(db)
        except Exception:
            result = await db.execute(
                select(func.sum(DBTransaction.amount)).where(
                    DBTransaction.status == "completed"
                )
            )
            total = result.scalar() or 0
            return float(total)
    
    @staticmethod
    async def get_admin_total_system_balance(db: AsyncSession) -> float:
        """
        Calculate TOTAL system balance (sum of all users' balances).
        
        This is the verification metric - should equal get_admin_total_volume
        
        Returns: float total system balance
        """
        all_balances = await BalanceService.get_all_user_balances(db)
        return sum(all_balances.values())
    
    @staticmethod
    async def get_active_user_count(db: AsyncSession) -> int:
        """
        Count users with at least one completed transaction.
        
        Returns: int count
        """
        result = await db.execute(
            select(func.count(distinct(DBTransaction.user_id))).where(
                DBTransaction.status == "completed"
            )
        )
        count = result.scalar() or 0
        return int(count)
    
    @staticmethod
    async def reconcile_account_balance(db: AsyncSession, account_id: int) -> Dict[str, float]:
        """
        Reconcile an account's stored balance with calculated balance.
        
        Returns: {
            'stored_balance': float (from DB),
            'calculated_balance': float (from transactions),
            'difference': float (stored - calculated),
            'needs_correction': bool
        }
        """
        # Get stored balance
        account_result = await db.execute(
            select(DBAccount.balance).where(DBAccount.id == account_id)
        )
        stored = account_result.scalar() or 0
        stored = float(stored)
        
        # Get calculated balance
        calculated = await BalanceService.get_account_balance(db, account_id)
        
        difference = stored - calculated
        needs_correction = abs(difference) > 0.01  # Allow for rounding
        
        return {
            'stored_balance': stored,
            'calculated_balance': calculated,
            'difference': difference,
            'needs_correction': needs_correction
        }
    
    @staticmethod
    async def get_user_transaction_breakdown(db: AsyncSession, user_id: int) -> Dict[str, float]:
        """
        Get breakdown of all transaction types for a user.
        
        Returns: {
            'total_balance': float,
            'total_deposits': float,
            'total_withdrawals': float,
            'total_transfers': float,
            'transaction_count': int
        }
        """
        # Total balance
        balance = await BalanceService.get_user_balance(db, user_id)
        
        # Deposits
        deposits = await BalanceService.get_user_deposit_total(db, user_id)
        
        # Withdrawals
        withdrawals = await BalanceService.get_user_withdrawal_total(db, user_id)
        
        # Transfers
        transfers = await BalanceService.get_user_transfer_received(db, user_id)
        
        # Transaction count
        count_result = await db.execute(
            select(func.count(DBTransaction.id)).where(
                and_(
                    DBTransaction.user_id == user_id,
                    DBTransaction.status == "completed"
                )
            )
        )
        count = count_result.scalar() or 0
        
        return {
            'total_balance': balance,
            'total_deposits': deposits,
            'total_withdrawals': withdrawals,
            'total_transfers': transfers,
            'transaction_count': int(count)
        }

    @staticmethod
    async def get_user_held_funds(db: AsyncSession, user_id: int) -> float:
        """
        Calculate total held funds (pending + blocked transactions) for a user.
        
        RULE 3: Held funds = pending + blocked transactions
        These are visible to admin but NOT included in user balance.
        
        Formula: sum(amount) of all pending/blocked transactions for this user
        
        Returns: float held funds (0 if no pending/blocked)
        """
        result = await db.execute(
            select(func.sum(DBTransaction.amount)).where(
                and_(
                    DBTransaction.user_id == user_id,
                    DBTransaction.status.in_(["pending", "blocked"])
                )
            )
        )
        held = result.scalar() or 0
        return float(held)

    @staticmethod
    async def get_account_held_funds(db: AsyncSession, account_id: int) -> float:
        """
        Calculate total held funds for an account.
        
        Formula: sum(amount) of all pending/blocked transactions for this account
        
        Returns: float held funds
        """
        result = await db.execute(
            select(func.sum(DBTransaction.amount)).where(
                and_(
                    DBTransaction.account_id == account_id,
                    DBTransaction.status.in_(["pending", "blocked"])
                )
            )
        )
        held = result.scalar() or 0
        return float(held)

    @staticmethod
    async def get_user_fund_summary(db: AsyncSession, user_id: int) -> Dict[str, float]:
        """
        Get comprehensive fund summary for a user.
        
        Returns: {
            'available_balance': float (completed transactions only),
            'held_funds': float (pending + blocked),
            'total_funds': float (available + held),
            'pending_count': int,
            'blocked_count': int
        }
        """
        available = await BalanceService.get_user_balance(db, user_id)
        held = await BalanceService.get_user_held_funds(db, user_id)
        
        # Get transaction counts by status
        pending_result = await db.execute(
            select(func.count(DBTransaction.id)).where(
                and_(
                    DBTransaction.user_id == user_id,
                    DBTransaction.status == "pending"
                )
            )
        )
        pending_count = pending_result.scalar() or 0
        
        blocked_result = await db.execute(
            select(func.count(DBTransaction.id)).where(
                and_(
                    DBTransaction.user_id == user_id,
                    DBTransaction.status == "blocked"
                )
            )
        )
        blocked_count = blocked_result.scalar() or 0
        
        return {
            'available_balance': available,
            'held_funds': held,
            'total_funds': available + held,
            'pending_count': int(pending_count),
            'blocked_count': int(blocked_count)
        }

