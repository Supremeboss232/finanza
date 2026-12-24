"""
Real-Time API Router - Phase 3C
Endpoints for WebSocket connections and streaming updates
"""

from datetime import datetime
import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket
from sqlalchemy.orm import Session

import auth_utils
import crud
from database import SessionLocal
from deps import get_current_admin_user, get_current_user, get_db, is_token_blacklisted
from models import User
from realtime_service import (
    RealtimeConnectionStatus,
    StreamingRates,
    SubscriptionType,
    WebSocketManager,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/realtime", tags=["realtime"], dependencies=[Depends(get_current_user)])


async def _authenticate_websocket(websocket: WebSocket) -> Optional[User]:
    """Validate JWT from Authorization header, ?token= query param, or cookie."""
    token = None
    auth_hdr = websocket.headers.get("authorization", "")
    if auth_hdr.lower().startswith("bearer "):
        token = auth_hdr[7:].strip()
    if not token:
        token = websocket.query_params.get("token")
    if not token:
        cookie_hdr = websocket.headers.get("cookie", "")
        for part in cookie_hdr.split(";"):
            k, _, v = part.strip().partition("=")
            if k in ("access_token", "token") and v:
                token = v.strip().strip('"').strip("'")
                break
    if not token:
        return None
    email = auth_utils.decode_access_token(token)
    if not email:
        return None
    async with SessionLocal() as session:
        if await is_token_blacklisted(token, session):
            return None
        user = await crud.get_user_by_email(session, email=email)
        if not user or not getattr(user, "is_active", True):
            return None
        return user


def _can_use_client_id(user: User, client_id: str) -> bool:
    if getattr(user, "is_admin", False):
        return True
    return client_id in (str(user.id), f"user:{user.id}")


@router.websocket("/ws/{client_id}")
async def websocket_endpoint(
    websocket: WebSocket,
    client_id: str,
    db: Session = Depends(get_db),
):
    """Authenticated WebSocket endpoint for real-time updates."""
    user = await _authenticate_websocket(websocket)
    if not user or not _can_use_client_id(user, client_id):
        await websocket.close(code=1008)
        return

    subscriptions = [
        SubscriptionType.EXCHANGE_RATES.value,
        SubscriptionType.TRANSFER_STATUS.value,
    ]
    try:
        await websocket.accept()
        result = await WebSocketManager.connect_client(db, client_id, subscriptions)
        if result["success"]:
            await websocket.send_json(result["data"])

        try:
            while True:
                data = await websocket.receive_text()
                message = json.loads(data)
                if message.get("type") == "ping":
                    await websocket.send_json({"type": "pong", "timestamp": datetime.utcnow().isoformat()})
                elif message.get("type") == "subscribe":
                    subscription = message.get("subscription")
                    log.info("Client %s subscribed to %s", client_id, subscription)
                elif message.get("type") == "unsubscribe":
                    subscription = message.get("subscription")
                    log.info("Client %s unsubscribed from %s", client_id, subscription)
        except Exception as e:
            log.error("WebSocket error for client %s: %s", client_id, e)
        finally:
            await WebSocketManager.disconnect_client(db, client_id, subscriptions)
    except Exception as e:
        log.error("Error in websocket endpoint: %s", e)
        raise


@router.post("/subscribe/rates", summary="Subscribe to Exchange Rates")
async def subscribe_to_rates(
    client_id: str = Query(..., description="Client identifier"),
    currency_pairs: str = Query(..., description="Comma-separated currency pairs (e.g., USD/EUR,GBP/USD)"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Subscribe to real-time exchange rate updates."""
    if not _can_use_client_id(current_user, client_id):
        raise HTTPException(status_code=403, detail="Not authorized for this client_id")
    try:
        pairs = [p.strip() for p in currency_pairs.split(",")]
        result = await StreamingRates.subscribe_to_rates(db, client_id, pairs)
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result.get("error"))
        return result["data"]
    except HTTPException:
        raise
    except Exception as e:
        log.error("Error subscribing to rates: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/rates/{from_currency}/{to_currency}/stream", summary="Stream Exchange Rates")
async def stream_exchange_rates(
    from_currency: str,
    to_currency: str,
    db: Session = Depends(get_db),
):
    """Get stream of exchange rate updates for a currency pair."""
    try:
        result = await StreamingRates.stream_rate_updates(db, from_currency, to_currency)
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result.get("error"))
        return result["data"]
    except HTTPException:
        raise
    except Exception as e:
        log.error("Error streaming rates: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/status", summary="Get Real-Time Connection Status")
async def get_realtime_status(
    current_admin: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
):
    """Get current real-time connection status (admin only)."""
    try:
        result = await RealtimeConnectionStatus.get_connection_status(db)
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result.get("error"))
        return result["data"]
    except HTTPException:
        raise
    except Exception as e:
        log.error("Error getting realtime status: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/unsubscribe/rates", summary="Unsubscribe from Exchange Rates")
async def unsubscribe_from_rates(
    client_id: str = Query(..., description="Client identifier"),
    currency_pairs: Optional[str] = Query(None, description="Comma-separated currency pairs (optional)"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Unsubscribe from exchange rate updates."""
    if not _can_use_client_id(current_user, client_id):
        raise HTTPException(status_code=403, detail="Not authorized for this client_id")
    try:
        pairs = [p.strip() for p in currency_pairs.split(",")] if currency_pairs else None
        result = await StreamingRates.unsubscribe_from_rates(db, client_id, pairs)
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result.get("error"))
        return result["data"]
    except HTTPException:
        raise
    except Exception as e:
        log.error("Error unsubscribing from rates: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
