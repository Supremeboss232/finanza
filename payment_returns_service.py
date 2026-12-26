# payment_returns_service.py
# ACH returns, NSF handling, disputes, exceptions

from sqlalchemy.orm import Session
from sqlalchemy import and_
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Dict, Optional
from models import (
    ACHReturn, NSFManagement, PaymentException, TransactionDispute,
    ReturnProcessing, Transaction, Account, User, ACHEntry
)


class ACHReturnService:
    """ACH return processing"""
    
    # NACHA return codes
    RETURN_CODES = {
        "R01": "Insufficient Funds",
        "R02": "Account Closed",
        "R03": "No Account/Unable to Locate Account",
        "R04": "Invalid Account Number Structure",
        "R05": "Unauthorized User-Initiated Entry",
        "R07": "Authorization Revoked",
        "R08": "Payment Stopped",
        "R09": "Uncollected Funds",
        "R10": "Customer Advises Unauthorized, Improper, Ineligible",
        "R11": "Check Digit Error",
        "R13": "Invalid ACH Routing Number",
        "R14": "Representative Payee Deceased or Unable to Continue",
        "R15": "Beneficiary or Account Holder Deceased",
        "R16": "Account Frozen",
        "R17": "Credit Frozen",
        "R20": "Non-Transaction Account",
        "R23": "Credit Entry Refused by Receiver",
        "R29": "Corporate Customer Advises Not Authorized"
    }
    
    @staticmethod
    async def process_return(
        db: Session,
        original_transaction_id: int,
        return_code: str,
        return_date: Optional[datetime] = None
    ) -> Dict:
        """Process ACH return"""
        try:
            if return_date is None:
                return_date = datetime.utcnow()
            
            transaction = db.query(Transaction).filter(
                Transaction.id == original_transaction_id
            ).first()
            
            if not transaction:
                return {"success": False, "error": "Transaction not found"}
            
            # Determine if correctable
            correctable_codes = ["R01", "R09", "R11", "R13", "R16"]
            is_correctable = return_code in correctable_codes
            
            # Create return record using real ACHReturn columns
            ach_return = ACHReturn(
                transaction_id=original_transaction_id,
                return_code=return_code,
                return_reason=ACHReturnService.RETURN_CODES.get(return_code, "Unknown"),
                return_date=return_date,
                amount=abs(Decimal(str(transaction.amount or 0))).quantize(Decimal("0.01")),
                status="received",
            )
            
            # Update transaction status
            transaction.status = "returned"
            
            # Reverse transaction if needed (for debits)
            if transaction.direction == "debit":
                account = db.query(Account).filter(
                    Account.id == transaction.account_id
                ).first()
                if account:
                    cur_bal = Decimal(str(account.balance or 0))
                    tx_amt = Decimal(str(transaction.amount or 0))
                    account.balance = (cur_bal + tx_amt).quantize(Decimal("0.01"))
            
            db.add(ach_return)
            db.commit()
            db.refresh(ach_return)
            
            return {
                "success": True,
                "return_id": ach_return.id,
                "return_code": return_code,
                "reason": ach_return.return_reason,
                "is_correctable": is_correctable,
                "return_date": return_date.isoformat()
            }
        except Exception as e:
            db.rollback()
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def submit_correction(
        db: Session,
        return_id: int,
        corrected_transaction_id: Optional[int] = None
    ) -> Dict:
        """Submit correcting ACH entry"""
        try:
            ach_return = db.query(ACHReturn).filter(
                ACHReturn.id == return_id
            ).first()
            
            correctable_codes = {"R01", "R09", "R11", "R13", "R16"}
            if not ach_return or ach_return.return_code not in correctable_codes:
                return {"success": False, "error": "Return not correctable"}
            
            now = datetime.utcnow()
            ach_return.status = "corrected"
            if corrected_transaction_id is not None:
                entry = db.query(ACHEntry).filter(ACHEntry.id == corrected_transaction_id).first()
                if entry:
                    ach_return.correction_entry_id = entry.id
            
            db.commit()
            
            return {
                "success": True,
                "return_id": return_id,
                "correction_submitted_date": now.isoformat(),
                "status": "correction_pending"
            }
        except Exception as e:
            db.rollback()
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def get_return_status(db: Session, return_id: int) -> Dict:
        """Get return status"""
        try:
            ach_return = db.query(ACHReturn).filter(
                ACHReturn.id == return_id
            ).first()
            
            if not ach_return:
                return {"success": False, "error": "Return not found"}
            
            correctable_codes = {"R01", "R09", "R11", "R13", "R16"}
            return {
                "success": True,
                "return_id": return_id,
                "transaction_id": ach_return.transaction_id,
                "return_code": ach_return.return_code,
                "reason": ach_return.return_reason,
                "amount": float(ach_return.amount or 0),
                "return_date": ach_return.return_date.isoformat() if ach_return.return_date else None,
                "is_correctable": ach_return.return_code in correctable_codes,
                "correction_submitted": ach_return.status == "corrected",
                "status": ach_return.status,
            }
        except Exception as e:
            return {"success": False, "error": str(e)}


