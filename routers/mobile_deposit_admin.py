"""Consolidated Admin API for Mobile Check Deposits, Images, OCR Verification, and Holds."""

import json
import logging
import os
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import FileResponse, Response
from sqlalchemy import desc, func, select

from deps import SessionDep, get_current_admin_user
from models import (
    Account,
    AuditLog,
    CheckImage,
    CheckOCRData,
    DepositException,
    DepositHold,
    Ledger,
    MobileDeposit,
    Notification,
    Transaction,
    User,
)
from rbac import require_permission

log = logging.getLogger(__name__)
router = APIRouter(
    prefix="/api/v1/mobile-deposit",
    tags=["mobile-deposit-admin"],
    dependencies=[Depends(get_current_admin_user)],
)


def _sniff_image_media_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and b"WEBP" in data[:16]:
        return "image/webp"
    return "application/octet-stream"


async def _serialize_deposit(db: SessionDep, d: MobileDeposit, user: Optional[User] = None) -> Dict[str, Any]:
    if user is None and d.user_id:
        user = await db.get(User, d.user_id)
    return {
        "id": d.id,
        "user_id": d.user_id,
        "user_email": user.email if user else None,
        "user_name": (user.full_name or user.email) if user else None,
        "account_id": d.account_id,
        "amount": float(d.amount or 0),
        "check_number": d.check_number or "",
        "issuer_name": d.issuer_name or "",
        "bank_routing": d.bank_routing or "",
        "bank_account": d.bank_account or "",
        "status": d.status or "pending",
        "quality_score": d.quality_score,
        "front_image_url": d.front_image_url,
        "back_image_url": d.back_image_url,
        "reviewer_id": d.reviewer_id,
        "review_notes": d.review_notes,
        "created_at": d.created_at.isoformat() if d.created_at else None,
        "updated_at": d.updated_at.isoformat() if d.updated_at else None,
        "processed_at": d.processed_at.isoformat() if d.processed_at else None,
    }


@router.get("/metrics")
@router.get("/admin/statistics")
async def get_mobile_deposit_metrics(
    db: SessionDep,
    _perm=Depends(require_permission("deposits:view")),
):
    total = (await db.execute(select(func.count(MobileDeposit.id)))).scalar() or 0
    pending = (await db.execute(
        select(func.count(MobileDeposit.id)).where(
            MobileDeposit.status.in_(["pending", "pending_approval", "submitted", "initiated"])
        )
    )).scalar() or 0
    approved = (await db.execute(
        select(func.count(MobileDeposit.id)).where(MobileDeposit.status == "approved")
    )).scalar() or 0
    rejected = (await db.execute(
        select(func.count(MobileDeposit.id)).where(MobileDeposit.status == "rejected")
    )).scalar() or 0
    total_volume = (await db.execute(
        select(func.coalesce(func.sum(MobileDeposit.amount), 0)).where(MobileDeposit.status == "approved")
    )).scalar() or 0
    pending_volume = (await db.execute(
        select(func.coalesce(func.sum(MobileDeposit.amount), 0)).where(
            MobileDeposit.status.in_(["pending", "pending_approval", "submitted", "initiated"])
        )
    )).scalar() or 0
    active_holds = (await db.execute(
        select(func.count(DepositHold.id)).where(DepositHold.status == "active")
    )).scalar() or 0
    open_exceptions = (await db.execute(
        select(func.count(DepositException.id)).where(DepositException.status == "open")
    )).scalar() or 0
    return {
        "success": True,
        "total_deposits": int(total),
        "pending_deposits": int(pending),
        "pending_review": int(pending),
        "approved_deposits": int(approved),
        "rejected_deposits": int(rejected),
        "total_volume": float(total_volume),
        "pending_volume": float(pending_volume),
        "active_holds": int(active_holds),
        "open_exceptions": int(open_exceptions),
    }


