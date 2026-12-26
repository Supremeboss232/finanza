"""
Audit Logging Service - Persistent audit trail for regulatory compliance.
Supports both AsyncSession and synchronous SQLAlchemy Session callers.
"""

from datetime import datetime, date
from typing import Optional, Dict, Any, List
import json
import logging

from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from models import User, Account, Transaction, AuditLog, Settlement
from crypto_vault import compute_audit_hmac, verify_audit_hmac

log = logging.getLogger(__name__)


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


class AuditService:
    """Persistent audit logging service backed by the AuditLog table."""

    @staticmethod
    async def _resolve_actor_id(db: Any, preferred_user_id: Optional[int]) -> Optional[int]:
        if preferred_user_id:
            res = await _exec(db, select(User.id).where(User.id == preferred_user_id).limit(1))
            uid = res.scalar_one_or_none()
            if uid is not None:
                return int(uid)
        res = await _exec(db, select(User.id).where(User.is_admin == True).order_by(User.id.asc()).limit(1))
        admin_uid = res.scalar_one_or_none()
        if admin_uid is not None:
            return int(admin_uid)
        res_any = await _exec(db, select(User.id).order_by(User.id.asc()).limit(1))
        any_uid = res_any.scalar_one_or_none()
        return int(any_uid) if any_uid is not None else None

    @staticmethod
    async def log_action(
        db: Any,
        action: str,
        entity_type: str,
        entity_id: int,
        user_id: Optional[int] = None,
        old_value: Optional[Dict] = None,
        new_value: Optional[Dict] = None,
        reason: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
        api_endpoint: Optional[str] = None,
        status_code: Optional[int] = None,
    ) -> bool:
        """Persist an immutable audit log record to `audit_logs`."""
        try:
            payload = {
                "entity_type": entity_type,
                "entity_id": entity_id,
                "old_value": old_value,
                "new_value": new_value,
                "ip_address": ip_address,
                "user_agent": user_agent,
                "api_endpoint": api_endpoint,
                "status_code": status_code,
            }
            log.info(f"AUDIT: {action} {entity_type}:{entity_id}")

            actor_id = await AuditService._resolve_actor_id(db, user_id)
            if actor_id is None:
                return True

            prev_seq = 0
            prev_hmac = "GENESIS"
            last_res = await _exec(
                db,
                select(AuditLog).order_by(AuditLog.id.desc()).limit(1),
            )
            last_row = last_res.scalar_one_or_none()
            if last_row and isinstance(last_row.details, str):
                try:
                    last_json = json.loads(last_row.details)
                    if isinstance(last_json, dict) and isinstance(last_json.get("_chain"), dict):
                        prev_seq = int(last_json["_chain"].get("seq", 0))
                        prev_hmac = str(last_json["_chain"].get("hmac", "GENESIS"))
                except Exception:
                    pass

            seq = prev_seq + 1
            canonical_body = json.dumps(
                {
                    "action": action,
                    "admin_id": actor_id,
                    "reason": reason,
                    "payload": payload,
                },
                sort_keys=True,
                default=str,
            )
            entry_hmac = compute_audit_hmac(seq, prev_hmac, canonical_body)
            sealed_payload = dict(payload)
            sealed_payload["_chain"] = {"seq": seq, "prev": prev_hmac, "hmac": entry_hmac}

            entry = AuditLog(
                admin_id=actor_id,
                user_id=entity_id if entity_type == "user" else user_id,
                account_id=entity_id if entity_type == "account" else None,
                action_type=action,
                reason=reason,
                details=json.dumps(sealed_payload, default=str),
                status="success" if (status_code is None or status_code < 400) else "failed",
                status_message=api_endpoint,
            )
            db.add(entry)
            await _commit(db)
            return True
        except Exception as e:
            log.error(f"Error logging audit: {e}")
            try:
                await _rollback(db)
            except Exception:
                pass
            return False

    @staticmethod
    async def verify_audit_chain(db: Any, limit: int = 1000) -> Dict[str, Any]:
        """Verify HMAC-SHA256 integrity across chained entries in `audit_logs`."""
        res = await _exec(
            db,
            select(AuditLog).order_by(AuditLog.id.asc()).limit(limit),
        )
        rows = res.scalars().all()
        checked = 0
        broken_ids: List[int] = []
        expected_prev = "GENESIS"
        expected_seq = 0

        for row in rows:
            if not isinstance(row.details, str):
                continue
            try:
                parsed = json.loads(row.details)
            except Exception:
                continue
            if not isinstance(parsed, dict) or "_chain" not in parsed:
                continue

            chain = parsed["_chain"]
            if not isinstance(chain, dict):
                broken_ids.append(row.id)
                continue

            checked += 1
            seq = int(chain.get("seq", -1))
            prev_hmac = str(chain.get("prev", ""))
            entry_hmac = str(chain.get("hmac", ""))

            body_payload = {k: v for k, v in parsed.items() if k != "_chain"}
            canonical_body = json.dumps(
                {
                    "action": row.action_type,
                    "admin_id": row.admin_id,
                    "reason": row.reason,
                    "payload": body_payload,
                },
                sort_keys=True,
                default=str,
            )
            expected_seq += 1
            if (
                seq != expected_seq
                or prev_hmac != expected_prev
                or not verify_audit_hmac(seq, prev_hmac, canonical_body, entry_hmac)
            ):
                broken_ids.append(row.id)
            expected_prev = entry_hmac
            expected_seq = seq

        return {
            "valid": len(broken_ids) == 0,
            "checked_chained_entries": checked,
            "broken_ids": broken_ids,
        }

    @staticmethod
    async def log_user_action(
        db: Any,
        action: str,
        target_user_id: int,
        current_user_id: Optional[int] = None,
        change_details: Optional[Dict] = None,
        reason: Optional[str] = None,
    ) -> bool:
        return await AuditService.log_action(
            db,
            action=action,
            entity_type="user",
            entity_id=target_user_id,
            user_id=current_user_id,
            new_value=change_details,
            reason=reason,
        )

    @staticmethod
    async def log_account_action(
        db: Any,
        action: str,
        account_id: int,
        old_balance: Optional[float] = None,
        new_balance: Optional[float] = None,
        user_id: Optional[int] = None,
        reason: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> bool:
        merged: Dict[str, Any] = {}
        if new_balance is not None:
            merged["balance"] = new_balance
        if details:
            merged.update(details)
        return await AuditService.log_action(
            db,
            action=action,
            entity_type="account",
            entity_id=account_id,
            user_id=user_id,
            old_value={"balance": old_balance} if old_balance is not None else None,
            new_value=merged or None,
            reason=reason,
        )

    @staticmethod
    async def log_transaction_action(
        db: Any,
        action: str,
        transaction_id: Optional[int] = None,
        old_status: Optional[str] = None,
        new_status: Optional[str] = None,
        amount: Optional[float] = None,
        user_id: Optional[int] = None,
        reason: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> bool:
        d = details or {}
        resolved_id = (
            transaction_id
            or d.get("transaction_id")
            or d.get("dispute_id")
            or d.get("return_id")
            or d.get("nsf_id")
            or d.get("exception_id")
            or 0
        )
        new_val: Dict[str, Any] = {}
        if new_status is not None:
            new_val["status"] = new_status
        if amount is not None:
            new_val["amount"] = amount
        if d:
            new_val.update(d)
        return await AuditService.log_action(
            db,
            action=action,
            entity_type="transaction",
            entity_id=resolved_id,
            user_id=user_id,
            old_value={"status": old_status} if old_status is not None else None,
            new_value=new_val or None,
            reason=reason,
        )

    @staticmethod
    async def log_loan_action(
        db: Any,
        action: str,
        loan_id: int,
        old_status: Optional[str] = None,
        new_status: Optional[str] = None,
        amount: Optional[float] = None,
        user_id: Optional[int] = None,
        reason: Optional[str] = None,
    ) -> bool:
        return await AuditService.log_action(
            db,
            action=action,
            entity_type="loan",
            entity_id=loan_id,
            user_id=user_id,
            old_value={"status": old_status},
            new_value={"status": new_status, "amount": amount},
            reason=reason,
        )

    @staticmethod
    async def log_data_access(
        db: Any,
        user_id: int,
        entity_type: str,
        entity_id: int,
        fields_accessed: List[str],
        ip_address: Optional[str] = None,
    ) -> bool:
        return await AuditService.log_action(
            db,
            action="read",
            entity_type=entity_type,
            entity_id=entity_id,
            user_id=user_id,
            new_value={"fields": fields_accessed},
            ip_address=ip_address,
            reason="Sensitive data access",
        )

    @staticmethod
    async def log_auth_event(
        db: Any,
        user_id: int,
        event_type: str,
        success: bool,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> bool:
        return await AuditService.log_action(
            db,
            action=event_type,
            entity_type="user",
            entity_id=user_id,
            user_id=user_id,
            new_value={"success": success},
            ip_address=ip_address,
            user_agent=user_agent,
            status_code=200 if success else 401,
        )

    @staticmethod
    async def log_settlement(
        db: Any,
        transaction_id: int,
        old_status: str,
        new_status: str,
        settlement_rail: str,
        settlement_time: Optional[datetime] = None,
    ) -> bool:
        return await AuditService.log_action(
            db,
            action="settle",
            entity_type="transaction",
            entity_id=transaction_id,
            old_value={"status": old_status},
            new_value={
                "status": new_status,
                "rail": settlement_rail,
                "time": settlement_time.isoformat() if settlement_time else None,
            },
            reason=f"Settlement via {settlement_rail}",
        )

    @staticmethod
    async def log_compliance_action(
        db: Any,
        action: str,
        user_id: Optional[int] = None,
        compliance_type: str = "compliance",
        details: Optional[Dict] = None,
        outcome: Optional[str] = None,
    ) -> bool:
        d = details or {}
        resolved_id = (
            user_id
            if user_id is not None
            else (
                d.get("loan_id")
                or d.get("check_id")
                or d.get("application_id")
                or d.get("hmda_app_id")
                or 0
            )
        )
        new_val = dict(d)
        if outcome is not None:
            new_val["outcome"] = outcome
        return await AuditService.log_action(
            db,
            action=f"compliance_{action}",
            entity_type=compliance_type,
            entity_id=resolved_id,
            user_id=user_id,
            new_value=new_val or None,
        )

    @staticmethod
    async def get_audit_trail(
        db: Any,
        entity_type: str,
        entity_id: int,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """Retrieve persisted audit trail entries from `audit_logs`."""
        try:
            stmt = select(AuditLog)
            if entity_type == "account":
                stmt = stmt.where(AuditLog.account_id == entity_id)
            elif entity_type == "user":
                stmt = stmt.where(or_(AuditLog.user_id == entity_id, AuditLog.admin_id == entity_id))
            else:
                stmt = stmt.where(AuditLog.details.contains(f'"entity_type": "{entity_type}"'))
            stmt = stmt.order_by(AuditLog.created_at.desc()).limit(limit)
            res = await _exec(db, stmt)
            rows = res.scalars().all()
            entries = []
            for r in rows:
                parsed_details = None
                if r.details:
                    try:
                        parsed_details = json.loads(r.details)
                    except Exception:
                        parsed_details = r.details
                entries.append({
                    "id": r.id,
                    "admin_id": r.admin_id,
                    "user_id": r.user_id,
                    "account_id": r.account_id,
                    "action": r.action_type,
                    "reason": r.reason,
                    "details": parsed_details,
                    "status": r.status,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                })
            return {
                "success": True,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "entries": entries,
            }
        except Exception as e:
            log.error(f"Error retrieving audit trail: {e}")
            return {"success": False, "error": str(e)}


class ReconciliationService:
    """Daily/periodic reconciliation of settlement and accounting."""

    @staticmethod
    async def _calc_account_tx_balance(db: Any, account_id: int) -> float:
        cred_res = await _exec(
            db,
            select(func.coalesce(func.sum(Transaction.amount), 0)).where(
                Transaction.account_id == account_id,
                Transaction.direction == "credit",
                Transaction.status == "completed",
            ),
        )
        deb_res = await _exec(
            db,
            select(func.coalesce(func.sum(Transaction.amount), 0)).where(
                Transaction.account_id == account_id,
                Transaction.direction == "debit",
                Transaction.status == "completed",
            ),
        )
        return float(cred_res.scalar() or 0) - float(deb_res.scalar() or 0)

    @staticmethod
    async def daily_reconciliation(db: Any) -> Dict[str, Any]:
        """Perform daily reconciliation of settled transactions and account balances."""
        try:
            today = date.today()
            settled_res = await _exec(
                db,
                select(Settlement).where(Settlement.status == "settled"),
            )
            settled_txns = [
                s for s in settled_res.scalars().all()
                if s.settled_at and s.settled_at.date() == today
            ]

            total_settled = 0.0
            for s in settled_txns:
                tx_res = await _exec(db, select(Transaction).where(Transaction.id == s.transaction_id))
                tx = tx_res.scalar_one_or_none()
                if tx:
                    total_settled += float(tx.amount or 0)

            discrepancies = []
            acc_res = await _exec(db, select(Account).where(Account.status != "closed"))
            for account in acc_res.scalars().all():
                calculated_balance = await ReconciliationService._calc_account_tx_balance(db, account.id)
                stored_balance = float(account.balance or 0)
                if abs(calculated_balance - stored_balance) > 0.01:
                    discrepancies.append({
                        "account_id": account.id,
                        "stored_balance": stored_balance,
                        "calculated_balance": calculated_balance,
                        "difference": round(calculated_balance - stored_balance, 2),
                    })

            await AuditService.log_action(
                db,
                action="reconcile",
                entity_type="settlement",
                entity_id=0,
                new_value={
                    "date": today.isoformat(),
                    "total_settled": total_settled,
                    "transaction_count": len(settled_txns),
                    "discrepancies": len(discrepancies),
                },
            )

            return {
                "success": True,
                "reconciliation_date": today.isoformat(),
                "transactions_reconciled": len(settled_txns),
                "total_amount": total_settled,
                "discrepancies": discrepancies,
                "status": "success" if not discrepancies else "warning",
            }
        except Exception as e:
            log.error(f"Error in daily reconciliation: {e}")
            return {"success": False, "error": str(e)}

    @staticmethod
    async def verify_balances(db: Any, account_id: int) -> Dict[str, Any]:
        """Verify account balance integrity against completed transactions."""
        try:
            acc_res = await _exec(db, select(Account).where(Account.id == account_id))
            account = acc_res.scalar_one_or_none()
            if not account:
                return {"success": False, "error": "Account not found"}

            calculated = await ReconciliationService._calc_account_tx_balance(db, account_id)
            stored = float(account.balance or 0)
            difference = round(calculated - stored, 2)

            return {
                "success": True,
                "account_id": account_id,
                "stored_balance": stored,
                "calculated_balance": calculated,
                "difference": difference,
                "in_balance": abs(difference) < 0.01,
            }
        except Exception as e:
            log.error(f"Error verifying balance: {e}")
            return {"success": False, "error": str(e)}
