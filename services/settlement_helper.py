"""
Atomic Transaction Settlement & External Deposit Reconciliation Helper
======================================================================

Provides idempotent, row-locked (FOR UPDATE) settlement for pending/held
transactions and reconciliation for completed external_deposit rows that were
previously marked completed without crediting Account.balance or Ledger.
"""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List, Optional
from sqlalchemy import select, and_, exists
from sqlalchemy.ext.asyncio import AsyncSession

from models import (
    Account,
    AuditLog,
    Ledger as DBLedger,
    Notification as DBNotification,
    Transaction,
)

CREDIT_TXN_TYPES = {
    "deposit",
    "external_deposit",
    "mobile_deposit",
    "credit",
    "transfer_received",
    "transfer_in",
    "deposit_withdrawal",
    "loan_disbursement",
    "investment_liquidation",
    "card_withdrawal",
    "card_purchase_credit",
    "admin_fund",
    "admin_credit",
    "bulk_fund",
    "interest",
    "dispute_credit",
    "cross_currency_transfer_in",
    "interbank_settlement_credit",
    "system_seed",
}

DEBIT_TXN_TYPES = {
    "withdrawal",
    "transfer",
    "wire_transfer",
    "ach",
    "rtp",
    "fednow",
    "bill_pay",
    "debit",
    "loan_repayment",
    "deposit_lock",
    "investment_purchase",
    "insurance_premium",
    "card_deposit",
    "card_purchase",
    "fx_currency_exchange",
    "international_transfer",
    "admin_debit",
    "fee",
}


def is_credit_transaction(txn: Transaction) -> bool:
    direction = (getattr(txn, "direction", None) or "").strip().lower()
    if direction == "credit":
        return True
    if direction == "debit":
        return False
    tt = (getattr(txn, "transaction_type", None) or "").strip().lower()
    if tt in CREDIT_TXN_TYPES:
        return True
    if tt in DEBIT_TXN_TYPES:
        return False
    return float(getattr(txn, "amount", 0) or 0) > 0


def _clean_settled_description(desc: Optional[str]) -> str:
    text = desc or "External Deposit"
    text = text.replace("(Pending Clearing Verification)", "(Cleared)")
    text = text.replace("(Awaiting Settlement Webhook)", "(Settled)")
    return text


async def _get_locked_user_account(db: AsyncSession, user_id: int, account_id: Optional[int]) -> Optional[Account]:
    if account_id:
        res = await db.execute(
            select(Account).where(Account.id == account_id).with_for_update()
        )
        acc = res.scalar_one_or_none()
        if acc:
            return acc
    res = await db.execute(
        select(Account).where(Account.owner_id == user_id).order_by(Account.id.asc()).with_for_update()
    )
    return res.scalars().first()


async def _has_posted_credit_ledger(db: AsyncSession, txn_id: int, user_id: int) -> bool:
    res = await db.execute(
        select(DBLedger.id).where(
            DBLedger.transaction_id == txn_id,
            DBLedger.user_id == user_id,
            DBLedger.entry_type == "credit",
            DBLedger.status == "posted",
        )
    )
    return res.scalar_one_or_none() is not None