@router.get("/deposits")
@router.get("/deposits/all")
async def list_mobile_deposits(
    db: SessionDep,
    status: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    _perm=Depends(require_permission("deposits:view")),
):
    stmt = select(MobileDeposit, User).outerjoin(User, User.id == MobileDeposit.user_id)
    count_stmt = select(func.count(MobileDeposit.id))
    if status and status.strip():
        st = status.strip().lower()
        stmt = stmt.where(MobileDeposit.status == st)
        count_stmt = count_stmt.where(MobileDeposit.status == st)
    total = (await db.execute(count_stmt)).scalar() or 0
    rows = (await db.execute(stmt.order_by(desc(MobileDeposit.created_at)).offset(skip).limit(limit))).all()
    items = [await _serialize_deposit(db, d, u) for d, u in rows]
    return {"success": True, "deposits": items, "data": items, "total": int(total), "skip": skip, "limit": limit}


@router.get("/pending-review")
async def list_pending_mobile_deposits(
    db: SessionDep,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    _perm=Depends(require_permission("deposits:view")),
):
    statuses = ["pending", "pending_approval", "submitted", "initiated", "flagged"]
    total = (await db.execute(
        select(func.count(MobileDeposit.id)).where(MobileDeposit.status.in_(statuses))
    )).scalar() or 0
    rows = (await db.execute(
        select(MobileDeposit, User)
        .outerjoin(User, User.id == MobileDeposit.user_id)
        .where(MobileDeposit.status.in_(statuses))
        .order_by(desc(MobileDeposit.created_at))
        .offset(skip)
        .limit(limit)
    )).all()
    items = [await _serialize_deposit(db, d, u) for d, u in rows]
    return {"success": True, "deposits": items, "data": items, "total": int(total), "skip": skip, "limit": limit}


@router.get("/deposits/{deposit_id}/details")
async def get_mobile_deposit_details(
    deposit_id: int,
    db: SessionDep,
    _perm=Depends(require_permission("deposits:view")),
):
    deposit = await db.get(MobileDeposit, deposit_id)
    if not deposit:
        raise HTTPException(status_code=404, detail="Mobile deposit not found")
    data = await _serialize_deposit(db, deposit)
    img_rows = (await db.execute(select(CheckImage).where(CheckImage.deposit_id == deposit_id))).scalars().all()
    ocr_row = (await db.execute(
        select(CheckOCRData).where(CheckOCRData.deposit_id == deposit_id).order_by(desc(CheckOCRData.extracted_at))
    )).scalars().first()
    holds = (await db.execute(select(DepositHold).where(DepositHold.deposit_id == deposit_id))).scalars().all()
    exceptions = (await db.execute(select(DepositException).where(DepositException.deposit_id == deposit_id))).scalars().all()
    data["images"] = [
        {
            "id": img.id,
            "image_side": img.image_side,
            "image_size": img.image_size,
            "image_hash": img.image_hash,
            "upload_date": img.upload_date.isoformat() if img.upload_date else None,
            "preview_url": f"/api/v1/mobile-deposit/images/{img.id}/preview",
        }
        for img in img_rows
    ]
    data["ocr"] = (
        {
            "id": ocr_row.id,
            "routing_number": ocr_row.routing_number,
            "account_number": ocr_row.account_number,
            "check_number": ocr_row.check_number,
            "amount": float(ocr_row.amount) if ocr_row.amount is not None else None,
            "payee": ocr_row.payee,
            "confidence_score": float(ocr_row.confidence_score) if ocr_row.confidence_score is not None else None,
            "extracted_at": ocr_row.extracted_at.isoformat() if ocr_row.extracted_at else None,
        }
        if ocr_row else None
    )
    data["holds"] = [
        {
            "id": h.id,
            "hold_amount": float(h.hold_amount or 0),
            "hold_until": h.hold_until.isoformat() if h.hold_until else None,
            "hold_reason": h.hold_reason,
            "status": h.status,
            "released_at": h.released_at.isoformat() if h.released_at else None,
        }
        for h in holds
    ]
    data["exceptions"] = [
        {
            "id": ex.id,
            "exception_type": ex.exception_type,
            "description": ex.description,
            "status": ex.status,
            "created_at": ex.created_at.isoformat() if ex.created_at else None,
            "resolved_at": ex.resolved_at.isoformat() if ex.resolved_at else None,
        }
        for ex in exceptions
    ]
    data["micr_verified"] = bool(ocr_row and ocr_row.routing_number and ocr_row.account_number)
    return {"success": True, **data, "deposit": data}


