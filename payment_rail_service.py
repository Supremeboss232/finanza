"""
Payment Rail Service - Abstraction for all payment types (ACH, Wire, RTP, FedNow)
Handles transaction routing to appropriate payment infrastructure.
Supports both SQLAlchemy AsyncSession and synchronous Session callers.
"""

from datetime import date, datetime
from decimal import Decimal
from enum import Enum
import json
import logging
from typing import Any, Dict, Optional

import aiohttp
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models import (
    Account,
    ACHEntry,
    ACHFile,
    FedNowTransaction,
    RTPTransaction,
    Settlement,
    SettlementState as SettlementStateModel,
    Transaction,
    WireTransfer,
)

log = logging.getLogger(__name__)


class PaymentRail(str, Enum):
    """Payment rail types."""

    ACH = "ACH"
    WIRE = "Wire"
    RTP = "RTP"
    FEDNOW = "FedNow"
    INTERNAL = "Internal"


class SettlementStage(str, Enum):
    """Settlement workflow states."""

    INITIATED = "initiated"
    VALIDATED = "validated"
    BATCHED = "batched"
    SUBMITTED = "submitted"
    IN_TRANSIT = "in_transit"
    SETTLED = "settled"
    FAILED = "failed"
    RETURNED = "returned"


async def _exec(db: Any, stmt: Any) -> Any:
    if isinstance(db, AsyncSession):
        return await db.execute(stmt)
    return db.execute(stmt)


async def _flush(db: Any) -> None:
    if isinstance(db, AsyncSession):
        await db.flush()
    else:
        db.flush()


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


def _to_dec(val: Any) -> Decimal:
    return Decimal(str(val or 0)).quantize(Decimal("0.01"))