class NSFService:
    """Non-Sufficient Funds management"""
    
    # NSF fee configuration
    NSF_FEE = 35.0
    NSF_RETRY_DAYS = 2
    
    @staticmethod
    async def check_available_balance(
        db: Session,
        account_id: int,
        transaction_amount: float
    ) -> Dict:
        """Pre-transaction NSF check"""
        try:
            account = db.query(Account).filter(Account.id == account_id).first()
            
            if not account:
                return {"success": False, "error": "Account not found"}
            
            bal = Decimal(str(account.balance or 0))
            req = Decimal(str(transaction_amount or 0))
            if bal < req:
                shortage = float((req - bal).quantize(Decimal("0.01")))
                return {
                    "success": False,
                    "nsf_risk": True,
                    "current_balance": float(bal),
                    "transaction_amount": float(req),
                    "shortage_amount": shortage
                }
            
            return {
                "success": True,
                "nsf_risk": False,
                "current_balance": float(bal),
                "available_balance": float((bal - req).quantize(Decimal("0.01")))
            }
        except Exception as e:
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def apply_nsf_fee(
        db: Session,
        transaction_id: int,
        account_id: int
    ) -> Dict:
        """Apply NSF fee to account"""
        try:
            transaction = db.query(Transaction).filter(
                Transaction.id == transaction_id
            ).first()
            
            account = db.query(Account).filter(Account.id == account_id).first()
            
            if not transaction or not account:
                return {"success": False, "error": "Transaction or account not found"}
            
            cur_bal = Decimal(str(account.balance or 0))
            tx_amt = Decimal(str(transaction.amount or 0))
            fee_dec = Decimal(str(NSFService.NSF_FEE)).quantize(Decimal("0.01"))
            shortage = (tx_amt - cur_bal).quantize(Decimal("0.01")) if tx_amt > cur_bal else Decimal("0.00")
            
            # Create NSF record using real NSFManagement columns
            nsf = NSFManagement(
                transaction_id=transaction_id,
                account_id=account_id,
                insufficient_amount=shortage,
                nsf_fee=fee_dec,
                status="charged",
                notes=f"Transaction amount {tx_amt}",
            )
            
            account.balance = (cur_bal - fee_dec).quantize(Decimal("0.01"))
            transaction.status = "nsf"
            
            db.add(nsf)
            db.commit()
            db.refresh(nsf)
            
            return {
                "success": True,
                "nsf_id": nsf.id,
                "nsf_fee": float(fee_dec),
                "new_balance": float(account.balance),
                "shortage_amount": float(shortage)
            }
        except Exception as e:
            db.rollback()
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def attempt_recovery(
        db: Session,
        nsf_id: int
    ) -> Dict:
        """Attempt to re-debit after funds available"""
        try:
            nsf = db.query(NSFManagement).filter(NSFManagement.id == nsf_id).first()
            
            if not nsf or nsf.status == "recovered":
                return {"success": False, "error": "NSF not found or already recovered"}
            
            account = db.query(Account).filter(Account.id == nsf.account_id).first()
            if not account:
                return {"success": False, "error": "Account not found"}
            
            cur_bal = Decimal(str(account.balance or 0))
            needed = Decimal(str(nsf.insufficient_amount or 0)).quantize(Decimal("0.01"))
            if cur_bal < needed:
                return {
                    "success": False,
                    "recovery_status": "insufficient_funds",
                    "current_balance": float(cur_bal),
                    "needed_amount": float(needed)
                }
            
            account.balance = (cur_bal - needed).quantize(Decimal("0.01"))
            nsf.status = "recovered"
            nsf.notes = f"{(nsf.notes or '').strip()} | Recovered {datetime.utcnow().isoformat()}".strip(" |")
            
            if needed > 0:
                recovery_txn = Transaction(
                    user_id=account.owner_id,
                    account_id=account.id,
                    amount=needed,
                    transaction_type="nsf_recovery",
                    direction="debit",
                    status="completed",
                    description="NSF recovery debit"
                )
                db.add(recovery_txn)
            db.commit()
            
            return {
                "success": True,
                "nsf_id": nsf_id,
                "recovery_status": "recovered",
                "amount_recovered": float(needed),
                "new_balance": float(account.balance)
            }
        except Exception as e:
            db.rollback()
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def reverse_nsf_fee(
        db: Session,
        nsf_id: int,
        reason: str
    ) -> Dict:
        """Reverse NSF fee"""
        try:
            nsf = db.query(NSFManagement).filter(NSFManagement.id == nsf_id).first()
            
            if not nsf:
                return {"success": False, "error": "NSF not found"}
            
            account = db.query(Account).filter(Account.id == nsf.account_id).first()
            
            if not account:
                return {"success": False, "error": "Account not found"}
            
            fee_dec = Decimal(str(nsf.nsf_fee or 0)).quantize(Decimal("0.01"))
            cur_bal = Decimal(str(account.balance or 0))
            account.balance = (cur_bal + fee_dec).quantize(Decimal("0.01"))
            nsf.status = "reversed"
            nsf.notes = f"Reversed: {reason}"
            
            db.commit()
            
            return {
                "success": True,
                "nsf_id": nsf_id,
                "fee_reversed": float(fee_dec),
                "new_balance": float(account.balance)
            }
        except Exception as e:
            db.rollback()
            return {"success": False, "error": str(e)}


