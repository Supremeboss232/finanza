"""Support Ticket & Customer Complaint API endpoints (public + user + admin)."""

import asyncio
from datetime import datetime
import hashlib
import hmac
import html as html_lib
import json
import logging
import re
import secrets
from typing import List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from sqlalchemy import select

from audit_service import AuditService
from crud import (
    create_support_ticket,
    get_all_support_tickets,
    get_support_ticket,
    get_user_support_tickets,
    update_support_ticket,
)
from deps import SessionDep, get_current_admin_user, get_current_user, get_optional_current_user
from email_utils import send_email
from models import Notification as DBNotification, SupportTicket as DBSupportTicket, User
from rbac import require_permission
from schemas import SupportTicket, SupportTicketCreate
from ws_manager import manager as ws_manager

log = logging.getLogger(__name__)

ALLOWED_CATEGORIES = frozenset({
    "general",
    "complaint",
    "transaction_dispute",
    "fraud_security",
    "wire_transfers",
    "cards",
    "kyc_compliance",
    "account_access",
})
ALLOWED_PRIORITIES = frozenset({"low", "normal", "high", "urgent"})
ALLOWED_STATUSES = frozenset({"open", "in_progress", "escalated", "resolved", "closed"})
_EMAIL_RX = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

router = APIRouter(
    prefix="/api/v1/support",
    tags=["support"],
)


def _normalize_category(raw: Optional[str]) -> str:
    val = (raw or "general").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "dispute": "transaction_dispute",
        "chargeback": "transaction_dispute",
        "fraud": "fraud_security",
        "security": "fraud_security",
        "formal_complaint": "complaint",
        "wire": "wire_transfers",
        "kyc": "kyc_compliance",
        "access": "account_access",
    }
    val = aliases.get(val, val)
    if val not in ALLOWED_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid category '{raw}'. Allowed: {', '.join(sorted(ALLOWED_CATEGORIES))}",
        )
    return val


def _normalize_priority(raw: Optional[str], category: str) -> str:
    val = (raw or "normal").strip().lower()
    if val not in ALLOWED_PRIORITIES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid priority '{raw}'. Allowed: {', '.join(sorted(ALLOWED_PRIORITIES))}",
        )
    if category in ("complaint", "fraud_security") and val == "normal":
        return "high"
    return val


def _hash_guest_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def _broadcast_support_event(
    event: str,
    ticket: DBSupportTicket,
    by_admin: bool,
    preview: str = "",
) -> None:
    """Push a privacy-scoped real-time event to the ticket owner and connected admins."""
    try:
        payload = {
            "event": event,
            "type": event,
            "ticket_id": ticket.id,
            "ticket_number": ticket.ticket_number,
            "user_id": ticket.user_id,
            "status": ticket.status,
            "subject": ticket.subject,
            "by_admin": by_admin,
            "preview": (preview or "")[:200],
            "timestamp": datetime.utcnow().isoformat() + "Z",
        }
        await ws_manager.broadcast(json.dumps(payload))
    except Exception as exc:
        log.debug("Support WS broadcast skipped: %s", exc)


