"""Bank Network Connection API backed by SystemSetting (strict admin auth + SSRF check)."""

import io
import logging
import secrets
import time
from typing import Any, Dict

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import StreamingResponse

from admin_settings_service import AdminSettingsService
from deps import SessionDep, get_current_admin_user
from models import User
from security_validators import is_safe_outbound_url

log = logging.getLogger(__name__)
router = APIRouter(
    prefix="/api/admin/bank-connect",
    tags=["bank-connect"],
    dependencies=[Depends(get_current_admin_user)],
)
BANK_CONNECT_SETTING_KEY = "bank_connect:config"


async def _load_bc_state(db: SessionDep) -> Dict[str, Any]:
    state = await AdminSettingsService.get_json_setting(db, BANK_CONNECT_SETTING_KEY, default={})
    if not isinstance(state, dict):
        state = {}
    state.setdefault("institution", {})
    state.setdefault("webhook", {})
    state.setdefault("keys", {})
    return state


async def _save_bc_state(db: SessionDep, state: Dict[str, Any], admin_id: int) -> None:
    await AdminSettingsService.set_json_setting(db, BANK_CONNECT_SETTING_KEY, state, is_secret=True, updated_by=admin_id, commit=True)


async def _get_or_generate_keypair(db: SessionDep, state: Dict[str, Any], admin_id: int) -> tuple[str, str]:
    keys = state.get("keys") or {}
    if keys.get("private_pem") and keys.get("public_pem"):
        return keys["private_pem"], keys["public_pem"]
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=4096)
        private_pem = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
        public_pem = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()
    except ImportError:
        raise HTTPException(status_code=503, detail="cryptography package is required to generate RSA-4096 keys")
    state["keys"] = {"private_pem": private_pem, "public_pem": public_pem}
    await _save_bc_state(db, state, admin_id)
    return private_pem, public_pem


@router.get("/status")
async def get_status(db: SessionDep, admin: User = Depends(get_current_admin_user)):
    state = await _load_bc_state(db)
    inst = state.get("institution") or {}
    wh = state.get("webhook") or {}
    keys = state.get("keys") or {}
    return {
        "success": True,
        "institution_configured": bool(inst.get("bic")),
        "webhook_configured": bool(wh.get("endpoint_url")),
        "keys_generated": bool(keys.get("public_pem")),
        "institution": inst,
        "webhook_url": wh.get("endpoint_url", ""),
    }


@router.get("/institution")
async def get_institution(db: SessionDep, admin: User = Depends(get_current_admin_user)):
    state = await _load_bc_state(db)
    return {"success": True, "institution": state.get("institution") or {}}