class DisputeService:
    """Chargeback and dispute management"""
    
    @staticmethod
    async def file_dispute(
        db: Session,
        transaction_id: int,
        account_id: int,
        dispute_amount: float,
        dispute_reason: str
    ) -> Dict:
        """File a dispute/chargeback"""
        try:
            transaction = db.query(Transaction).filter(
                Transaction.id == transaction_id
            ).first()
            
            if not transaction:
                return {"success": False, "error": "Transaction not found"}
            
            dispute = TransactionDispute(
                transaction_id=transaction_id,
                user_id=transaction.user_id,
                dispute_amount=abs(Decimal(str(dispute_amount))).quantize(Decimal("0.01")),
                dispute_reason=dispute_reason,
                dispute_status="open",
            )
            
            db.add(dispute)
            db.commit()
            db.refresh(dispute)
            
            return {
                "success": True,
                "dispute_id": dispute.id,
                "dispute_status": dispute.dispute_status,
                "dispute_date": dispute.filed_date.isoformat() if dispute.filed_date else datetime.utcnow().isoformat()
            }
        except Exception as e:
            db.rollback()
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def submit_evidence(
        db: Session,
        dispute_id: int,
        evidence_description: str
    ) -> Dict:
        """Submit evidence for dispute"""
        try:
            dispute = db.query(TransactionDispute).filter(
                TransactionDispute.id == dispute_id
            ).first()
            
            if not dispute:
                return {"success": False, "error": "Dispute not found"}
            
            dispute.dispute_status = "investigating"
            if evidence_description:
                dispute.dispute_reason = f"{dispute.dispute_reason} | Evidence: {evidence_description}"[:500]
            
            db.commit()
            
            return {
                "success": True,
                "dispute_id": dispute_id,
                "status": "investigating",
                "evidence_submitted": True
            }
        except Exception as e:
            db.rollback()
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def resolve_dispute(
        db: Session,
        dispute_id: int,
        winning_party: str,
        resolution_notes: str
    ) -> Dict:
        """Resolve dispute"""
        try:
            dispute = db.query(TransactionDispute).filter(
                TransactionDispute.id == dispute_id
            ).first()
            
            if not dispute:
                return {"success": False, "error": "Dispute not found"}
            
            now = datetime.utcnow()
            dispute.dispute_status = "resolved"
            dispute.resolved_date = now
            if resolution_notes:
                dispute.dispute_reason = f"{dispute.dispute_reason} | Resolution ({winning_party}): {resolution_notes}"[:500]
            
            # If customer won, credit account via linked transaction
            if winning_party in ("customer", "favor_customer"):
                orig_tx = db.query(Transaction).filter(Transaction.id == dispute.transaction_id).first()
                if orig_tx and orig_tx.account_id:
                    account = db.query(Account).filter(Account.id == orig_tx.account_id).first()
                    if account:
                        amt_dec = Decimal(str(dispute.dispute_amount or 0)).quantize(Decimal("0.01"))
                        account.balance = (Decimal(str(account.balance or 0)) + amt_dec).quantize(Decimal("0.01"))
                        credit_txn = Transaction(
                            user_id=account.owner_id,
                            account_id=account.id,
                            amount=amt_dec,
                            transaction_type="dispute_credit",
                            direction="credit",
                            status="completed",
                            description="Chargeback credit - dispute won"
                        )
                        db.add(credit_txn)
            
            db.commit()
            
            return {
                "success": True,
                "dispute_id": dispute_id,
                "status": "resolved",
                "winning_party": winning_party,
                "resolution_date": now.isoformat()
            }
        except Exception as e:
            db.rollback()
            return {"success": False, "error": str(e)}