class PaymentRailService:
    """Main payment routing and settlement service."""

    @staticmethod
    async def determine_rail(amount: float, urgency: str = "normal") -> PaymentRail:
        if urgency in ("urgent", "immediate"):
            return PaymentRail.RTP if amount < 500000 else PaymentRail.WIRE
        return PaymentRail.WIRE if amount >= 500000 else PaymentRail.ACH

    @staticmethod
    async def _call_payrail(endpoint: str, method: str = "POST", data: Optional[dict] = None) -> dict:
        """Helper to communicate with external Payrail API when configured."""
        url = f"{settings.PAYRAIL_API_URL.rstrip('/')}/{endpoint.lstrip('/')}"
        headers = {
            "Authorization": f"Bearer {settings.PAYRAIL_API_KEY}",
            "Content-Type": "application/json",
        }
        try:
            async with aiohttp.ClientSession() as session:
                if method == "POST":
                    async with session.post(url, headers=headers, json=data, timeout=10) as resp:
                        if resp.status >= 400:
                            err_body = await resp.text()
                            return {"error": f"API error {resp.status}: {err_body}", "status": resp.status}
                        return await resp.json()
                async with session.get(url, headers=headers, timeout=10) as resp:
                    if resp.status >= 400:
                        err_body = await resp.text()
                        return {"error": f"API error {resp.status}: {err_body}", "status": resp.status}
                    return await resp.json()
        except Exception as e:
            return {"error": f"Connection failed: {str(e)}"}

    @staticmethod
    async def route_transaction(
        db: Any,
        transaction_id: int,
        rail: PaymentRail,
        receiving_bank: Optional[str] = None,
        receiving_routing: Optional[str] = None,
        receiving_account: Optional[str] = None,
    ) -> Dict:
        """Route transaction to the appropriate payment rail within caller's transaction."""
        try:
            tx_res = await _exec(db, select(Transaction).where(Transaction.id == transaction_id))
            transaction = tx_res.scalar_one_or_none()
            if not transaction:
                return {"success": False, "error": "Transaction not found"}

            amt_dec = _to_dec(transaction.amount)
            settlement = Settlement(
                transaction_id=transaction_id,
                rail_type=rail.value,
                amount=amt_dec,
                status="pending",
            )
            db.add(settlement)

            settlement_state = SettlementStateModel(
                transaction_id=transaction_id,
                current_state=SettlementStage.INITIATED.value,
            )
            db.add(settlement_state)
            await _flush(db)

            if rail == PaymentRail.ACH:
                result = await ACHService.prepare_transfer(
                    db, transaction_id, receiving_routing=receiving_routing, receiving_account=receiving_account
                )
            elif rail == PaymentRail.WIRE:
                result = await WireService.prepare_transfer(
                    db,
                    transaction_id,
                    receiving_bank or "External Bank",
                    receiving_routing or "",
                    receiving_account or "",
                )
            elif rail == PaymentRail.RTP:
                result = await RTPService.prepare_transfer(
                    db, transaction_id, receiving_routing=receiving_routing, receiving_account=receiving_account
                )
            elif rail == PaymentRail.FEDNOW:
                result = await FedNowService.prepare_transfer(
                    db, transaction_id, receiving_routing=receiving_routing, receiving_account=receiving_account
                )
            elif rail == PaymentRail.INTERNAL:
                result = await InternalTransferService.complete_transfer(db, transaction_id, auto_commit=False)
            else:
                return {"success": False, "error": f"Unsupported payment rail: {rail}"}

            if not result.get("success"):
                return result

            # Call external Payrail API only when PAYRAIL_API_KEY is a valid Payrail live/test key
            payrail_key = str(getattr(settings, "PAYRAIL_API_KEY", "") or "").strip()
            if rail in (PaymentRail.ACH, PaymentRail.WIRE, PaymentRail.RTP, PaymentRail.FEDNOW) and payrail_key.startswith(("sk_live_", "sk_test_")):
                accounts_res = await PaymentRailService._call_payrail("/console/accounts", method="GET")
                destination_account_id = "default_acc"
                if isinstance(accounts_res, list) and len(accounts_res) > 0:
                    destination_account_id = accounts_res[0].get("id") or "default_acc"
                    for acc in accounts_res:
                        if receiving_account and acc.get("account_number") == receiving_account:
                            destination_account_id = acc.get("id") or destination_account_id
                            break

                intent_body = {
                    "amount": int((amt_dec * 100)),
                    "currency": "USD",
                    "destination_account_id": destination_account_id,
                    "metadata": {
                        "order_id": f"tx_{transaction_id}",
                        "customer_email": transaction.user.email if getattr(transaction, "user", None) else "",
                        "rail_type": rail.value,
                        "receiving_bank": receiving_bank or "",
                        "receiving_routing": receiving_routing or "",
                        "receiving_account": receiving_account or "",
                    },
                }
                intent_res = await PaymentRailService._call_payrail("/v1/payment_intents", method="POST", data=intent_body)
                if "error" in intent_res or not intent_res.get("id"):
                    return {"success": False, "error": f"Payrail Intent creation failed: {intent_res.get('error')}"}

                confirm_res = await PaymentRailService._call_payrail(
                    f"/v1/payment_intents/{intent_res['id']}/confirm", method="POST", data={}
                )
                if "error" in confirm_res or confirm_res.get("status") != "succeeded":
                    return {"success": False, "error": f"Payrail confirmation failed: {confirm_res.get('error')}"}

                transaction.status = "completed"
                settlement.status = "settled"
                settlement_state.current_state = SettlementStage.SETTLED.value
            else:
                settlement_state.current_state = SettlementStage.SUBMITTED.value

            await _flush(db)
            log.info("Transaction %s routed via %s", transaction_id, rail.value)
            return {
                "success": True,
                "status": "completed" if transaction.status == "completed" else "pending",
            }
        except Exception as e:
            log.error("Error routing transaction %s: %s", transaction_id, str(e))
            return {"success": False, "error": str(e)}

    @staticmethod
    async def update_settlement_state(db: Any, transaction_id: int, new_state: str, metadata: Optional[Dict] = None) -> bool:
        try:
            res = await _exec(
                db, select(SettlementStateModel).where(SettlementStateModel.transaction_id == transaction_id)
            )
            state = res.scalar_one_or_none()
            if state:
                state.current_state = new_state
                await _flush(db)
                return True
            return False
        except Exception as e:
            log.error("Error updating settlement state: %s", str(e))
            return False


