"""Recipients management API routes backed by UserSettings.preferences."""

import json
from datetime import datetime
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db as get_session
from deps import get_current_user
from models import User, UserSettings

router = APIRouter(
    prefix="/api/recipients",
    tags=["recipients"],
    dependencies=[Depends(get_current_user)],
)


async def _load_prefs(session: AsyncSession, user_id: int) -> tuple[UserSettings, Dict[str, Any], List[Dict[str, Any]]]:
    res = await session.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    us = res.scalar_one_or_none()
    if not us:
        us = UserSettings(user_id=user_id, preferences=json.dumps({"saved_recipients": []}))
        session.add(us)
        await session.flush()
    try:
        prefs = json.loads(us.preferences) if us.preferences else {}
    except Exception:
        prefs = {}
    if not isinstance(prefs, dict):
        prefs = {}
    recs = prefs.get("saved_recipients")
    if not isinstance(recs, list):
        recs = []
    return us, prefs, recs


async def _save_prefs(session: AsyncSession, us: UserSettings, prefs: Dict[str, Any], recs: List[Dict[str, Any]]) -> None:
    prefs["saved_recipients"] = recs
    us.preferences = json.dumps(prefs)
    us.updated_at = datetime.utcnow()
    session.add(us)
    await session.commit()


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_recipient(
    recipient_data: dict,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    name = (recipient_data.get("name") or "").strip()
    account_number = (recipient_data.get("account_number") or "").strip()
    routing_number = (recipient_data.get("routing_number") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Recipient name is required")
    if not account_number or len(account_number) < 4:
        raise HTTPException(status_code=400, detail="Valid account number is required")
    if not routing_number:
        raise HTTPException(status_code=400, detail="Routing number is required")

    us, prefs, recs = await _load_prefs(session, current_user.id)
    existing_ids = [int(r["id"]) for r in recs if isinstance(r, dict) and str(r.get("id", "")).isdigit()]
    next_id = (max(existing_ids) + 1) if existing_ids else 1
    item = {
        "id": next_id,
        "name": name,
        "account_type": (recipient_data.get("account_type") or "checking").strip().lower(),
        "account_number": account_number,
        "masked_account": f"****{account_number[-4:]}",
        "routing_number": routing_number,
        "bank_name": (recipient_data.get("bank_name") or "").strip(),
        "is_favorite": bool(recipient_data.get("is_favorite", False)),
        "transfer_count": 0,
        "created_at": datetime.utcnow().isoformat(),
    }
    recs.append(item)
    await _save_prefs(session, us, prefs, recs)
    return {**item, "account_number": item["masked_account"], "message": "Recipient added successfully"}


@router.get("/search")
async def search_recipients(
    query: str = "",
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    _, _, recs = await _load_prefs(session, current_user.id)
    q = (query or "").strip().lower()
    return [
        {**r, "account_number": r.get("masked_account") or r.get("account_number")}
        for r in recs
        if isinstance(r, dict) and (not q or q in r.get("name", "").lower() or q in r.get("bank_name", "").lower())
    ]


@router.get("/{recipient_id}")
async def get_recipient(
    recipient_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    _, _, recs = await _load_prefs(session, current_user.id)
    for r in recs:
        if isinstance(r, dict) and str(r.get("id")) == str(recipient_id):
            return {**r, "account_number": r.get("masked_account") or r.get("account_number")}
    raise HTTPException(status_code=404, detail="Recipient not found")


@router.put("/{recipient_id}", status_code=status.HTTP_200_OK)
async def update_recipient(
    recipient_id: int,
    recipient_data: dict,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    us, prefs, recs = await _load_prefs(session, current_user.id)
    target = next((r for r in recs if isinstance(r, dict) and str(r.get("id")) == str(recipient_id)), None)
    if not target:
        raise HTTPException(status_code=404, detail="Recipient not found")
    for field in ("name", "account_type", "routing_number", "bank_name"):
        if field in recipient_data and recipient_data[field] is not None:
            target[field] = str(recipient_data[field]).strip()
    if recipient_data.get("account_number"):
        acct = str(recipient_data["account_number"]).strip()
        target["account_number"] = acct
        target["masked_account"] = f"****{acct[-4:]}"
    target["updated_at"] = datetime.utcnow().isoformat()
    await _save_prefs(session, us, prefs, recs)
    return {"id": recipient_id, "message": "Recipient updated successfully", "timestamp": target["updated_at"]}


@router.delete("/{recipient_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_recipient(
    recipient_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    us, prefs, recs = await _load_prefs(session, current_user.id)
    new_recs = [r for r in recs if not (isinstance(r, dict) and str(r.get("id")) == str(recipient_id))]
    if len(new_recs) == len(recs):
        raise HTTPException(status_code=404, detail="Recipient not found")
    await _save_prefs(session, us, prefs, new_recs)
    return None


@router.post("/{recipient_id}/favorite", status_code=status.HTTP_200_OK)
async def toggle_favorite(
    recipient_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    us, prefs, recs = await _load_prefs(session, current_user.id)
    for r in recs:
        if isinstance(r, dict) and str(r.get("id")) == str(recipient_id):
            r["is_favorite"] = True
            await _save_prefs(session, us, prefs, recs)
            return {"id": recipient_id, "is_favorite": True, "message": "Recipient marked as favorite"}
    raise HTTPException(status_code=404, detail="Recipient not found")


@router.post("/{recipient_id}/remove-favorite", status_code=status.HTTP_200_OK)
async def remove_favorite(
    recipient_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    us, prefs, recs = await _load_prefs(session, current_user.id)
    for r in recs:
        if isinstance(r, dict) and str(r.get("id")) == str(recipient_id):
            r["is_favorite"] = False
            await _save_prefs(session, us, prefs, recs)
            return {"id": recipient_id, "is_favorite": False, "message": "Recipient removed from favorites"}
    raise HTTPException(status_code=404, detail="Recipient not found")