def _schedule_support_reply_email(
    recipient: Optional[str],
    ticket_number: str,
    subject: str,
    new_status: str,
    reply_text: str,
) -> None:
    """Fire-and-forget email notification when Customer Care responds to a ticket."""
    addr = (recipient or "").strip()
    if not addr or not _EMAIL_RX.match(addr):
        return

    safe_num = html_lib.escape(ticket_number or "")
    safe_subj = html_lib.escape(subject or "Support Inquiry")
    safe_status = html_lib.escape((new_status or "in_progress").replace("_", " ").upper())
    safe_body = html_lib.escape(reply_text or "").replace("\n", "<br>")

    email_html = f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;max-width:560px;margin:0 auto;border:1px solid #e2e8f0;border-radius:12px;overflow:hidden;">
      <div style="background:#0f172a;color:#fff;padding:18px 24px;">
        <div style="font-size:12px;opacity:.8;letter-spacing:.08em;text-transform:uppercase;">Finanza Private Bank &bull; Support Desk</div>
        <div style="font-size:18px;font-weight:700;margin-top:4px;">New Reply on {safe_num}</div>
      </div>
      <div style="padding:20px 24px;color:#0f172a;line-height:1.55;">
        <p style="margin:0 0 10px;font-size:14px;"><strong>Subject:</strong> {safe_subj}</p>
        <p style="margin:0 0 14px;font-size:13px;color:#475569;"><strong>Status:</strong> {safe_status}</p>
        <div style="background:#f8fafc;border-left:3px solid #2563eb;padding:12px 14px;border-radius:6px;font-size:14px;color:#1e293b;">
          {safe_body}
        </div>
        <p style="margin:18px 0 0;font-size:13px;color:#64748b;">Sign in to your Finanza portal and open <strong>24/7 Concierge</strong> to continue the conversation.</p>
      </div>
    </div>
    """

    async def _send() -> None:
        try:
            await send_email(
                subject=f"[{ticket_number}] New reply from Finanza Support",
                recipients=[addr],
                body=email_html,
                subtype="html",
            )
        except Exception as exc:
            log.info("Support reply email skipped/failed for %s: %s", ticket_number, exc)

    try:
        asyncio.create_task(_send())
    except RuntimeError:
        pass


@router.post("/public", status_code=status.HTTP_201_CREATED)
async def submit_public_ticket_or_complaint(
    payload: dict = Body(...),
    db_session: SessionDep = None,
    current_user: Optional[User] = Depends(get_optional_current_user),
):
    """
    Publicly accessible Customer Care & Formal Complaint submission endpoint.
    Returns a Ticket Reference (TKT-XXXXXXXX) and single-ticket tracking token.
    """
    name = (payload.get("name") or payload.get("contact_name") or (current_user.full_name if current_user else "") or "").strip()
    email = (payload.get("email") or payload.get("contact_email") or (current_user.email if current_user else "") or "").strip().lower()
    phone = (payload.get("phone") or payload.get("contact_phone") or "").strip()[:40] or None
    subject = (payload.get("subject") or "").strip()
    message = (payload.get("message") or "").strip()
    transaction_ref = (payload.get("transaction_ref") or "").strip()[:100] or None

    if not name or len(name) < 2:
        raise HTTPException(status_code=400, detail="Your name is required.")
    if not email or not _EMAIL_RX.match(email):
        raise HTTPException(status_code=400, detail="A valid email address is required.")
    if not subject or len(subject) < 3:
        raise HTTPException(status_code=400, detail="Please enter a subject (at least 3 characters).")
    if not message or len(message) < 10:
        raise HTTPException(status_code=400, detail="Please enter your detailed inquiry or complaint (at least 10 characters).")

    category = _normalize_category(payload.get("category"))
    priority = _normalize_priority(payload.get("priority"), category)
    tracking_token = secrets.token_urlsafe(18)

    ticket_in = SupportTicketCreate(
        subject=subject[:200],
        message=message[:4000],
        priority=priority,
        category=category,
        transaction_ref=transaction_ref,
        contact_name=name[:150],
        contact_email=email[:255],
        contact_phone=phone,
    )
    created = await create_support_ticket(
        db_session,
        ticket_in,
        user_id=current_user.id if current_user else None,
        source="public_web" if not current_user else "portal",
        guest_token_hash=_hash_guest_token(tracking_token),
    )
    try:
        await AuditService.log_action(
            db_session,
            action="create_support_ticket",
            entity_type="support_ticket",
            entity_id=created.id,
            user_id=current_user.id if current_user else None,
            new_value={"ticket_number": created.ticket_number, "category": category, "priority": priority, "source": created.source},
            reason=f"Customer {'complaint' if category == 'complaint' else 'inquiry'} submitted",
        )
    except Exception:
        pass

    return {
        "success": True,
        "id": created.id,
        "ticket_number": created.ticket_number,
        "tracking_token": tracking_token,
        "category": created.category,
        "priority": created.priority,
        "status": created.status,
        "created_at": created.created_at.isoformat() if created.created_at else datetime.utcnow().isoformat(),
        "message": f"Your request ({created.ticket_number}) has been logged with Finanza Customer Care.",
    }


@router.get("/track")
async def track_public_ticket(
    ticket_number: str = Query(..., min_length=4),
    token: str = Query(..., min_length=8),
    db_session: SessionDep = None,
):
    """Securely track a public ticket or complaint using ticket_number + issued tracking_token."""
    clean_num = ticket_number.strip().upper()
    res = await db_session.execute(
        select(DBSupportTicket).where(DBSupportTicket.ticket_number == clean_num)
    )
    ticket = res.scalar_one_or_none()
    expected_hash = _hash_guest_token(token.strip())
    if not ticket or not ticket.guest_token_hash or not hmac.compare_digest(ticket.guest_token_hash, expected_hash):
        raise HTTPException(status_code=404, detail="Ticket not found or invalid tracking token.")
    return {
        "success": True,
        "ticket_number": ticket.ticket_number,
        "subject": ticket.subject,
        "category": ticket.category,
        "priority": ticket.priority,
        "status": ticket.status,
        "admin_response": ticket.admin_response,
        "created_at": ticket.created_at.isoformat() if ticket.created_at else None,
        "updated_at": ticket.updated_at.isoformat() if ticket.updated_at else None,
        "resolved_at": ticket.resolved_at.isoformat() if ticket.resolved_at else None,
    }


@router.post("", response_model=SupportTicket)
async def submit_ticket(
    ticket: SupportTicketCreate,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Submit an authenticated support ticket or complaint."""
    clean_cat = _normalize_category(ticket.category)
    clean_prio = _normalize_priority(ticket.priority, clean_cat)
    clean_in = SupportTicketCreate(
        subject=(ticket.subject or "").strip()[:200],
        message=(ticket.message or "").strip()[:4000],
        priority=clean_prio,
        category=clean_cat,
        transaction_ref=(ticket.transaction_ref or "").strip()[:100] or None,
        contact_name=(ticket.contact_name or current_user.full_name or "").strip()[:150] or None,
        contact_email=(ticket.contact_email or current_user.email or "").strip()[:255] or None,
        contact_phone=(ticket.contact_phone or "").strip()[:40] or None,
    )
    if not clean_in.subject or not clean_in.message:
        raise HTTPException(status_code=400, detail="Subject and message are required.")
    return await create_support_ticket(db_session, clean_in, current_user.id, source="portal")