class ACHService:
    """ACH (Automated Clearing House) payment service."""

    STANDARD_SETTLEMENT_DAYS = 1

    @staticmethod
    async def prepare_transfer(
        db: Any,
        transaction_id: int,
        receiving_routing: Optional[str] = None,
        receiving_account: Optional[str] = None,
    ) -> Dict:
        tx_res = await _exec(db, select(Transaction).where(Transaction.id == transaction_id))
        transaction = tx_res.scalar_one_or_none()
        if not transaction:
            return {"success": False, "error": "Transaction not found"}

        routing = (receiving_routing or "").strip()
        if routing and (len(routing) != 9 or not routing.isdigit()):
            return {"success": False, "error": "Invalid ACH routing number (must be 9 digits)"}

        # Ensure an active pending ACH batch file exists for FK file_id
        file_res = await _exec(db, select(ACHFile).where(ACHFile.status == "pending").order_by(ACHFile.id.desc()))
        ach_file = file_res.scalars().first()
        if not ach_file:
            ach_file = ACHFile(
                file_name=f"ACH_{date.today().isoformat()}_PENDING.ach",
                status="pending",
            )
            db.add(ach_file)
            await _flush(db)

        acct_num = (receiving_account or "").strip()
        if not acct_num and getattr(transaction, "account", None):
            acct_num = transaction.account.account_number

        ach_entry = ACHEntry(
            file_id=ach_file.id,
            transaction_id=transaction_id,
            routing_number=routing or "000000000",
            account_number=acct_num or "000000000",
            amount=_to_dec(transaction.amount),
            status="pending",
        )
        db.add(ach_entry)
        await _flush(db)
        return {"success": True, "ach_entry_id": ach_entry.id}

    @staticmethod
    async def batch_transactions(db: Any, effective_date: date, auto_commit: bool = True) -> Dict:
        try:
            entries_result = await _exec(db, select(ACHEntry).where(ACHEntry.status == "pending"))
            entries = entries_result.scalars().all()
            if not entries:
                return {"success": True, "message": "No pending entries to batch", "entry_count": 0}

            file_ids = {e.file_id for e in entries}
            files_res = await _exec(db, select(ACHFile).where(ACHFile.id.in_(file_ids)))
            for f in files_res.scalars().all():
                f.status = "batched"
            for entry in entries:
                entry.status = "batched"

            if auto_commit:
                await _commit(db)
            else:
                await _flush(db)

            total_amount = sum((_to_dec(e.amount) for e in entries), Decimal("0.00"))
            return {
                "success": True,
                "effective_date": effective_date.isoformat(),
                "entry_count": len(entries),
                "file_count": len(file_ids),
                "total_amount": float(total_amount),
            }
        except Exception as e:
            await _rollback(db)
            log.error("Error batching ACH transactions: %s", str(e))
            return {"success": False, "error": str(e)}

    @staticmethod
    async def submit_to_fed(db: Any, file_id: int, auto_commit: bool = True) -> Dict:
        try:
            res = await _exec(db, select(ACHFile).where(ACHFile.id == file_id))
            ach_file = res.scalar_one_or_none()
            if not ach_file:
                return {"success": False, "error": "File not found"}
            ach_file.status = "transmitted"
            if auto_commit:
                await _commit(db)
            else:
                await _flush(db)
            return {"success": True, "status": "transmitted"}
        except Exception as e:
            log.error("Error submitting ACH to Fed: %s", str(e))
            return {"success": False, "error": str(e)}


class WireService:
    """Wire transfer service."""

    STANDARD_SETTLEMENT_HOURS = 4

    @staticmethod
    async def prepare_transfer(
        db: Any,
        transaction_id: int,
        receiving_bank: str,
        receiving_routing: str,
        receiving_account: str,
    ) -> Dict:
        tx_res = await _exec(db, select(Transaction).where(Transaction.id == transaction_id))
        transaction = tx_res.scalar_one_or_none()
        if not transaction:
            return {"success": False, "error": "Transaction not found"}

        routing = (receiving_routing or "").strip()
        if len(routing) != 9 or not routing.isdigit():
            return {"success": False, "error": "Invalid wire routing number (must be 9 digits)"}

        wire = WireTransfer(
            transaction_id=transaction_id,
            receiving_bank=receiving_bank or "External Bank",
            receiving_routing=routing,
            receiving_account=(receiving_account or "").strip() or "000000000",
            amount=_to_dec(transaction.amount),
            fee=Decimal("25.00"),
            status="pending",
            reference_number=transaction.reference_number,
        )
        db.add(wire)
        await _flush(db)
        return {"success": True, "wire_id": wire.id}

    @staticmethod
    async def submit_to_fedwire(db: Any, wire_id: int, auto_commit: bool = True) -> Dict:
        try:
            res = await _exec(db, select(WireTransfer).where(WireTransfer.id == wire_id))
            wire = res.scalar_one_or_none()
            if not wire:
                return {"success": False, "error": "Wire not found"}
            wire.reference_number = wire.reference_number or f"FW{datetime.utcnow().strftime('%Y%m%d%H%M%S')}{wire_id}"
            wire.status = "transmitted"
            if auto_commit:
                await _commit(db)
            else:
                await _flush(db)
            return {"success": True, "fedwire_reference": wire.reference_number}
        except Exception as e:
            log.error("Error submitting wire to Fedwire: %s", str(e))
            return {"success": False, "error": str(e)}