@router.post("/institution")
async def save_institution(db: SessionDep, data: dict = Body(...), admin: User = Depends(get_current_admin_user)):
    bic = (data.get("bic") or "").strip().upper()
    if len(bic) < 8 or len(bic) > 11:
        raise HTTPException(status_code=422, detail="BIC/SWIFT code must be 8 or 11 characters")
    state = await _load_bc_state(db)
    state["institution"] = {
        "legal_name": (data.get("legal_name") or "").strip(),
        "bic": bic,
        "routing_number": (data.get("routing_number") or "").strip(),
        "iban_prefix": (data.get("iban_prefix") or "").strip(),
        "country_code": (data.get("country_code") or "US").strip().upper(),
        "clearing_houses": data.get("clearing_houses", []),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    await _save_bc_state(db, state, admin.id)
    return {"success": True, "message": "Institution profile saved", "institution": state["institution"]}


@router.get("/webhook")
async def get_webhook(db: SessionDep, admin: User = Depends(get_current_admin_user)):
    state = await _load_bc_state(db)
    safe = dict(state.get("webhook") or {})
    if safe.get("bearer_token"):
        token = safe["bearer_token"]
        safe["bearer_token"] = (token[:6] + "••••••••" + token[-4:]) if len(token) > 10 else "••••••••"
    return {"success": True, "webhook": safe}


@router.post("/webhook")
async def save_webhook(db: SessionDep, data: dict = Body(...), admin: User = Depends(get_current_admin_user)):
    url = (data.get("endpoint_url") or "").strip()
    ok_url, url_err = is_safe_outbound_url(url)
    if not ok_url:
        raise HTTPException(status_code=422, detail=f"Unsafe or invalid endpoint_url: {url_err}")
    token = (data.get("bearer_token") or "").strip()
    if not token:
        raise HTTPException(status_code=422, detail="bearer_token is required")
    state = await _load_bc_state(db)
    state["webhook"] = {
        "endpoint_url": url,
        "bearer_token": token,
        "events": data.get("events", ["payment.received", "payment.sent", "settlement.complete"]),
        "timeout_seconds": data.get("timeout_seconds", 10),
        "retry_attempts": data.get("retry_attempts", 3),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    await _save_bc_state(db, state, admin.id)
    return {
        "success": True,
        "message": "Webhook configuration saved",
        "webhook": {"endpoint_url": url, "events": state["webhook"]["events"], "updated_at": state["webhook"]["updated_at"]},
    }


@router.post("/test-connection")
async def test_connection(db: SessionDep, data: dict = Body(default={}), admin: User = Depends(get_current_admin_user)):
    import httpx
    state = await _load_bc_state(db)
    wh = state.get("webhook") or {}
    inst = state.get("institution") or {}
    url = (data.get("endpoint_url") or wh.get("endpoint_url") or "").strip()
    token = data.get("bearer_token") or wh.get("bearer_token") or ""
    if not url:
        return {"success": False, "reachable": False, "latency_ms": 0, "status_code": None, "error": "no_url_configured", "message": "No endpoint URL saved yet."}
    ok_url, url_err = is_safe_outbound_url(url)
    if not ok_url:
        return {"success": False, "reachable": False, "latency_ms": 0.0, "status_code": None, "error": url_err, "message": url_err}
    payload = {"event": "ping", "from_bic": inst.get("bic", "FNZABANK"), "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}", "X-Finanza-Event": "ping", "User-Agent": "FinanzaBank-Gateway/1.0"}
    start = time.perf_counter()
    status_code = None
    error_msg = None
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            resp = await client.post(url, json=payload, headers=headers)
            status_code = resp.status_code
    except httpx.HTTPStatusError as e:
        status_code = e.response.status_code
    except Exception as e:
        error_msg = str(e)
    finally:
        elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
    if error_msg or (status_code is not None and status_code >= 500):
        return {"success": False, "reachable": False, "latency_ms": elapsed_ms, "status_code": status_code, "error": error_msg or f"HTTP {status_code}", "message": f"Connection failed: {error_msg or f'HTTP {status_code}'}"}
    quality = "excellent" if elapsed_ms < 100 else ("good" if elapsed_ms < 400 else ("slow" if elapsed_ms < 1000 else "poor"))
    return {"success": True, "reachable": True, "latency_ms": elapsed_ms, "status_code": status_code, "quality": quality, "message": f"Endpoint reachable — {elapsed_ms} ms ({quality})"}


@router.get("/private-key")
async def download_private_key(db: SessionDep, admin: User = Depends(get_current_admin_user)):
    state = await _load_bc_state(db)
    private_pem, _ = await _get_or_generate_keypair(db, state, admin.id)
    bic = (state.get("institution") or {}).get("bic", "BANK")
    return StreamingResponse(
        io.BytesIO(private_pem.encode()),
        media_type="application/x-pem-file",
        headers={"Content-Disposition": f'attachment; filename="finanza_{bic.lower()}_private.pem"'},
    )


@router.get("/public-key")
async def get_public_key(db: SessionDep, admin: User = Depends(get_current_admin_user)):
    state = await _load_bc_state(db)
    _, public_pem = await _get_or_generate_keypair(db, state, admin.id)
    return {"success": True, "bic": (state.get("institution") or {}).get("bic", "FNZABANK"), "public_key_pem": public_pem, "algorithm": "RSA-4096"}


@router.post("/generate-token")
async def generate_token(admin: User = Depends(get_current_admin_user)):
    return {"success": True, "token": "fnz_" + secrets.token_urlsafe(48), "note": "Copy this token now — it will not be shown again."}


@router.delete("/reset")
async def reset_state(db: SessionDep, admin: User = Depends(get_current_admin_user)):
    await _save_bc_state(db, {"institution": {}, "webhook": {}, "keys": {}}, admin.id)
    return {"success": True, "message": "Bank connect state cleared"}