@router.get("/my-tickets", response_model=List[SupportTicket])
async def my_tickets(
    skip: int = 0,
    limit: int = 100,
    db_session: SessionDep = None,
    current_user: User = Depends(get_current_user),
):
    """Get current user's support tickets and complaints."""
    return await get_user_support_tickets(db_session, current_user.id, skip, limit)


@router.get("/admin/all", response_model=List[SupportTicket])
async def admin_all_tickets(
    skip: int = 0,
    limit: int = 100,
    status_filter: Optional[str] = None,
    category_filter: Optional[str] = None,
    priority_filter: Optional[str] = None,
    db_session: SessionDep = None,
    current_user: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("support:manage")),
):
    """Get all support tickets & complaints (admin/support staff only)."""
    query = select(DBSupportTicket)
    if status_filter:
        query = query.where(DBSupportTicket.status == status_filter.strip().lower())
    if category_filter:
        query = query.where(DBSupportTicket.category == category_filter.strip().lower())
    if priority_filter:
        query = query.where(DBSupportTicket.priority == priority_filter.strip().lower())
    res = await db_session.execute(
        query.order_by(DBSupportTicket.created_at.desc()).offset(skip).limit(min(limit, 500))
    )
    return res.scalars().all()


@router.get("/admin/metrics")
async def admin_support_metrics(
    db_session: SessionDep = None,
    current_user: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("support:manage")),
):
    """Return Customer Care queue metrics, SLA breaches (>24h open), and breakdowns."""
    res = await db_session.execute(select(DBSupportTicket))
    all_tickets = res.scalars().all()
    now = datetime.utcnow()
    by_status = {}
    by_category = {}
    by_priority = {}
    sla_breached = 0
    for t in all_tickets:
        st = (t.status or "open").lower()
        cat = (t.category or "general").lower()
        pr = (t.priority or "normal").lower()
        by_status[st] = by_status.get(st, 0) + 1
        by_category[cat] = by_category.get(cat, 0) + 1
        by_priority[pr] = by_priority.get(pr, 0) + 1
        if st in ("open", "in_progress", "escalated") and t.created_at:
            ct = t.created_at.replace(tzinfo=None) if getattr(t.created_at, "tzinfo", None) else t.created_at
            if (now - ct).total_seconds() > 86400:
                sla_breached += 1
    return {
        "success": True,
        "total": len(all_tickets),
        "open": by_status.get("open", 0) + by_status.get("in_progress", 0),
        "escalated": by_status.get("escalated", 0),
        "resolved": by_status.get("resolved", 0) + by_status.get("closed", 0),
        "sla_breached": sla_breached,
        "by_status": by_status,
        "by_category": by_category,
        "by_priority": by_priority,
    }