class RTPService:
    """Real-Time Payments service."""

    STANDARD_SETTLEMENT_HOURS = 2

    @staticmethod
    async def prepare_transfer(
        db: Any,
        transaction_id: int,
        receiving_routing: Optional[str] = None,
        receiving_account: Optional[str] = None,
    ) -> Dict:
        tx_res = await _exec(db, select(Transaction).where(Transaction.id == transaction_id))
        transaction = tx_res.scalar_one_or_none()
        if not transaction:
            return {"success": False, "error": "Transaction not found"}

        routing = (receiving_routing or "").strip()
        if routing and (len(routing) != 9 or not routing.isdigit()):
            return {"success": False, "error": "Invalid RTP routing number (must be 9 digits)"}

        rtp = RTPTransaction(
            transaction_id=transaction_id,
            routing_number=routing or "000000000",
            account_number=(receiving_account or "").strip() or "000000000",
            amount=_to_dec(transaction.amount),
            status="pending",
        )
        db.add(rtp)
        await _flush(db)
        return {"success": True, "rtp_id": rtp.id}


class FedNowService:
    """Federal Reserve FedNow instant payment service."""

    STANDARD_SETTLEMENT_SECONDS = 30

    @staticmethod
    async def prepare_transfer(
        db: Any,
        transaction_id: int,
        receiving_routing: Optional[str] = None,
        receiving_account: Optional[str] = None,
    ) -> Dict:
        tx_res = await _exec(db, select(Transaction).where(Transaction.id == transaction_id))
        transaction = tx_res.scalar_one_or_none()
        if not transaction:
            return {"success": False, "error": "Transaction not found"}

        routing = (receiving_routing or "").strip()
        if routing and (len(routing) != 9 or not routing.isdigit()):
            return {"success": False, "error": "Invalid FedNow routing number (must be 9 digits)"}

        fednow = FedNowTransaction(
            transaction_id=transaction_id,
            routing_number=routing or "000000000",
            account_number=(receiving_account or "").strip() or "000000000",
            amount=_to_dec(transaction.amount),
            status="pending",
        )
        db.add(fednow)
        await _flush(db)
        return {"success": True, "fednow_id": fednow.id}


class InternalTransferService:
    """Internal transfer service (within same bank)."""

    @staticmethod
    async def complete_transfer(db: Any, transaction_id: int, auto_commit: bool = True) -> Dict:
        try:
            tx_res = await _exec(db, select(Transaction).where(Transaction.id == transaction_id))
            transaction = tx_res.scalar_one_or_none()
            if not transaction:
                return {"success": False, "error": "Transaction not found"}

            amt_dec = _to_dec(transaction.amount)
            if getattr(transaction, "account", None):
                transaction.account.balance = (_to_dec(transaction.account.balance) - amt_dec).quantize(Decimal("0.01"))

            recipient_user_id = getattr(transaction, "recipient_user_id", None)
            if recipient_user_id:
                rec_res = await _exec(db, select(Account).where(Account.owner_id == recipient_user_id))
                recipient_account = rec_res.scalar_one_or_none()
                if recipient_account:
                    recipient_account.balance = (_to_dec(recipient_account.balance) + amt_dec).quantize(Decimal("0.01"))

            set_res = await _exec(db, select(Settlement).where(Settlement.transaction_id == transaction_id))
            settlement = set_res.scalar_one_or_none()
            if settlement:
                settlement.status = "settled"

            transaction.status = "completed"
            if auto_commit:
                await _commit(db)
            else:
                await _flush(db)
            return {"success": True, "status": "settled"}
        except Exception as e:
            if auto_commit:
                await _rollback(db)
            log.error("Error completing internal transfer: %s", str(e))
            return {"success": False, "error": str(e)}