async def _find_pending_deposit_txn(
    db: SessionDep,
    deposit: MobileDeposit,
    account_id: Optional[int],
    amt: Decimal,
) -> Optional[Transaction]:
    """Locate the original pending Transaction created by /api/user/accounts/fund (if any)."""
    notes_txt = str(deposit.review_notes or "")
    m = re.search(r"REF:(FND-[A-Z0-9]+)", notes_txt)
    if m:
        exact = (await db.execute(
            select(Transaction)
            .where(
                Transaction.reference_number == m.group(1),
                Transaction.user_id == deposit.user_id,
            )
            .with_for_update()
        )).scalar_one_or_none()
        if exact:
            return exact

    q = select(Transaction).where(
        Transaction.user_id == deposit.user_id,
        Transaction.direction == "credit",
        Transaction.status == "pending",
        Transaction.transaction_type.in_(("external_deposit", "mobile_deposit")),
        Transaction.amount == amt,
    )
    if account_id:
        q = q.where(Transaction.account_id == account_id)
    candidates = (await db.execute(q.order_by(Transaction.created_at.asc()).with_for_update())).scalars().all()
    if not candidates:
        return None
    chk = str(deposit.check_number or "").strip()
    if chk:
        for cand in candidates:
            if f"#{chk}" in str(cand.description or ""):
                return cand
    return candidates[0]


@router.post("/deposits/{deposit_id}/approve")
async def approve_mobile_deposit(
    deposit_id: int,
    db: SessionDep,
    payload: Dict[str, Any] = Body(default={}),
    current_admin: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("deposits:approve")),
):
    res = await db.execute(select(MobileDeposit).where(MobileDeposit.id == deposit_id).with_for_update())
    deposit = res.scalar_one_or_none()
    if not deposit:
        raise HTTPException(status_code=404, detail="Mobile deposit not found")
    if deposit.status == "approved":
        raise HTTPException(status_code=409, detail="Deposit is already approved")
    if deposit.status == "rejected":
        raise HTTPException(status_code=400, detail="Cannot approve a rejected deposit")

    account = None
    if deposit.account_id:
        account = (await db.execute(select(Account).where(Account.id == deposit.account_id).with_for_update())).scalar_one_or_none()
    if not account:
        account = (await db.execute(
            select(Account).where(Account.owner_id == deposit.user_id).order_by(Account.id.asc()).with_for_update()
        )).scalars().first()
    if not account:
        raise HTTPException(status_code=400, detail="Target account not found for deposit")

    amt = Decimal(str(round(float(deposit.amount or 0), 2)))
    if amt <= 0:
        raise HTTPException(status_code=400, detail="Deposit amount must be positive")

    existing_tx = await _find_pending_deposit_txn(db, deposit, account.id, amt)

    account.balance = Decimal(str(round(float(account.balance or 0) + float(amt), 2)))
    deposit.account_id = account.id
    deposit.status = "approved"
    deposit.reviewer_id = current_admin.id
    deposit.review_notes = (payload or {}).get("notes") or (payload or {}).get("review_notes") or "Approved by admin"
    deposit.processed_at = datetime.utcnow()
    deposit.updated_at = datetime.utcnow()

    check_label = f"#{deposit.check_number}" if deposit.check_number else f"#{deposit.id}"
    issuer_suffix = f" — {deposit.issuer_name}" if deposit.issuer_name else ""
    approved_desc = f"Mobile Check Deposit {check_label} Approved{issuer_suffix}"

    if existing_tx:
        tx = existing_tx
        ref_num = tx.reference_number or f"MDEP-{deposit.id}-{int(datetime.utcnow().timestamp())}"
        tx.account_id = account.id
        tx.transaction_type = "mobile_deposit"
        tx.status = "completed"
        tx.description = approved_desc
        tx.reference_number = ref_num
        db.add(tx)
        await db.flush()
    else:
        ref_num = f"MDEP-{deposit.id}-{int(datetime.utcnow().timestamp())}"
        tx = Transaction(
            user_id=deposit.user_id,
            account_id=account.id,
            amount=amt,
            transaction_type="mobile_deposit",
            direction="credit",
            status="completed",
            description=approved_desc,
            reference_number=ref_num,
        )
        db.add(tx)
        await db.flush()
    db.add(Ledger(
        user_id=deposit.user_id,
        entry_type="credit",
        amount=amt,
        transaction_id=tx.id,
        source_user_id=current_admin.id,
        destination_user_id=deposit.user_id,
        description=tx.description,
        reference_number=ref_num,
        status="posted",
        posted_at=datetime.utcnow(),
    ))

    holds = (await db.execute(
        select(DepositHold).where(DepositHold.deposit_id == deposit.id, DepositHold.status == "active")
    )).scalars().all()
    for h in holds:
        h.status = "released"
        h.released_at = datetime.utcnow()
        db.add(h)

    excs = (await db.execute(
        select(DepositException).where(DepositException.deposit_id == deposit.id, DepositException.status == "open")
    )).scalars().all()
    for ex in excs:
        ex.status = "resolved"
        ex.resolved_at = datetime.utcnow()
        db.add(ex)

    db.add(Notification(
        user_id=deposit.user_id,
        title="Mobile Deposit Approved",
        message=f"Your mobile check deposit #{deposit.id} for ${float(amt):,.2f} has been approved and credited.",
        notification_type="deposit",
        is_read=False,
    ))
    db.add(AuditLog(
        admin_id=current_admin.id,
        user_id=deposit.user_id,
        account_id=account.id,
        action_type="MOBILE_DEPOSIT_APPROVED",
        reason=deposit.review_notes,
        details=json.dumps({"deposit_id": deposit.id, "amount": float(amt), "transaction_id": tx.id}),
        status="success",
    ))
    await db.commit()
    return {
        "success": True,
        "deposit_id": deposit.id,
        "status": "approved",
        "amount": float(amt),
        "transaction_id": tx.id,
        "released_holds": len(holds),
    }


