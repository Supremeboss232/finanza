from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from ws_manager import manager
import auth_utils
from config import settings
from database import SessionLocal
import crud
from http import cookies as http_cookies
import json

realtime_router = APIRouter()


async def _resolve_user_from_websocket(websocket: WebSocket):
    """Attempt to resolve an authenticated, active, non-revoked user from WS headers, cookies, or query param."""
    token = None
    auth_hdr = websocket.headers.get("authorization", "")
    if auth_hdr.startswith("Bearer "):
        token = auth_hdr[7:].strip()
    if not token:
        token = websocket.query_params.get("token")
    if not token:
        cookie_header = websocket.headers.get("cookie", "")
        if cookie_header:
            c = http_cookies.SimpleCookie()
            try:
                c.load(cookie_header)
                m = c.get("access_token")
                if m:
                    token = m.value
            except Exception:
                token = None
    if not token:
        return None
    payload = auth_utils.decode_access_token_full(token)
    if not payload or payload.get("scope") == "mfa_pending" or not payload.get("sub"):
        return None
    if await auth_utils.is_token_revoked(token):
        return None
    try:
        async with SessionLocal() as db:
            user = await crud.get_user_by_email(db, email=payload["sub"])
            if not user or not user.is_active or getattr(user, "is_suspended", False) or getattr(user, "is_frozen", False):
                return None
            return user
    except Exception:
        return None


@realtime_router.websocket("/ws/users")
async def users_ws(websocket: WebSocket):
    user = await _resolve_user_from_websocket(websocket)
    if not user:
        await websocket.close(code=1008)
        return
    is_admin = bool(getattr(user, "is_admin", False) or user.email == settings.ADMIN_EMAIL)
    await manager.connect(websocket, user_id=user.id, is_admin=is_admin)
    try:
        await websocket.send_text(json.dumps({"event": "connected", "user_id": user.id}))
        while True:
            data = await websocket.receive_text()
            await websocket.send_text(f"ack:{data}")
    except WebSocketDisconnect:
        await manager.disconnect(websocket)
    except Exception:
        await manager.disconnect(websocket)
