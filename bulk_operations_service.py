"""
Bulk Operations Service
======================
Handles batch user operations (import, export, update, delete).

Features:
- CSV import/export
- Batch user updates
- Batch user deletion
- Batch balance adjustments
- Batch KYC status updates
- Operation history and rollback capability
"""

import csv
import io
from datetime import datetime
from typing import List, Dict, Tuple, Optional
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from models import User as DBUser, Account as DBAccount, AuditLog, Ledger
from balance_service_ledger import BalanceServiceLedger
import logging

logger = logging.getLogger(__name__)


class BulkOperationService:
    """Service for batch user operations"""
    
    @staticmethod
    async def export_users(
        db_session: AsyncSession,
        filters: Optional[Dict] = None
    ) -> str:
        """
        Export users to CSV format.
        
        Columns: user_id, email, full_name, is_active, kyc_status, balance, account_count
        """
        try:
            # Build query
            query = select(DBUser)
            
            if filters:
                if filters.get("kyc_status"):
                    query = query.where(DBUser.kyc_status == filters["kyc_status"])
                if filters.get("is_active") is not None:
                    query = query.where(DBUser.is_active == filters["is_active"])
                if filters.get("region"):
                    query = query.where(DBUser.region == filters["region"])
            
            result = await db_session.execute(query)
            users = result.scalars().all()
            
            # Create CSV
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow([
                "user_id", "email", "full_name", "is_active", 
                "kyc_status", "balance", "account_count", "created_at"
            ])
            
            for user in users:
                # Get balance
                balance = await BalanceServiceLedger.get_user_balance(db_session, user.id)
                
                # Get account count
                accounts_result = await db_session.execute(
                    select(DBAccount).where(DBAccount.owner_id == user.id)
                )
                account_count = len(accounts_result.scalars().all())
                
                writer.writerow([
                    user.id,
                    user.email,
                    user.full_name,
                    "yes" if user.is_active else "no",
                    user.kyc_status,
                    float(balance),
                    account_count,
                    user.created_at.isoformat() if user.created_at else ""
                ])
            
            logger.info(f"Exported {len(users)} users")
            return output.getvalue()
            
        except Exception as e:
            logger.error(f"Error exporting users: {e}")
            raise
    
    @staticmethod
    async def import_users(
        db_session: AsyncSession,
        csv_content: str,
        admin_id: int
    ) -> Dict:
        """
        Import/update users from CSV.
        
        CSV columns: email, full_name, kyc_status (optional)
        Creates new users or updates existing.
        """
        try:
            result = {
                "total": 0,
                "created": 0,
                "updated": 0,
                "errors": []
            }
            
            reader = csv.DictReader(io.StringIO(csv_content))
            
            for row_num, row in enumerate(reader, start=2):  # Start at 2 (skip header)
                try:
                    email = row.get("email", "").strip()
                    full_name = row.get("full_name", "").strip()
                    kyc_status = row.get("kyc_status", "not_started").strip()
                    
                    if not email:
                        result["errors"].append({
                            "row": row_num,
                            "error": "Email is required"
                        })
                        continue
                    
                    result["total"] += 1
                    
                    # Check if user exists
                    user_result = await db_session.execute(
                        select(DBUser).where(DBUser.email == email)
                    )
                    user = user_result.scalars().first()
                    
                    if user:
                        # Update existing user
                        if full_name:
                            user.full_name = full_name
                        if kyc_status in ["not_started", "pending", "approved", "rejected"]:
                            user.kyc_status = kyc_status
                        result["updated"] += 1
                        
                        # Log action
                        audit = AuditLog(
                            action_type="USER_UPDATED_BULK",
                            admin_id=admin_id,
                            user_id=user.id,
                            details=f"Updated via bulk import: {full_name}, KYC: {kyc_status}"
                        )
                        db_session.add(audit)
                        
                    else:
                        # Create new user
                        # Note: New users won't have password - admin should send invite
                        new_user = DBUser(
                            email=email,
                            full_name=full_name or "Import User",
                            kyc_status=kyc_status,
                            is_active=True,
                            hashed_password="",  # Will need to set via password reset
                        )
                        db_session.add(new_user)
                        await db_session.flush()
                        result["created"] += 1
                        
                        # Log action
                        audit = AuditLog(
                            action_type="USER_CREATED_BULK",
                            admin_id=admin_id,
                            user_id=new_user.id,
                            details=f"Created via bulk import: {email}"
                        )
                        db_session.add(audit)
                
                except Exception as e:
                    result["errors"].append({
                        "row": row_num,
                        "error": str(e)
                    })
            
            await db_session.commit()
            logger.info(f"Bulk import completed: {result['created']} created, {result['updated']} updated")
            return result
            
        except Exception as e:
            logger.error(f"Error importing users: {e}")
            raise
    
    @staticmethod
    async def batch_update_kyc_status(
        db_session: AsyncSession,
        user_ids: List[int],
        new_status: str,
        admin_id: int
    ) -> Dict:
        """Update KYC status for multiple users"""
        try:
            if new_status not in ["not_started", "pending", "approved", "rejected"]:
                raise ValueError(f"Invalid KYC status: {new_status}")
            
            # Update all users
            await db_session.execute(
                update(DBUser)
                .where(DBUser.id.in_(user_ids))
                .values(kyc_status=new_status)
            )
            
            # Log each action
            for user_id in user_ids:
                audit = AuditLog(
                    action_type="KYC_STATUS_UPDATED_BULK",
                    admin_id=admin_id,
                    user_id=user_id,
                    details=f"KYC status batch updated to: {new_status}"
                )
                db_session.add(audit)
            
            await db_session.commit()
            logger.info(f"Updated KYC status for {len(user_ids)} users to {new_status}")
            
            return {
                "success": True,
                "updated_count": len(user_ids),
                "new_status": new_status
            }
            
        except Exception as e:
            logger.error(f"Error updating KYC status: {e}")
            raise
    
    @staticmethod
    async def batch_adjust_balances(
        db_session: AsyncSession,
        adjustments: List[Dict],  # [{"user_id": int, "amount": float, "reason": str}, ...]
        admin_id: int
    ) -> Dict:
        """
        Apply balance adjustments to multiple users.
        
        adjustments format: [
            {"user_id": 1, "amount": 100.50, "reason": "Promotion"},
            {"user_id": 2, "amount": -50.00, "reason": "Fee reversal"},
        ]
        """
        try:
            result = {
                "total": len(adjustments),
                "successful": 0,
                "failed": 0,
                "errors": []
            }
            
            for adj in adjustments:
                try:
                    user_id = adj.get("user_id")
                    amount = float(adj.get("amount", 0))
                    reason = adj.get("reason", "Bulk adjustment")
                    
                    if not user_id:
                        result["errors"].append({"error": "user_id required"})
                        result["failed"] += 1
                        continue
                    
                    import uuid as _uuid
                    from decimal import Decimal
                    from models import Account as DBAccount, Transaction as DBTransaction

                    user = await db_session.get(DBUser, user_id)
                    if not user:
                        result["errors"].append({
                            "user_id": user_id,
                            "error": "User not found"
                        })
                        result["failed"] += 1
                        continue

                    acc_res = await db_session.execute(
                        select(DBAccount).where(DBAccount.owner_id == user_id).order_by(DBAccount.id.asc()).with_for_update()
                    )
                    acct = acc_res.scalars().first()
                    if not acct:
                        result["errors"].append({
                            "user_id": user_id,
                            "error": "Account not found"
                        })
                        result["failed"] += 1
                        continue

                    abs_amt = Decimal(str(round(abs(amount), 2)))
                    if abs_amt <= 0:
                        result["errors"].append({"user_id": user_id, "error": "Amount must be non-zero"})
                        result["failed"] += 1
                        continue

                    new_bal = Decimal(str(round(float(acct.balance or 0) + amount, 2)))
                    if new_bal < 0:
                        result["errors"].append({"user_id": user_id, "error": "Insufficient balance for debit adjustment"})
                        result["failed"] += 1
                        continue
                    acct.balance = new_bal
                    db_session.add(acct)

                    is_credit = amount >= 0
                    ref_num = f"BLK-ADJ-{_uuid.uuid4().hex[:8].upper()}"
                    txn = DBTransaction(
                        user_id=user_id,
                        account_id=acct.id,
                        amount=abs_amt,
                        transaction_type="admin_fund" if is_credit else "admin_debit",
                        direction="credit" if is_credit else "debit",
                        status="completed",
                        description=f"Bulk adjustment: {reason}",
                        reference_number=ref_num,
                    )
                    db_session.add(txn)
                    await db_session.flush()

                    ledger_entry = Ledger(
                        user_id=user_id,
                        entry_type="credit" if is_credit else "debit",
                        amount=abs_amt,
                        transaction_id=txn.id,
                        source_user_id=admin_id if is_credit else user_id,
                        destination_user_id=user_id if is_credit else 1,
                        description=f"Bulk adjustment: {reason}",
                        reference_number=ref_num,
                        status="posted",
                        posted_at=datetime.utcnow(),
                    )
                    db_session.add(ledger_entry)
                    
                    # Log action
                    audit = AuditLog(
                        action_type="BALANCE_ADJUSTED_BULK",
                        admin_id=admin_id,
                        user_id=user_id,
                        details=f"Balance adjustment: {amount} | Reason: {reason}"
                    )
                    db_session.add(audit)
                    
                    result["successful"] += 1
                    
                except Exception as e:
                    result["errors"].append({
                        "user_id": adj.get("user_id"),
                        "error": str(e)
                    })
                    result["failed"] += 1
            
            await db_session.commit()
            logger.info(f"Batch balance adjustments: {result['successful']} successful, {result['failed']} failed")
            return result
            
        except Exception as e:
            logger.error(f"Error in batch balance adjustment: {e}")
            raise