@router.post("/deposits/{deposit_id}/reject")
async def reject_mobile_deposit(
    deposit_id: int,
    db: SessionDep,
    payload: Dict[str, Any] = Body(default={}),
    current_admin: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("deposits:approve")),
):
    deposit = await db.get(MobileDeposit, deposit_id)
    if not deposit:
        raise HTTPException(status_code=404, detail="Mobile deposit not found")
    if deposit.status == "approved":
        raise HTTPException(status_code=400, detail="Cannot reject an already approved deposit")

    reason = ((payload or {}).get("reason") or (payload or {}).get("notes") or "Rejected during admin review").strip()
    amt_dec = Decimal(str(round(float(deposit.amount or 0), 2)))
    existing_tx = await _find_pending_deposit_txn(db, deposit, deposit.account_id, amt_dec)

    deposit.status = "rejected"
    deposit.reviewer_id = current_admin.id
    deposit.review_notes = reason
    deposit.processed_at = datetime.utcnow()
    deposit.updated_at = datetime.utcnow()
    db.add(deposit)

    if existing_tx:
        check_label = f"#{deposit.check_number}" if deposit.check_number else f"#{deposit.id}"
        existing_tx.status = "rejected"
        existing_tx.description = f"Mobile Check Deposit {check_label} Rejected — {reason}"
        db.add(existing_tx)

    holds = (await db.execute(
        select(DepositHold).where(DepositHold.deposit_id == deposit.id, DepositHold.status == "active")
    )).scalars().all()
    for h in holds:
        h.status = "voided"
        h.released_at = datetime.utcnow()
        db.add(h)

    db.add(DepositException(
        deposit_id=deposit.id,
        exception_type="admin_rejection",
        description=reason,
        status="open",
        created_at=datetime.utcnow(),
    ))
    db.add(Notification(
        user_id=deposit.user_id,
        title="Mobile Deposit Rejected",
        message=f"Your mobile check deposit #{deposit.id} was rejected: {reason}",
        notification_type="deposit",
        is_read=False,
    ))
    db.add(AuditLog(
        admin_id=current_admin.id,
        user_id=deposit.user_id,
        account_id=deposit.account_id,
        action_type="MOBILE_DEPOSIT_REJECTED",
        reason=reason,
        details=json.dumps({"deposit_id": deposit.id, "reason": reason}),
        status="success",
    ))
    await db.commit()
    return {"success": True, "deposit_id": deposit.id, "status": "rejected", "reason": reason}


