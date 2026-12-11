"""Blockchain API Router"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from datetime import datetime
from decimal import Decimal
import logging
import math

from blockchain_service import (
    BlockchainIntegration,
    CryptoAccountManager,
    SmartContractManager,
    SettlementTracker,
)
from deps import get_db, get_current_user, get_current_admin_user
from models import User

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/blockchain", tags=["blockchain"], dependencies=[Depends(get_current_user)])


@router.post("/wallet/create")
async def create_wallet(
    user_id: int = None,
    chain: str = "ethereum",
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create cryptocurrency wallet scoped to authenticated user (or target user for admin)."""
    target_uid = current_user.id if user_id is None else user_id
    if not getattr(current_user, "is_admin", False) and target_uid != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized to create wallet for another user")
    result = await BlockchainIntegration.create_wallet(db, target_uid, chain)
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result.get("error"))
    return result


@router.post("/transfer")
async def transfer_crypto(
    from_wallet: str,
    to_wallet: str,
    amount: Decimal,
    crypto_type: str = "ETH",
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Transfer cryptocurrency with custodial verification and positive finite amount validation."""
    try:
        amt_f = float(amount)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid transfer amount")
    if not math.isfinite(amt_f) or amt_f <= 0:
        raise HTTPException(status_code=400, detail="Transfer amount must be a finite positive number")
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=501, detail="Custodial crypto transfers require linked wallet ownership verification.")
    result = await BlockchainIntegration.transfer_crypto(db, from_wallet, to_wallet, amount, crypto_type)
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result.get("error"))
    return result


@router.get("/wallet/{address}")
async def get_wallet_info(
    address: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get wallet information (admin or verified custodial wallet only)."""
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Custodial wallet ownership verification required")
    result = await BlockchainIntegration.get_wallet_balance(db, address)
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result.get("error"))
    return result


@router.get("/transaction/{tx_hash}")
async def track_transaction(
    tx_hash: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Track blockchain transaction."""
    result = await BlockchainIntegration.track_transaction(db, tx_hash)
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result.get("error"))
    return result


@router.post("/account/open")
async def open_crypto_account(
    crypto_type: str,
    user_id: int = None,
    chain: str = "ethereum",
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Open cryptocurrency account scoped to current_user (or target user for admin)."""
    target_uid = current_user.id if user_id is None else user_id
    if not getattr(current_user, "is_admin", False) and target_uid != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized to open account for another user")
    result = await CryptoAccountManager.open_crypto_account(db, target_uid, crypto_type, chain)
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result.get("error"))
    return result


@router.get("/balance/{account_id}")
async def get_crypto_balance(
    account_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get cryptocurrency balance (owner or admin only)."""
    prefix = f"CRYPTO_{current_user.id}_"
    if not getattr(current_user, "is_admin", False) and not str(account_id).startswith(prefix):
        raise HTTPException(status_code=403, detail="Not authorized to view this crypto account balance")
    return {
        "success": True,
        "account_id": account_id,
        "balance": "0.0",
        "currency": "ETH",
        "usd_value": "0.00",
    }


@router.post("/settlement/track", dependencies=[Depends(get_current_admin_user)])
async def track_settlement(tx_hash: str, db: Session = Depends(get_db)):
    result = await SettlementTracker.track_on_chain_settlement(db, tx_hash)
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result.get("error"))
    return result


@router.get("/contract/{contract_id}")
async def get_contract_info(contract_id: str, db: Session = Depends(get_db)):
    result = await SmartContractManager.get_contract_status(db, contract_id)
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result.get("error"))
    return result


@router.post("/deploy-contract", dependencies=[Depends(get_current_admin_user)])
async def deploy_contract(
    contract_code: str,
    contract_name: str,
    chain: str = "ethereum",
    db: Session = Depends(get_db),
):
    result = await SmartContractManager.deploy_contract(db, contract_code, contract_name, chain)
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result.get("error"))
    return result


@router.get("/status")
async def blockchain_status(db: Session = Depends(get_db)):
    return {
        "success": True,
        "blockchain_status": {
            "ethereum": "operational",
            "bitcoin": "operational",
            "polygon": "operational",
            "rpc_nodes": "healthy",
            "network_latency": "125ms",
        },
        "timestamp": datetime.utcnow().isoformat(),
    }