async def settle_transaction_atomic(
    db: AsyncSession,
    txn_id: int,
    decision: str = "approve",
    admin_id: Optional[int] = 1,
    reason: Optional[str] = None,
) -> Dict:
    """
    Atomically settle or reject a transaction with row locking and double-entry ledger updates.
    Safe against duplicate invocations.
    """
    res = await db.execute(
        select(Transaction).where(Transaction.id == txn_id).with_for_update()
    )
    txn = res.scalar_one_or_none()
    if not txn:
        return {"success": False, "updated": False, "error": "Transaction not found"}

    norm_decision = (decision or "approve").strip().lower()
    prev_status = (txn.status or "pending").strip().lower()
    amt = Decimal(str(round(abs(float(txn.amount or 0)), 2)))
    now = datetime.utcnow()

    if norm_decision in ("approve", "complete", "completed", "settle", "settled", "confirm", "force_clear"):
        if is_credit_transaction(txn):
            credited = False
            if amt > 0 and txn.user_id and not await _has_posted_credit_ledger(db, txn.id, txn.user_id):
                acct = await _get_locked_user_account(db, txn.user_id, txn.account_id)
                if acct:
                    if not txn.account_id:
                        txn.account_id = acct.id
                    acct.balance = Decimal(str(round(float(acct.balance or 0) + float(amt), 2)))
                    db.add(acct)

                    ref_num = txn.reference_number or f"TXN-{txn.id}"
                    clean_desc = _clean_settled_description(txn.description)

                    sys_debit = DBLedger(
                        user_id=1,
                        entry_type="debit",
                        amount=amt,
                        transaction_id=txn.id,
                        source_user_id=1,
                        destination_user_id=txn.user_id,
                        description=f"Debit: {clean_desc}",
                        reference_number=ref_num,
                        status="posted",
                        posted_at=now,
                    )
                    db.add(sys_debit)
                    await db.flush()

                    user_credit = DBLedger(
                        user_id=txn.user_id,
                        entry_type="credit",
                        amount=amt,
                        transaction_id=txn.id,
                        related_entry_id=sys_debit.id,
                        source_user_id=1,
                        destination_user_id=txn.user_id,
                        description=f"Credit: {clean_desc}",
                        reference_number=ref_num,
                        status="posted",
                        posted_at=now,
                    )
                    db.add(user_credit)
                    await db.flush()
                    sys_debit.related_entry_id = user_credit.id
                    db.add(sys_debit)

                    db.add(DBNotification(
                        user_id=txn.user_id,
                        title="Deposit Settled & Credited",
                        message=f"${float(amt):,.2f} ({ref_num}) has cleared and been credited to account {acct.account_number}.",
                        notification_type="transaction",
                        is_read=False,
                    ))
                    credited = True

            txn.direction = "credit"
            txn.description = _clean_settled_description(txn.description)
            txn.status = "completed"
            txn.updated_at = now
            db.add(txn)
            return {
                "success": True,
                "updated": credited or prev_status != "completed",
                "credited": credited,
                "transaction_id": txn.id,
                "status": "completed",
            }
        else:
            if prev_status == "completed":
                return {
                    "success": True,
                    "updated": False,
                    "credited": False,
                    "transaction_id": txn.id,
                    "status": "completed",
                }

            if txn.recipient_user_id and txn.recipient_user_id != txn.user_id and amt > 0:
                cr_ref = f"{txn.reference_number or f'TXN-{txn.id}'}-CR"
                dup_cr = await db.execute(select(Transaction.id).where(Transaction.reference_number == cr_ref))
                if dup_cr.scalar_one_or_none() is None:
                    rec_acc = await _get_locked_user_account(db, txn.recipient_user_id, None)
                    if rec_acc:
                        rec_acc.balance = Decimal(str(round(float(rec_acc.balance or 0) + float(amt), 2)))
                        db.add(rec_acc)
                        rec_txn = Transaction(
                            user_id=txn.recipient_user_id,
                            account_id=rec_acc.id,
                            recipient_user_id=txn.user_id,
                            amount=amt,
                            transaction_type="transfer_received",
                            direction="credit",
                            status="completed",
                            description=f"Incoming Transfer (Ref: {txn.reference_number or txn.id})",
                            reference_number=cr_ref,
                        )
                        db.add(rec_txn)
                        await db.flush()
                        db.add(DBLedger(
                            user_id=txn.recipient_user_id,
                            entry_type="credit",
                            amount=amt,
                            transaction_id=rec_txn.id,
                            source_user_id=txn.user_id,
                            destination_user_id=txn.recipient_user_id,
                            description=rec_txn.description,
                            reference_number=cr_ref,
                            status="posted",
                            posted_at=now,
                        ))
                        db.add(DBNotification(
                            user_id=txn.recipient_user_id,
                            title="Transfer Funds Received",
                            message=f"You received ${float(amt):,.2f} (Ref: {txn.reference_number or txn.id}) in account {rec_acc.account_number}.",
                            notification_type="transaction",
                            is_read=False,
                        ))

            txn.status = "completed"
            txn.updated_at = now
            db.add(txn)
            return {
                "success": True,
                "updated": True,
                "credited": False,
                "transaction_id": txn.id,
                "status": "completed",
            }

    # Reject / fail path
    refunded = False
    if not is_credit_transaction(txn) and prev_status in ("pending", "pending_compliance", "blocked", "pending_review") and amt > 0 and txn.user_id:
        rev_ref = f"{txn.reference_number or f'TXN-{txn.id}'}-REV"
        dup_rev = await db.execute(select(Transaction.id).where(Transaction.reference_number == rev_ref))
        if dup_rev.scalar_one_or_none() is None:
            sender_acc = await _get_locked_user_account(db, txn.user_id, txn.account_id)
            if sender_acc:
                sender_acc.balance = Decimal(str(round(float(sender_acc.balance or 0) + float(amt), 2)))
                db.add(sender_acc)
                rev_txn = Transaction(
                    user_id=txn.user_id,
                    account_id=sender_acc.id,
                    amount=amt,
                    transaction_type="dispute_credit",
                    direction="credit",
                    status="completed",
                    description=f"Reversal / Refund for rejected {txn.reference_number or f'TXN-{txn.id}'}" + (f" ({reason})" if reason else ""),
                    reference_number=rev_ref,
                )
                db.add(rev_txn)
                await db.flush()
                db.add(DBLedger(
                    user_id=txn.user_id,
                    entry_type="credit",
                    amount=amt,
                    transaction_id=rev_txn.id,
                    source_user_id=1,
                    destination_user_id=txn.user_id,
                    description=rev_txn.description,
                    reference_number=rev_ref,
                    status="posted",
                    posted_at=now,
                ))
                db.add(DBNotification(
                    user_id=txn.user_id,
                    title="Transaction Rejected & Refunded",
                    message=f"Transaction {txn.reference_number or f'TXN-{txn.id}'} for ${float(amt):,.2f} was rejected and refunded to account {sender_acc.account_number}.",
                    notification_type="transaction",
                    is_read=False,
                ))
                refunded = True

    txn.status = "failed"
    txn.updated_at = now
    db.add(txn)
    return {
        "success": True,
        "updated": prev_status != "failed" or refunded,
        "refunded": refunded,
        "transaction_id": txn.id,
        "status": "failed",
    }