class ExceptionHandlingService:
    """Payment exception detection and handling"""
    
    @staticmethod
    async def detect_exception(
        db: Session,
        transaction_id: int
    ) -> Dict:
        """Detect payment exceptions"""
        try:
            transaction = db.query(Transaction).filter(
                Transaction.id == transaction_id
            ).first()
            
            if not transaction:
                return {"success": False, "error": "Transaction not found"}
            
            exceptions_detected = []
            
            # Check for NSF
            account = db.query(Account).filter(Account.id == transaction.account_id).first()
            
            if account and transaction.amount > account.balance:
                exceptions_detected.append("nsf")
            
            # Check for duplicates
            duplicate = db.query(Transaction).filter(
                and_(
                    Transaction.account_id == transaction.account_id,
                    Transaction.amount == transaction.amount,
                    Transaction.created_at >= datetime.utcnow() - timedelta(minutes=5),
                    Transaction.id != transaction_id
                )
            ).first()
            
            if duplicate:
                exceptions_detected.append("duplicate")
            
            return {
                "success": True,
                "transaction_id": transaction_id,
                "exceptions_detected": exceptions_detected,
                "exception_count": len(exceptions_detected)
            }
        except Exception as e:
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def escalate_exception(
        db: Session,
        transaction_id: int,
        exception_type: str,
        severity: str
    ) -> Dict:
        """Create and escalate exception"""
        try:
            exception = PaymentException(
                transaction_id=transaction_id,
                exception_type=exception_type,
                exception_code=f"EXC-{(severity or 'HIGH').upper()}",
                status="escalated",
                message=f"{exception_type} detected on transaction ({severity})",
            )
            
            db.add(exception)
            db.commit()
            db.refresh(exception)
            
            return {
                "success": True,
                "exception_id": exception.id,
                "status": "escalated",
                "severity": severity
            }
        except Exception as e:
            db.rollback()
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def resolve_exception(
        db: Session,
        exception_id: int,
        resolution_notes: str
    ) -> Dict:
        """Resolve exception"""
        try:
            exception = db.query(PaymentException).filter(
                PaymentException.id == exception_id
            ).first()
            
            if not exception:
                return {"success": False, "error": "Exception not found"}
            
            now = datetime.utcnow()
            exception.status = "resolved"
            exception.resolved_at = now
            exception.message = resolution_notes
            
            db.commit()
            
            return {
                "success": True,
                "exception_id": exception_id,
                "status": "resolved",
                "resolved_at": now.isoformat()
            }
        except Exception as e:
            db.rollback()
            return {"success": False, "error": str(e)}