@router.post("/reconcile-duplicates")
async def reconcile_duplicate_pending_check_txns(
    db: SessionDep,
    current_admin: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("deposits:approve")),
):
    """Mark historical orphaned 'pending' check deposit rows as 'superseded' when already approved."""
    approved_deps = (
        await db.execute(select(MobileDeposit).where(MobileDeposit.status == "approved"))
    ).scalars().all()

    superseded_refs = []
    for dep in approved_deps:
        amt_dec = Decimal(str(round(float(dep.amount or 0), 2)))
        q = select(Transaction).where(
            Transaction.user_id == dep.user_id,
            Transaction.direction == "credit",
            Transaction.status == "pending",
            Transaction.transaction_type.in_(("external_deposit", "mobile_deposit")),
            Transaction.amount == amt_dec,
        )
        if dep.account_id:
            q = q.where(Transaction.account_id == dep.account_id)
        candidates = (await db.execute(q.order_by(Transaction.created_at.asc()))).scalars().all()
        if not candidates:
            continue
        chk = str(dep.check_number or "").strip()
        target = None
        if chk:
            target = next((c for c in candidates if f"#{chk}" in str(c.description or "")), None)
        if not target:
            target = candidates[0]
        target.status = "superseded"
        target.description = f"[Superseded by approved deposit #{dep.id}] {target.description or ''}".strip()[:500]
        db.add(target)
        superseded_refs.append(target.reference_number or f"TXN-{target.id}")

    if superseded_refs:
        db.add(
            AuditLog(
                admin_id=current_admin.id,
                user_id=current_admin.id,
                action_type="MOBILE_DEPOSIT_DUPLICATES_RECONCILED",
                details=json.dumps({"count": len(superseded_refs), "references": superseded_refs}),
                status="success",
            )
        )
        await db.commit()

    return {
        "success": True,
        "superseded_count": len(superseded_refs),
        "references": superseded_refs,
    }


@router.get("/images")
async def list_check_images(
    db: SessionDep,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    _perm=Depends(require_permission("deposits:view")),
):
    total = (await db.execute(select(func.count(CheckImage.id)))).scalar() or 0
    rows = (await db.execute(
        select(CheckImage, MobileDeposit, User)
        .outerjoin(MobileDeposit, MobileDeposit.id == CheckImage.deposit_id)
        .outerjoin(User, User.id == MobileDeposit.user_id)
        .order_by(desc(CheckImage.upload_date))
        .offset(skip)
        .limit(limit)
    )).all()
    items = [
        {
            "id": img.id,
            "deposit_id": img.deposit_id,
            "image_side": img.image_side,
            "image_size": img.image_size,
            "image_hash": img.image_hash,
            "upload_date": img.upload_date.isoformat() if img.upload_date else None,
            "deposit_status": dep.status if dep else None,
            "deposit_amount": float(dep.amount or 0) if dep else None,
            "user_email": usr.email if usr else None,
            "preview_url": f"/api/v1/mobile-deposit/images/{img.id}/preview",
        }
        for img, dep, usr in rows
    ]
    return {"success": True, "images": items, "data": items, "total": int(total), "skip": skip, "limit": limit}


@router.get("/images/{image_id}/details")
async def get_check_image_details(
    image_id: int,
    db: SessionDep,
    _perm=Depends(require_permission("deposits:view")),
):
    img = await db.get(CheckImage, image_id)
    if not img:
        raise HTTPException(status_code=404, detail="Check image not found")
    dep = await db.get(MobileDeposit, img.deposit_id) if img.deposit_id else None
    usr = await db.get(User, dep.user_id) if dep and dep.user_id else None
    ocr = (await db.execute(
        select(CheckOCRData).where(CheckOCRData.deposit_id == img.deposit_id).order_by(desc(CheckOCRData.extracted_at))
    )).scalars().first() if img.deposit_id else None
    return {
        "success": True,
        "id": img.id,
        "deposit_id": img.deposit_id,
        "image_side": img.image_side,
        "image_size": img.image_size,
        "image_hash": img.image_hash,
        "upload_date": img.upload_date.isoformat() if img.upload_date else None,
        "preview_url": f"/api/v1/mobile-deposit/images/{img.id}/preview",
        "deposit_status": dep.status if dep else None,
        "amount": float(dep.amount or 0) if dep else None,
        "routing_number": (ocr.routing_number if ocr else None) or (dep.bank_routing if dep else None) or "",
        "account_number": (ocr.account_number if ocr else None) or (dep.bank_account if dep else None) or "",
        "check_number": (ocr.check_number if ocr else None) or (dep.check_number if dep else None) or "",
        "user_email": usr.email if usr else None,
    }