@router.post("/admin/bulk-update")
async def admin_bulk_update_tickets(
    payload: dict = Body(...),
    db_session: SessionDep = None,
    current_user: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("support:manage")),
):
    """Bulk update status/priority across selected tickets."""
    ticket_ids = payload.get("ticket_ids") or []
    new_status = (payload.get("status") or "").strip().lower() or None
    new_priority = (payload.get("priority") or "").strip().lower() or None
    if new_status and new_status not in ALLOWED_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status '{new_status}'.")
    if new_priority and new_priority not in ALLOWED_PRIORITIES:
        raise HTTPException(status_code=400, detail=f"Invalid priority '{new_priority}'.")
    if not isinstance(ticket_ids, list) or not ticket_ids:
        raise HTTPException(status_code=400, detail="ticket_ids must be a non-empty list")

    updated = 0
    for raw_id in ticket_ids[:100]:
        try:
            tid = int(raw_id)
        except (TypeError, ValueError):
            continue
        ticket = await get_support_ticket(db_session, tid)
        if not ticket:
            continue
        if new_status:
            ticket.status = new_status
            if new_status in ("resolved", "closed") and not ticket.resolved_at:
                ticket.resolved_at = datetime.utcnow()
        if new_priority:
            ticket.priority = new_priority
        ticket.assigned_to = current_user.id
        ticket.updated_at = datetime.utcnow()
        db_session.add(ticket)
        if ticket.user_id and new_status:
            db_session.add(DBNotification(
                user_id=ticket.user_id,
                title=f"Ticket {ticket.ticket_number} Updated",
                message=f"Status updated to '{ticket.status}' by Customer Care.",
                notification_type="alert",
                is_read=False,
            ))
        updated += 1
    await db_session.commit()
    return {"success": True, "updated": updated}


