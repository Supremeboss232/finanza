from typing import List, Dict, Set, Optional
from fastapi import WebSocket
import asyncio
import json


class WebSocketManager:
    """
    Privacy-scoped WebSocket Manager with user, device, and admin-role channels.
    Never leaks customer financial events across other customers' connections.
    """

    def __init__(self):
        self.active_connections: List[WebSocket] = []
        self.user_connections: Dict[int, List[WebSocket]] = {}
        self.device_connections: Dict[str, List[WebSocket]] = {}
        self.admin_connections: Set[WebSocket] = set()
        self.subscriptions: Dict[WebSocket, Set[str]] = {}
        self.lock = asyncio.Lock()

    async def connect(
        self,
        websocket: WebSocket,
        user_id: Optional[int] = None,
        device_id: Optional[str] = None,
        is_admin: bool = False,
    ):
        await websocket.accept()
        async with self.lock:
            self.active_connections.append(websocket)
            self.subscriptions[websocket] = set()

            if is_admin:
                self.admin_connections.add(websocket)
                self.subscriptions[websocket].add("admins")

            if user_id is not None:
                self.user_connections.setdefault(user_id, []).append(websocket)
                self.subscriptions[websocket].add(f"user:{user_id}")

            if device_id:
                self.device_connections.setdefault(device_id, []).append(websocket)
                self.subscriptions[websocket].add(f"device:{device_id}")

    async def disconnect(self, websocket: WebSocket):
        async with self.lock:
            if websocket in self.active_connections:
                self.active_connections.remove(websocket)
            self.admin_connections.discard(websocket)

            for user_id, conns in list(self.user_connections.items()):
                if websocket in conns:
                    conns.remove(websocket)
                    if not conns:
                        del self.user_connections[user_id]

            for device_id, conns in list(self.device_connections.items()):
                if websocket in conns:
                    conns.remove(websocket)
                    if not conns:
                        del self.device_connections[device_id]

            self.subscriptions.pop(websocket, None)

    async def subscribe(self, websocket: WebSocket, channel: str):
        async with self.lock:
            if websocket in self.subscriptions:
                self.subscriptions[websocket].add(channel)

    async def broadcast_to_admins(self, message: str):
        async with self.lock:
            targets = list(self.admin_connections)
        for conn in targets:
            try:
                await conn.send_text(message)
            except Exception:
                await self.disconnect(conn)

    async def broadcast(self, message: str):
        """
        Route event payloads to targeted users (plus connected admins),
        or admins-only when no user target is present in the payload.
        """
        target_user_ids: Set[int] = set()
        try:
            payload = json.loads(message)
            if isinstance(payload, dict):
                nested = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                for scope in (payload, nested):
                    for key in ("user_id", "sender_id", "recipient_id"):
                        val = scope.get(key)
                        if isinstance(val, int):
                            target_user_ids.add(val)
                ev = str(payload.get("event") or payload.get("type") or "")
                if ev.startswith("user:") and isinstance(payload.get("id"), int):
                    target_user_ids.add(payload["id"])
        except Exception:
            payload = None

        async with self.lock:
            targets: List[WebSocket] = []
            seen: Set[int] = set()
            for conn in self.admin_connections:
                if id(conn) not in seen:
                    seen.add(id(conn))
                    targets.append(conn)
            for uid in target_user_ids:
                for conn in self.user_connections.get(uid, []):
                    if id(conn) not in seen:
                        seen.add(id(conn))
                        targets.append(conn)

        for conn in targets:
            try:
                await conn.send_text(message)
            except Exception:
                await self.disconnect(conn)

    async def broadcast_to_channel(self, channel: str, message: str):
        async with self.lock:
            subscribers = [ws for ws, subs in self.subscriptions.items() if channel in subs]
        for ws in subscribers:
            try:
                await ws.send_text(message)
            except Exception:
                await self.disconnect(ws)

    async def send_to_user(self, user_id: int, message: str):
        async with self.lock:
            conns = list(self.user_connections.get(user_id, []))
        for conn in conns:
            try:
                await conn.send_text(message)
            except Exception:
                await self.disconnect(conn)

    async def send_to_users(self, user_ids: List[int], message: str):
        for user_id in user_ids:
            await self.send_to_user(user_id, message)

    async def send_to_device(self, device_id: str, message: str):
        async with self.lock:
            conns = list(self.device_connections.get(device_id, []))
        for conn in conns:
            try:
                await conn.send_text(message)
            except Exception:
                await self.disconnect(conn)

    async def send_json(self, message: Dict, channel: Optional[str] = None, user_id: Optional[int] = None, device_id: Optional[str] = None):
        json_str = json.dumps(message)
        if channel:
            await self.broadcast_to_channel(channel, json_str)
        elif user_id:
            await self.send_to_user(user_id, json_str)
        elif device_id:
            await self.send_to_device(device_id, json_str)
        else:
            await self.broadcast(json_str)

    def get_connection_count(self) -> int:
        return len(self.active_connections)

    def get_user_connection_count(self, user_id: int) -> int:
        return len(self.user_connections.get(user_id, []))

    def get_status(self) -> Dict:
        return {
            "total_connections": len(self.active_connections),
            "users": len(self.user_connections),
            "admins": len(self.admin_connections),
            "devices": len(self.device_connections),
            "channels": sum(len(subs) for subs in self.subscriptions.values()),
        }


manager = WebSocketManager()