def _unsettled_external_deposit_filter():
    posted_credit_exists = exists().where(
        and_(
            DBLedger.transaction_id == Transaction.id,
            DBLedger.user_id == Transaction.user_id,
            DBLedger.entry_type == "credit",
            DBLedger.status == "posted",
        )
    )
    return and_(
        Transaction.status == "completed",
        Transaction.transaction_type.in_(["external_deposit", "mobile_deposit"]),
        Transaction.amount > 0,
        ~posted_credit_exists,
    )


async def count_unsettled_external_deposits(db: AsyncSession, user_id: Optional[int] = None) -> int:
    from sqlalchemy import func
    stmt = select(func.count(Transaction.id)).where(_unsettled_external_deposit_filter())
    if user_id is not None:
        stmt = stmt.where(Transaction.user_id == user_id)
    return int(await db.scalar(stmt) or 0)


async def reconcile_unsettled_external_deposits(
    db: AsyncSession,
    admin_id: int = 1,
    user_id: Optional[int] = None,
) -> Dict:
    """
    Find completed external_deposit / mobile_deposit rows that have NO posted credit
    Ledger entry (for example, previously released by status-only bulk ops) and
    atomically credit Account.balance, record Ledger entries, and clean descriptions.
    """
    stmt = select(Transaction.id).where(_unsettled_external_deposit_filter())
    if user_id is not None:
        stmt = stmt.where(Transaction.user_id == user_id)
    stmt = stmt.order_by(Transaction.id.asc())

    res = await db.execute(stmt)
    txn_ids: List[int] = [row[0] for row in res.all()]

    settled_ids: List[int] = []
    total_credited = Decimal("0.00")

    for tid in txn_ids:
        outcome = await settle_transaction_atomic(db, tid, decision="approve", admin_id=admin_id)
        if outcome.get("success") and outcome.get("credited"):
            settled_ids.append(tid)
            t = await db.get(Transaction, tid)
            if t:
                total_credited += Decimal(str(round(abs(float(t.amount or 0)), 2)))

    if settled_ids:
        db.add(AuditLog(
            admin_id=admin_id,
            user_id=user_id or admin_id,
            action_type="RECONCILE_UNSETTLED_DEPOSITS",
            details=f"Reconciled {len(settled_ids)} unsettled external deposits totaling ${float(total_credited):,.2f} (IDs: {settled_ids[:25]})",
        ))

    return {
        "success": True,
        "reconciled_count": len(settled_ids),
        "transaction_ids": settled_ids,
        "total_credited": float(total_credited),
    }