@router.get("/images/{image_id}/preview")
async def preview_check_image(
    image_id: int,
    db: SessionDep,
    _perm=Depends(require_permission("deposits:view")),
):
    """Stream real persisted CheckImage bytes or local uploaded file; never fabricate SVGs."""
    img = await db.get(CheckImage, image_id)
    if not img:
        raise HTTPException(status_code=404, detail="Check image not found")
    if img.image_data:
        return Response(content=img.image_data, media_type=_sniff_image_media_type(img.image_data))
    dep = await db.get(MobileDeposit, img.deposit_id) if img.deposit_id else None
    if dep:
        raw_url = dep.front_image_url if img.image_side == "front" else dep.back_image_url
        if raw_url and not raw_url.startswith(("http://", "https://", "check-image://")):
            upload_root = Path(os.getenv("UPLOAD_DIR", "private/uploads")).resolve()
            candidate = Path(raw_url)
            resolved = (upload_root / candidate.name).resolve() if not candidate.is_absolute() else candidate.resolve()
            if str(resolved).startswith(str(upload_root)) and resolved.is_file():
                return FileResponse(resolved)
    raise HTTPException(status_code=404, detail="Check image binary payload not available")


@router.post("/images/{image_id}/approve")
async def approve_check_image(
    image_id: int,
    db: SessionDep,
    payload: Dict[str, Any] = Body(default={}),
    current_admin: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("deposits:approve")),
):
    img = await db.get(CheckImage, image_id)
    if not img:
        raise HTTPException(status_code=404, detail="Check image not found")
    dep = await db.get(MobileDeposit, img.deposit_id) if img.deposit_id else None
    note = (payload or {}).get("notes") or "Check image approved"
    if dep:
        excs = (await db.execute(
            select(DepositException).where(DepositException.deposit_id == dep.id, DepositException.status == "open")
        )).scalars().all()
        for ex in excs:
            if "image" in (ex.exception_type or "").lower():
                ex.status = "resolved"
                ex.resolved_at = datetime.utcnow()
                db.add(ex)
    db.add(AuditLog(
        admin_id=current_admin.id,
        user_id=dep.user_id if dep else current_admin.id,
        action_type="CHECK_IMAGE_APPROVED",
        reason=note,
        details=json.dumps({"image_id": image_id, "deposit_id": img.deposit_id, "side": img.image_side}),
        status="success",
    ))
    await db.commit()
    return {"success": True, "image_id": image_id, "deposit_id": img.deposit_id, "status": "approved"}


@router.post("/images/{image_id}/reject")
async def reject_check_image(
    image_id: int,
    db: SessionDep,
    payload: Dict[str, Any] = Body(default={}),
    current_admin: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("deposits:approve")),
):
    img = await db.get(CheckImage, image_id)
    if not img:
        raise HTTPException(status_code=404, detail="Check image not found")
    reason = ((payload or {}).get("reason") or (payload or {}).get("notes") or "Check image rejected").strip()
    dep = await db.get(MobileDeposit, img.deposit_id) if img.deposit_id else None
    if dep:
        if dep.status != "approved":
            dep.status = "rejected"
            dep.reviewer_id = current_admin.id
            dep.review_notes = reason
            dep.processed_at = datetime.utcnow()
            dep.updated_at = datetime.utcnow()
            db.add(dep)
        holds = (await db.execute(
            select(DepositHold).where(DepositHold.deposit_id == dep.id, DepositHold.status == "active")
        )).scalars().all()
        for h in holds:
            h.status = "voided"
            h.released_at = datetime.utcnow()
            db.add(h)
        db.add(DepositException(
            deposit_id=dep.id,
            exception_type="image_rejected",
            description=reason,
            status="open",
            created_at=datetime.utcnow(),
        ))
    db.add(AuditLog(
        admin_id=current_admin.id,
        user_id=dep.user_id if dep else current_admin.id,
        action_type="CHECK_IMAGE_REJECTED",
        reason=reason,
        details=json.dumps({"image_id": image_id, "deposit_id": img.deposit_id, "reason": reason}),
        status="success",
    ))
    await db.commit()
    return {"success": True, "image_id": image_id, "deposit_id": img.deposit_id, "status": "rejected", "reason": reason}