@router.get("/{ticket_id}", response_model=SupportTicket)
async def get_ticket(
    ticket_id: int,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Get a specific support ticket (strict owner or admin only)."""
    ticket = await get_support_ticket(db_session, ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    if not getattr(current_user, "is_admin", False) and ticket.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    return ticket


@router.post("/{ticket_id}/reply", response_model=SupportTicket)
async def reply_to_ticket(
    ticket_id: int,
    payload: dict = Body(...),
    db_session: SessionDep = None,
    current_user: User = Depends(get_current_user),
):
    """Append a customer follow-up or official support/compliance response."""
    ticket = await get_support_ticket(db_session, ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    is_admin = bool(getattr(current_user, "is_admin", False))
    if not is_admin and ticket.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    reply_text = (payload.get("message") or payload.get("admin_response") or "").strip()
    if not reply_text:
        raise HTTPException(status_code=400, detail="Reply message cannot be empty.")

    stamp = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    if is_admin:
        prev = (ticket.admin_response or "").strip()
        entry = f"[{stamp} — Support Desk]: {reply_text}"
        ticket.admin_response = f"{prev}\n\n{entry}" if prev else entry
        ticket.assigned_to = current_user.id
        new_status = (payload.get("status") or "").strip().lower()
        if new_status in ALLOWED_STATUSES:
            ticket.status = new_status
            if new_status in ("resolved", "closed") and not ticket.resolved_at:
                ticket.resolved_at = datetime.utcnow()
        elif ticket.status == "open":
            ticket.status = "in_progress"
        if ticket.user_id:
            db_session.add(DBNotification(
                user_id=ticket.user_id,
                title=f"Support Reply ({ticket.ticket_number})",
                message=f"Finanza Support updated your ticket '{ticket.subject}': {reply_text[:180]}",
                notification_type="alert",
                is_read=False,
            ))
    else:
        entry = f"\n\n[Customer Follow-up {stamp}]: {reply_text[:2000]}"
        ticket.message = f"{ticket.message or ''}{entry}"
        if ticket.status == "resolved":
            ticket.status = "open"

    ticket.updated_at = datetime.utcnow()
    db_session.add(ticket)
    await db_session.commit()
    await db_session.refresh(ticket)

    await _broadcast_support_event("support:reply", ticket, by_admin=is_admin, preview=reply_text)
    if is_admin:
        recipient = ticket.contact_email
        if not recipient and ticket.user_id:
            owner = await db_session.get(User, ticket.user_id)
            recipient = owner.email if owner else None
        _schedule_support_reply_email(
            recipient=recipient,
            ticket_number=ticket.ticket_number,
            subject=ticket.subject,
            new_status=ticket.status,
            reply_text=reply_text,
        )

    try:
        await AuditService.log_action(
            db_session,
            action="reply_support_ticket",
            entity_type="support_ticket",
            entity_id=ticket.id,
            user_id=current_user.id,
            new_value={"status": ticket.status, "by_admin": is_admin},
            reason="Support/complaint correspondence updated",
        )
    except Exception:
        pass
    return ticket


@router.put("/{ticket_id}", response_model=SupportTicket)
async def update_ticket(
    ticket_id: int,
    ticket_data: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("support:manage")),
):
    """Update a support ticket or complaint status, priority, or response (admin only)."""
    ticket = await get_support_ticket(db_session, ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    filtered_data = {}
    if "status" in ticket_data and ticket_data["status"]:
        st = str(ticket_data["status"]).strip().lower()
        if st not in ALLOWED_STATUSES:
            raise HTTPException(status_code=400, detail=f"Invalid status '{st}'.")
        filtered_data["status"] = st
        if st in ("resolved", "closed"):
            filtered_data["resolved_at"] = datetime.utcnow()
    if "priority" in ticket_data and ticket_data["priority"]:
        pr = str(ticket_data["priority"]).strip().lower()
        if pr not in ALLOWED_PRIORITIES:
            raise HTTPException(status_code=400, detail=f"Invalid priority '{pr}'.")
        filtered_data["priority"] = pr
    if "admin_response" in ticket_data and ticket_data["admin_response"] is not None:
        filtered_data["admin_response"] = str(ticket_data["admin_response"]).strip()[:4000]
    filtered_data["assigned_to"] = current_user.id
    filtered_data["updated_at"] = datetime.utcnow()

    updated = await update_support_ticket(db_session, ticket_id, filtered_data)
    if updated and updated.user_id and ("status" in filtered_data or "admin_response" in filtered_data):
        try:
            db_session.add(DBNotification(
                user_id=updated.user_id,
                title=f"Ticket {updated.ticket_number} Updated",
                message=f"Status is now '{updated.status}'. {(updated.admin_response or '')[:140]}",
                notification_type="alert",
                is_read=False,
            ))
            await db_session.commit()
        except Exception:
            pass
    if updated:
        await _broadcast_support_event(
            "support:updated",
            updated,
            by_admin=True,
            preview=filtered_data.get("admin_response") or f"Status updated to {updated.status}",
        )
        if "admin_response" in filtered_data and filtered_data["admin_response"]:
            recipient = updated.contact_email
            if not recipient and updated.user_id:
                owner = await db_session.get(User, updated.user_id)
                recipient = owner.email if owner else None
            _schedule_support_reply_email(
                recipient=recipient,
                ticket_number=updated.ticket_number,
                subject=updated.subject,
                new_status=updated.status,
                reply_text=filtered_data["admin_response"],
            )
    return updated


@router.delete("/{ticket_id}", status_code=status.HTTP_403_FORBIDDEN)
async def delete_ticket(
    ticket_id: int,
    db_session: SessionDep,
    current_user: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("support:manage")),
):
    """Support and complaint records cannot be permanently deleted (regulatory audit retention)."""
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Customer support and complaint records are immutable for regulatory audit retention; update status to 'closed' instead.",
    )