@router.get("/ocr-results")
async def list_ocr_results(
    db: SessionDep,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    _perm=Depends(require_permission("deposits:view")),
):
    total = (await db.execute(select(func.count(CheckOCRData.id)))).scalar() or 0
    rows = (await db.execute(
        select(CheckOCRData, MobileDeposit)
        .outerjoin(MobileDeposit, MobileDeposit.id == CheckOCRData.deposit_id)
        .order_by(desc(CheckOCRData.extracted_at))
        .offset(skip)
        .limit(limit)
    )).all()
    items = [
        {
            "id": r.id,
            "deposit_id": r.deposit_id,
            "routing_number": r.routing_number or (d.bank_routing if d else "") or "",
            "account_number": r.account_number or (d.bank_account if d else "") or "",
            "check_number": r.check_number or (d.check_number if d else "") or "",
            "amount": float(r.amount) if r.amount is not None else (float(d.amount) if d and d.amount is not None else None),
            "payee": r.payee or "",
            "confidence_score": float(r.confidence_score) if r.confidence_score is not None else None,
            "extracted_at": r.extracted_at.isoformat() if r.extracted_at else None,
            "deposit_status": d.status if d else None,
        }
        for r, d in rows
    ]
    return {"success": True, "results": items, "ocr_results": items, "data": items, "total": int(total), "skip": skip, "limit": limit}


@router.post("/ocr/{ocr_id}/verify")
async def verify_ocr_result(
    ocr_id: int,
    db: SessionDep,
    payload: Dict[str, Any] = Body(default={}),
    current_admin: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("deposits:approve")),
):
    ocr = await db.get(CheckOCRData, ocr_id)
    if not ocr:
        raise HTTPException(status_code=404, detail="OCR record not found")
    dep = await db.get(MobileDeposit, ocr.deposit_id) if ocr.deposit_id else None
    for field in ("routing_number", "account_number", "check_number", "payee"):
        if field in (payload or {}) and payload[field] is not None:
            setattr(ocr, field, str(payload[field]).strip())
            if dep and field == "routing_number":
                dep.bank_routing = str(payload[field]).strip()
            elif dep and field == "account_number":
                dep.bank_account = str(payload[field]).strip()
            elif dep and field == "check_number":
                dep.check_number = str(payload[field]).strip()
    if "amount" in (payload or {}) and payload["amount"] is not None:
        ocr.amount = Decimal(str(payload["amount"]))
    db.add(ocr)
    if dep:
        db.add(dep)
        excs = (await db.execute(
            select(DepositException).where(DepositException.deposit_id == dep.id, DepositException.status == "open")
        )).scalars().all()
        for ex in excs:
            if "ocr" in (ex.exception_type or "").lower() or "micr" in (ex.exception_type or "").lower():
                ex.status = "resolved"
                ex.resolved_at = datetime.utcnow()
                db.add(ex)
    db.add(AuditLog(
        admin_id=current_admin.id,
        user_id=dep.user_id if dep else current_admin.id,
        action_type="OCR_VERIFIED",
        reason=(payload or {}).get("notes") or "Admin verified OCR/MICR fields",
        details=json.dumps({"ocr_id": ocr_id, "deposit_id": ocr.deposit_id}),
        status="success",
    ))
    await db.commit()
    return {"success": True, "ocr_id": ocr_id, "deposit_id": ocr.deposit_id, "verified": True}
