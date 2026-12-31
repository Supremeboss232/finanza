"""
Fraud Detection API Router
Real-time fraud detection, device fingerprinting, rules engine, sanctions & forensics.
Reads real SQL FlaggedTransaction, SanctionsScreening, and Transaction records alongside
admin-managed fraud configuration stored via AdminSettingsService.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
import logging

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession as Session

from admin_settings_service import AdminSettingsService
from deps import get_current_admin_user, get_db
from rbac import require_permission
from fraud_detection_service import (
    BehavioralAnalyzer,
    FraudDetectionEngine,
    RiskScorer,
    TransactionValidator,
)
from models import AuditLog, DeviceFingerprint, FlaggedTransaction, Transaction, User

log = logging.getLogger(__name__)
router = APIRouter(
    prefix="/api/v1/fraud",
    tags=["fraud-detection"],
    dependencies=[Depends(get_current_admin_user)],
)

_BLOCKED_DB_KEY = "fraud:blocked_transactions"
_DEVICES_DB_KEY = "fraud:devices"
_RULES_DB_KEY = "fraud:rules"
_SANCTIONS_DB_KEY = "fraud:sanctions_matches"


async def _load_fraud_list(db: Session, key: str) -> List[Dict[str, Any]]:
    data = await AdminSettingsService.get_json_setting(db, key, [])
    return data if isinstance(data, list) else []


async def _save_fraud_list(db: Session, key: str, items: List[Dict[str, Any]]) -> None:
    await AdminSettingsService.set_json_setting(db, key, items, is_secret=False)


def _risk_level_to_score(level: Optional[str]) -> int:
    lvl = (level or "medium").lower()
    if lvl in ("critical", "severe"):
        return 95
    if lvl == "high":
        return 82
    if lvl == "medium":
        return 58
    if lvl == "low":
        return 28
    return 50


def _infer_threat_type(reason: Optional[str]) -> str:
    txt = (reason or "").lower()
    if "sanction" in txt or "ofac" in txt or "pep" in txt:
        return "sanctions"
    if "device" in txt or "fingerprint" in txt or "ip" in txt:
        return "device"
    if "veloc" in txt or "burst" in txt or "limit" in txt:
        return "velocity"
    return "behavior"


async def _load_merged_blocked(db: Session) -> List[Dict[str, Any]]:
    """Combine admin-stored fraud items with real SQL FlaggedTransaction rows."""
    stored = await _load_fraud_list(db, _BLOCKED_DB_KEY)
    seen_ids = {str(item.get("id")) for item in stored if item.get("id") is not None}
    merged = list(stored)

    try:
        rows = (
            await db.execute(
                select(FlaggedTransaction, Transaction, User)
                .outerjoin(Transaction, Transaction.id == FlaggedTransaction.transaction_id)
                .outerjoin(User, User.id == FlaggedTransaction.user_id)
                .order_by(FlaggedTransaction.created_at.desc())
                .limit(200)
            )
        ).all()
        for ft, txn, user in rows:
            item_id = txn.reference_number if (txn and txn.reference_number) else f"FLAG-{ft.id}"
            if str(item_id) in seen_ids:
                continue
            seen_ids.add(str(item_id))
            st_raw = (ft.status or "pending").lower()
            mapped_status = (
                "cleared"
                if st_raw in ("cleared", "approved", "resolved")
                else ("under_review" if st_raw in ("pending", "review", "under_review") else "blocked")
            )
            created_iso = ft.created_at.isoformat() if ft.created_at else None
            merged.append(
                {
                    "id": item_id,
                    "flagged_db_id": ft.id,
                    "transaction_db_id": ft.transaction_id,
                    "user_id": ft.user_id,
                    "user_email": user.email if user else None,
                    "amount": float(txn.amount or 0) if txn else 0.0,
                    "threat_type": _infer_threat_type(ft.reason),
                    "risk_score": _risk_level_to_score(ft.risk_level),
                    "reason": ft.reason or "Flagged by automated risk monitoring",
                    "blocked_at": created_iso,
                    "blocked_date": created_iso,
                    "status": mapped_status,
                    "source": "sql_flagged_transactions",
                }
            )
    except Exception as exc:
        log.debug("Could not load SQL FlaggedTransaction rows: %s", exc)

    return merged


async def _load_merged_devices(db: Session) -> List[Dict[str, Any]]:
    """Combine admin-managed device trust records with SQL DeviceFingerprint rows."""
    stored = await _load_fraud_list(db, _DEVICES_DB_KEY)
    seen_ids = {str(d.get("id") or d.get("device_id")) for d in stored if d.get("id") or d.get("device_id")}
    merged = list(stored)

    try:
        rows = (
            await db.execute(
                select(DeviceFingerprint, User)
                .outerjoin(User, User.id == DeviceFingerprint.user_id)
                .order_by(DeviceFingerprint.last_used.desc())
                .limit(200)
            )
        ).all()
        for df, user in rows:
            dev_id = str(df.device_id)
            if dev_id in seen_ids:
                continue
            seen_ids.add(dev_id)
            last_iso = df.last_used.isoformat() if df.last_used else (df.created_at.isoformat() if df.created_at else None)
            merged.append(
                {
                    "id": dev_id,
                    "device_id": dev_id,
                    "user_id": df.user_id,
                    "user_email": user.email if user else None,
                    "device_type": (df.user_agent or "Browser Session")[:60],
                    "browser": (df.user_agent or "Browser Session")[:60],
                    "ip_address": df.ip_address or "",
                    "location": "Tracked Session",
                    "last_seen": last_iso,
                    "last_active": last_iso,
                    "status": "trusted",
                    "risk_level": "low",
                    "source": "sql_device_fingerprints",
                }
            )
    except Exception as exc:
        log.debug("Could not load SQL DeviceFingerprint rows: %s", exc)

    return merged


async def _load_merged_sanctions(db: Session) -> List[Dict[str, Any]]:
    """Combine admin-stored sanctions items with real SQL SanctionsScreening matches."""
    stored = await _load_fraud_list(db, _SANCTIONS_DB_KEY)
    seen_ids = {str(item.get("id")) for item in stored if item.get("id") is not None}
    merged = list(stored)

    try:
        from models_priority_3 import SanctionsScreening

        rows = (
            await db.execute(
                select(SanctionsScreening)
                .where(SanctionsScreening.match_found == True)  # noqa: E712
                .order_by(SanctionsScreening.screening_date.desc())
                .limit(200)
            )
        ).scalars().all()
        for sc in rows:
            item_id = f"SCR-{sc.id}"
            if item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            merged.append(
                {
                    "id": item_id,
                    "screening_db_id": sc.id,
                    "matched_name": sc.name,
                    "user_name": sc.name,
                    "sanctions_list": sc.database,
                    "sanction_list": sc.database,
                    "match_score": float(sc.confidence_score or 0),
                    "detected_at": sc.screening_date.isoformat() if sc.screening_date else None,
                    "detection_date": sc.screening_date.isoformat() if sc.screening_date else None,
                    "action_taken": "Pending Review",
                    "status": "Pending Review",
                    "notes": sc.notes,
                    "source": "sql_sanctions_screening",
                }
            )
    except Exception as exc:
        log.debug("Could not load SQL SanctionsScreening rows: %s", exc)

    return merged


async def _write_audit(
    db: Session,
    admin_id: int,
    action_type: str,
    details: str,
    user_id: Optional[int] = None,
) -> None:
    try:
        db.add(
            AuditLog(
                admin_id=admin_id,
                user_id=user_id if user_id is not None else admin_id,
                action_type=action_type,
                details=details,
            )
        )
        await db.commit()
    except Exception as exc:
        log.warning("Audit log write failed (%s): %s", action_type, exc)
        await db.rollback()


@router.get("/summary")
async def fraud_summary(db: Session = Depends(get_db)):
    """Get real computed fraud summary metrics and chart series (zero fabricated numbers)."""
    blocked_store = await _load_merged_blocked(db)
    devices_store = await _load_merged_devices(db)
    rules_store = await _load_fraud_list(db, _RULES_DB_KEY)
    sanctions_store = await _load_merged_sanctions(db)

    active_blocked = [t for t in blocked_store if (t.get("status") or "").lower() in ("blocked", "under_review")]
    blocked_amt = sum(float(t.get("amount") or 0) for t in active_blocked)
    flagged_devs = len([d for d in devices_store if (d.get("status") or "").lower() in ("suspicious", "blocked")])
    sanctions_cnt = len([s for s in sanctions_store if (s.get("action_taken") or s.get("status") or "").lower() != "cleared"])
    active_rules_cnt = len([r for r in rules_store if r.get("enabled", True)])
    rules_trig_24h = sum(int(r.get("triggered_24h") or 0) for r in rules_store)

    scores = [float(t.get("risk_score")) for t in blocked_store if t.get("risk_score") is not None]
    avg_risk = round(sum(scores) / len(scores), 1) if scores else 0.0

    dist_map = {"velocity": 0, "behavior": 0, "sanctions": 0, "device": 0}
    for t in blocked_store:
        tt = (t.get("threat_type") or "behavior").lower()
        if tt in dist_map:
            dist_map[tt] += 1

    now_utc = datetime.now(timezone.utc).date()
    day_buckets = [(now_utc - timedelta(days=i)) for i in range(6, -1, -1)]
    day_counts = {d: 0 for d in day_buckets}
    for t in blocked_store:
        raw_dt = t.get("blocked_at") or t.get("blocked_date")
        if not raw_dt:
            continue
        try:
            dt_val = datetime.fromisoformat(str(raw_dt).replace("Z", "+00:00")).date()
            if dt_val in day_counts:
                day_counts[dt_val] += 1
        except ValueError:
            continue

    return {
        "success": True,
        "threats_detected": len(blocked_store) + flagged_devs,
        "blocked_today": len(active_blocked),
        "blocked_amount": round(blocked_amt, 2),
        "flagged_devices": flagged_devs,
        "flagged_users": len(active_blocked) + flagged_devs,
        "active_rules": active_rules_cnt,
        "rules_triggered_24h": rules_trig_24h,
        "sanctions_matches": sanctions_cnt,
        "total_transactions": len(blocked_store),
        "flagged_transactions": len(blocked_store),
        "blocked_transactions": len(active_blocked),
        "high_risk_alerts": len(active_blocked) + sanctions_cnt,
        "average_risk_score": avg_risk,
        "threat_distribution": [
            dist_map["velocity"],
            dist_map["behavior"],
            dist_map["sanctions"],
            dist_map["device"],
        ],
        "blocked_7d": {
            "labels": [d.strftime("%a") for d in day_buckets],
            "counts": [day_counts[d] for d in day_buckets],
        },
    }


@router.get("/blocked-transactions")
async def get_blocked_transactions(
    limit: int = Query(20, ge=1, le=200),
    skip: int = Query(0, ge=0),
    risk_score_min: float = Query(0, ge=0),
    threat_type: Optional[str] = Query(None),
    country: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """Get blocked and flagged transactions with filtering and pagination."""
    items = await _load_merged_blocked(db)
    if risk_score_min and float(risk_score_min) > 0:
        items = [t for t in items if float(t.get("risk_score") or 0) >= float(risk_score_min)]
    if threat_type and threat_type.strip():
        tt = threat_type.strip().lower()
        items = [t for t in items if (t.get("threat_type") or "").lower() == tt]
    if country and country.strip():
        cc = country.strip().lower()
        items = [
            t
            for t in items
            if (t.get("country_code") or "").lower() == cc or cc in (t.get("country") or "").lower()
        ]
    if status and status.strip():
        st = status.strip().lower()
        items = [t for t in items if (t.get("status") or "").lower() == st]

    total = len(items)
    paged = items[skip : skip + limit]
    return {
        "success": True,
        "data": paged,
        "transactions": paged,
        "total": total,
        "limit": limit,
        "skip": skip,
    }


@router.post("/blocked-transactions")
async def create_or_update_blocked_transaction(
    payload: Dict[str, Any] = Body(default={}),
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("fraud:manage")),
):
    """Block a transaction or update an existing blocked/flagged transaction's status."""
    blocked_store = await _load_fraud_list(db, _BLOCKED_DB_KEY)
    txn_id = str(payload.get("transaction_id") or payload.get("id") or "").strip()
    if not txn_id:
        raise HTTPException(status_code=400, detail="transaction_id is required")

    threat_type = (payload.get("threat_type") or "velocity").strip().lower()
    reason = (payload.get("reason") or payload.get("notes") or "Manual administrative fraud review").strip()
    action = (payload.get("action") or "block").strip().lower()
    new_status = "cleared" if action in ("unblock", "clear", "release") else "blocked"
    now_iso = datetime.now(timezone.utc).isoformat()

    # Sync real SQL FlaggedTransaction row if applicable
    real_txn = None
    real_user = None
    if txn_id.startswith("FLAG-"):
        try:
            ft_id = int(txn_id.split("FLAG-", 1)[1])
            ft = await db.get(FlaggedTransaction, ft_id)
            if ft:
                ft.status = "cleared" if new_status == "cleared" else "blocked"
                ft.reason = reason
                db.add(ft)
                await db.commit()
                if ft.transaction_id:
                    real_txn = await db.get(Transaction, ft.transaction_id)
                if ft.user_id:
                    real_user = await db.get(User, ft.user_id)
        except Exception:
            await db.rollback()
    else:
        q = select(Transaction).where(Transaction.reference_number == txn_id)
        real_txn = (await db.execute(q)).scalar_one_or_none()
        if not real_txn and txn_id.isdigit():
            real_txn = await db.get(Transaction, int(txn_id))
        if real_txn and real_txn.user_id:
            real_user = await db.get(User, real_txn.user_id)

    existing = next((t for t in blocked_store if str(t.get("id")) == txn_id), None)
    if existing:
        existing["status"] = new_status
        if payload.get("threat_type"):
            existing["threat_type"] = threat_type
        if reason:
            existing["reason"] = reason
        existing["updated_at"] = now_iso
        existing["reviewed_by"] = current_admin.id
        target = existing
    else:
        target = {
            "id": txn_id,
            "transaction_db_id": real_txn.id if real_txn else None,
            "user_id": payload.get("user_id") or (real_txn.user_id if real_txn else None),
            "user_email": payload.get("user_email") or (real_user.email if real_user else None),
            "amount": float(payload["amount"]) if payload.get("amount") is not None else (float(real_txn.amount or 0) if real_txn else 0.0),
            "threat_type": threat_type,
            "risk_score": int(payload.get("risk_score") or (85 if new_status == "blocked" else 20)),
            "reason": reason,
            "blocked_at": now_iso,
            "blocked_date": now_iso,
            "status": new_status,
            "reviewed_by": current_admin.id,
        }
        blocked_store.insert(0, target)
    await _save_fraud_list(db, _BLOCKED_DB_KEY, blocked_store)

    await _write_audit(
        db,
        admin_id=current_admin.id,
        user_id=target.get("user_id"),
        action_type=f"FRAUD_TXN_{new_status.upper()}",
        details=f"Transaction {txn_id} marked as {new_status} ({threat_type}): {reason}",
    )
    return {"success": True, "transaction": target, "status": new_status}


@router.post("/blocked-transactions/{txn_id}/action")
async def review_blocked_transaction_action(
    txn_id: str,
    payload: Dict[str, Any] = Body(default={}),
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin_user),
):
    """Unblock/clear or confirm block on a specific flagged transaction."""
    payload["transaction_id"] = txn_id
    return await create_or_update_blocked_transaction(payload=payload, db=db, current_admin=current_admin)


@router.get("/devices")
async def get_fraud_devices(
    limit: int = Query(20, ge=1, le=200),
    skip: int = Query(0, ge=0),
    status: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    _perm=Depends(require_permission("fraud:view")),
):
    """Get tracked devices for fraud inspection (SQL + admin overrides)."""
    items = await _load_merged_devices(db)
    if status and status.strip():
        st = status.strip().lower()
        items = [d for d in items if (d.get("status") or "").lower() == st]
    total = len(items)
    paged = items[skip : skip + limit]
    return {"success": True, "data": paged, "devices": paged, "total": total, "limit": limit, "skip": skip}


@router.post("/devices/{device_id}/flag")
@router.put("/devices/{device_id}/flag")
async def flag_fraud_device(
    device_id: str,
    payload: Dict[str, Any] = Body(default={}),
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("fraud:manage")),
):
    """Update device trust status (trusted, suspicious, blocked)."""
    new_status = (payload.get("status") or "suspicious").strip().lower()
    if new_status not in ("trusted", "suspicious", "blocked"):
        raise HTTPException(status_code=400, detail="status must be trusted, suspicious, or blocked")
    reason = (payload.get("reason") or "Flagged by fraud analyst").strip()
    risk_lvl = "high" if new_status == "blocked" else ("medium" if new_status == "suspicious" else "low")
    now_iso = datetime.now(timezone.utc).isoformat()

    devices_store = await _load_fraud_list(db, _DEVICES_DB_KEY)
    dev = next((d for d in devices_store if str(d.get("id")) == str(device_id)), None)
    if dev:
        dev["status"] = new_status
        dev["risk_level"] = risk_lvl
        dev["last_seen"] = now_iso
        dev["last_active"] = now_iso
        dev["flag_reason"] = reason
    else:
        dev = {
            "id": device_id,
            "device_id": device_id,
            "user_email": payload.get("user_email") or "",
            "device_type": payload.get("device_type") or "Browser Session",
            "browser": payload.get("browser") or "Browser Session",
            "ip_address": payload.get("ip_address") or "",
            "location": payload.get("location") or "Unknown",
            "last_seen": now_iso,
            "last_active": now_iso,
            "status": new_status,
            "risk_level": risk_lvl,
            "flag_reason": reason,
        }
        devices_store.insert(0, dev)
    await _save_fraud_list(db, _DEVICES_DB_KEY, devices_store)

    await _write_audit(
        db,
        admin_id=current_admin.id,
        action_type="FRAUD_DEVICE_STATUS_UPDATED",
        details=f"Device {device_id} set to '{new_status}'. Reason: {reason}",
    )
    return {
        "success": True,
        "device_id": device_id,
        "status": new_status,
        "device": dev,
        "message": f"Device {device_id} updated to {new_status}",
    }


@router.get("/rules")
async def get_fraud_rules(limit: int = Query(50, ge=1, le=200), skip: int = Query(0, ge=0), db: Session = Depends(get_db)):
    """Get active fraud detection rules."""
    rules_store = await _load_fraud_list(db, _RULES_DB_KEY)
    paged = rules_store[skip : skip + limit]
    return {"success": True, "rules": paged, "total": len(rules_store)}


@router.post("/rules")
async def create_fraud_rule(
    payload: Dict[str, Any] = Body(default={}),
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin_user),
):
    """Create a new fraud detection rule."""
    name = (payload.get("name") or payload.get("rule_name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Rule name is required")
    raw_type = (payload.get("threat_type") or payload.get("trigger_type") or "velocity").strip().lower()
    type_map = {
        "velocity_check": "velocity",
        "amount_threshold": "velocity",
        "transaction_count": "velocity",
        "geographic_anomaly": "behavior",
        "device_change": "device",
    }
    threat_type = type_map.get(raw_type, raw_type if raw_type in ("velocity", "behavior", "sanctions", "device") else "velocity")
    threshold = float(payload.get("threshold") or 75)
    action = (payload.get("action") or "block").strip().lower()
    mode = (payload.get("mode") or "production").strip().lower()
    enabled = bool(payload.get("enabled", True))
    description = (payload.get("description") or payload.get("trigger_condition") or f"Trigger: {raw_type} >= {threshold}").strip()
    now_iso = datetime.now(timezone.utc).isoformat()

    rules_store = await _load_fraud_list(db, _RULES_DB_KEY)
    existing_nums = [
        int(str(r.get("id", "")).rsplit("-", 1)[-1])
        for r in rules_store
        if str(r.get("id", "")).rsplit("-", 1)[-1].isdigit()
    ]
    next_num = (max(existing_nums) + 1) if existing_nums else 1
    new_rule = {
        "id": f"RULE-{threat_type[:3].upper()}-{next_num:02d}",
        "name": name,
        "rule_name": name,
        "threat_type": threat_type,
        "trigger_type": raw_type,
        "threshold": threshold,
        "action": action,
        "mode": mode,
        "triggered_24h": 0,
        "matches_24h": 0,
        "status": "active" if enabled else "paused",
        "enabled": enabled,
        "is_active": enabled,
        "description": description,
        "trigger_condition": description,
        "last_modified": now_iso,
        "updated_by": current_admin.id,
    }
    rules_store.append(new_rule)
    await _save_fraud_list(db, _RULES_DB_KEY, rules_store)

    await _write_audit(
        db,
        admin_id=current_admin.id,
        action_type="FRAUD_RULE_CREATED",
        details=f"Created fraud rule '{name}' ({threat_type}, mode={mode}, threshold>={threshold}, action={action})",
    )
    return {"success": True, "rule": new_rule, "rules": rules_store}


@router.put("/rules/{rule_id}")
@router.post("/rules/{rule_id}")
async def update_fraud_rule(
    rule_id: str,
    payload: Dict[str, Any] = Body(default={}),
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin_user),
):
    """Update or toggle an existing fraud rule."""
    rules_store = await _load_fraud_list(db, _RULES_DB_KEY)
    rule = next((r for r in rules_store if str(r.get("id")) == str(rule_id)), None)
    if not rule:
        raise HTTPException(status_code=404, detail="Fraud rule not found")

    name = payload.get("name") or payload.get("rule_name")
    if name:
        rule["name"] = str(name).strip()
        rule["rule_name"] = rule["name"]
    raw_type = payload.get("threat_type") or payload.get("trigger_type")
    if raw_type:
        rt = str(raw_type).strip().lower()
        type_map = {
            "velocity_check": "velocity",
            "amount_threshold": "velocity",
            "transaction_count": "velocity",
            "geographic_anomaly": "behavior",
            "device_change": "device",
        }
        rule["trigger_type"] = rt
        rule["threat_type"] = type_map.get(rt, rt if rt in ("velocity", "behavior", "sanctions", "device") else "velocity")
    if "threshold" in payload and payload["threshold"] is not None:
        rule["threshold"] = float(payload["threshold"])
    if "action" in payload and payload["action"]:
        rule["action"] = str(payload["action"]).strip().lower()
    if "mode" in payload and payload["mode"]:
        rule["mode"] = str(payload["mode"]).strip().lower()
    desc = payload.get("description") if "description" in payload else payload.get("trigger_condition")
    if desc is not None:
        rule["description"] = str(desc).strip()
        rule["trigger_condition"] = rule["description"]
    if "status" in payload and payload["status"]:
        rule["status"] = str(payload["status"]).strip().lower()
        rule["enabled"] = rule["status"] == "active"
        rule["is_active"] = rule["enabled"]
    elif "enabled" in payload:
        rule["enabled"] = bool(payload["enabled"])
        rule["is_active"] = rule["enabled"]
        rule["status"] = "active" if rule["enabled"] else "paused"
    rule["last_modified"] = datetime.now(timezone.utc).isoformat()
    rule["updated_by"] = current_admin.id

    await _save_fraud_list(db, _RULES_DB_KEY, rules_store)
    await _write_audit(
        db,
        admin_id=current_admin.id,
        action_type="FRAUD_RULE_UPDATED",
        details=f"Updated fraud rule {rule_id} (status={rule.get('status')}, threshold={rule.get('threshold')})",
    )
    return {"success": True, "rule": rule, "rules": rules_store}


@router.delete("/rules/{rule_id}")
async def delete_fraud_rule(
    rule_id: str,
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("fraud:manage")),
):
    """Delete a fraud detection rule."""
    rules_store = await _load_fraud_list(db, _RULES_DB_KEY)
    new_rules = [r for r in rules_store if str(r.get("id")) != str(rule_id)]
    if len(new_rules) == len(rules_store):
        raise HTTPException(status_code=404, detail="Fraud rule not found")
    await _save_fraud_list(db, _RULES_DB_KEY, new_rules)
    await _write_audit(
        db,
        admin_id=current_admin.id,
        action_type="FRAUD_RULE_DELETED",
        details=f"Deleted fraud rule {rule_id}",
    )
    return {"success": True, "deleted": rule_id, "rules": new_rules}


@router.get("/sanctions")
async def get_fraud_sanctions(
    limit: int = Query(20, ge=1, le=200),
    skip: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """Get sanctions screening matches from SQL + admin fraud store."""
    sanctions_store = await _load_merged_sanctions(db)
    total = len(sanctions_store)
    paged = sanctions_store[skip : skip + limit]
    return {
        "success": True,
        "matches": paged,
        "checks": paged,
        "total": total,
        "limit": limit,
        "skip": skip,
    }


@router.post("/sanctions/{match_id}/review")
async def review_fraud_sanctions_match(
    match_id: str,
    payload: Dict[str, Any] = Body(default={}),
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("fraud:manage")),
):
    """Record analyst decision (blocked, cleared, Pending Review) on a sanctions match."""
    decision = (payload.get("action_taken") or payload.get("decision") or "blocked").strip()
    notes = (payload.get("notes") or "Reviewed by compliance officer").strip()
    now_iso = datetime.now(timezone.utc).isoformat()

    sanctions_store = await _load_fraud_list(db, _SANCTIONS_DB_KEY)
    match = next((m for m in sanctions_store if str(m.get("id")) == str(match_id)), None)
    if match:
        match["action_taken"] = decision
        match["status"] = decision
        match["notes"] = notes
        match["reviewed_at"] = now_iso
        match["reviewed_by"] = current_admin.id
    else:
        match = {
            "id": match_id,
            "action_taken": decision,
            "status": decision,
            "notes": notes,
            "reviewed_at": now_iso,
            "reviewed_by": current_admin.id,
        }
        sanctions_store.insert(0, match)
    await _save_fraud_list(db, _SANCTIONS_DB_KEY, sanctions_store)

    await _write_audit(
        db,
        admin_id=current_admin.id,
        action_type="FRAUD_SANCTIONS_REVIEWED",
        details=f"Sanctions match {match_id} marked as '{decision}': {notes}",
    )
    return {"success": True, "match_id": match_id, "action_taken": decision, "match": match}


@router.get("/forensics/{txn_id}")
async def get_fraud_forensics(txn_id: str, db: Session = Depends(get_db)):
    """Get forensics telemetry including real SQL velocity counts for a flagged/blocked transaction."""
    blocked_store = await _load_merged_blocked(db)
    txn = next((t for t in blocked_store if str(t.get("id")) == str(txn_id)), None)
    if not txn:
        raise HTTPException(status_code=404, detail=f"Transaction '{txn_id}' not found in fraud store")

    risk_score = int(txn.get("risk_score") or 0)
    user_id = txn.get("user_id")
    v5 = v60 = v1440 = 0
    if user_id:
        try:
            now_dt = datetime.now(timezone.utc)
            v5 = int(await db.scalar(select(func.count(Transaction.id)).where(Transaction.user_id == int(user_id), Transaction.created_at >= now_dt - timedelta(minutes=5))) or 0)
            v60 = int(await db.scalar(select(func.count(Transaction.id)).where(Transaction.user_id == int(user_id), Transaction.created_at >= now_dt - timedelta(minutes=60))) or 0)
            v1440 = int(await db.scalar(select(func.count(Transaction.id)).where(Transaction.user_id == int(user_id), Transaction.created_at >= now_dt - timedelta(minutes=1440))) or 0)
        except Exception:
            pass

    vel_risk = "HIGH" if v5 >= 5 or v60 >= 15 else ("MEDIUM" if v60 >= 5 or v1440 >= 20 else "LOW")
    return {
        "success": True,
        "transaction_id": txn_id,
        "device_id": txn.get("device_id"),
        "browser": txn.get("browser"),
        "os": txn.get("os"),
        "device_risk_level": "HIGH" if risk_score >= 75 else ("MEDIUM" if risk_score >= 40 else "LOW"),
        "ip_address": txn.get("ip_address"),
        "city": txn.get("city"),
        "country": txn.get("country"),
        "isp": txn.get("isp"),
        "vpn_detected": bool(txn.get("vpn_detected", False)),
        "typing_confidence": txn.get("typing_confidence"),
        "mouse_confidence": txn.get("mouse_confidence"),
        "login_anomaly": bool(txn.get("login_anomaly", False)),
        "overall_anomaly_score": risk_score,
        "velocity_5min": v5,
        "velocity_60min": v60,
        "velocity_1440min": v1440,
        "velocity_risk_level": vel_risk,
        "risk_score": risk_score,
        "threat_type": txn.get("threat_type"),
        "status": txn.get("status"),
        "reason": txn.get("reason"),
    }


@router.get("/audit-log")
async def get_fraud_audit_log(limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)):
    """Get fraud detection audit log."""
    try:
        res = await db.execute(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit))
        logs = res.scalars().all()
        return {
            "success": True,
            "logs": [
                {
                    "id": l.id,
                    "admin_id": getattr(l, "admin_id", None),
                    "action": getattr(l, "action_type", None) or getattr(l, "action", "FRAUD_EVENT"),
                    "details": l.details,
                    "timestamp": l.created_at.isoformat() if getattr(l, "created_at", None) else None,
                }
                for l in logs
            ],
            "total": len(logs),
        }
    except Exception:
        return {"success": True, "logs": [], "total": 0}


@router.post("/audit-log")
async def post_fraud_audit_log(
    payload: dict = Body(default={}),
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin_user),
):
    """Record a fraud detection audit log event."""
    await _write_audit(
        db,
        admin_id=current_admin.id,
        action_type=str(payload.get("action") or "FRAUD_AUDIT_EVENT"),
        details=str(payload.get("details") or payload),
    )
    return {"success": True, "logged": True}


@router.post("/detect")
async def detect_fraud(transaction: Dict, db: Session = Depends(get_db)):
    """Detect fraud in transaction."""
    result = await FraudDetectionEngine.detect_anomalies(db, transaction)
    risk = await FraudDetectionEngine.calculate_risk_score(db, transaction)
    return {
        "success": True,
        "detection": result,
        "risk_assessment": risk,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/validate-transaction")
async def validate_transaction(transaction: Dict, db: Session = Depends(get_db)):
    """Validate transaction in real-time."""
    validation = await TransactionValidator.validate_transaction(db, transaction)
    score = await RiskScorer.score_transaction(db, transaction)
    return {
        "success": True,
        "validation": validation,
        "score": score,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/risk-score/{user_id}")
async def get_risk_score(user_id: int, db: Session = Depends(get_db)):
    """Get user risk score."""
    result = await RiskScorer.score_user(db, user_id)
    return {"success": True, "risk_score": result, "timestamp": datetime.now(timezone.utc).isoformat()}


@router.get("/patterns")
async def get_fraud_patterns(db: Session = Depends(get_db)):
    """Get detected fraud patterns."""
    return await FraudDetectionEngine.get_fraud_patterns(db)


@router.post("/train-model")
async def train_model(training_data: list, db: Session = Depends(get_db)):
    """Retrain ML model."""
    result = await FraudDetectionEngine.train_ml_model(db, training_data)
    return {"success": True, "model_training": result, "timestamp": datetime.now(timezone.utc).isoformat()}


@router.get("/anomalies")
async def list_anomalies(time_period: str = Query("24h"), db: Session = Depends(get_db)):
    """List detected anomalies."""
    blocked_store = await _load_merged_blocked(db)
    return {
        "success": True,
        "anomalies": blocked_store,
        "count": len(blocked_store),
        "period": time_period,
    }


@router.get("/report/{time_period}")
async def fraud_report(time_period: str, db: Session = Depends(get_db)):
    """Generate fraud report."""
    return await RiskScorer.generate_risk_report(db, time_period)


@router.post("/update-rules")
async def update_rules(
    rules: list,
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin_user),
):
    """Persist bulk fraud detection rules update."""
    sanitized = [r for r in rules if isinstance(r, dict)]
    await _save_fraud_list(db, _RULES_DB_KEY, sanitized)
    await _write_audit(
        db,
        admin_id=current_admin.id,
        action_type="FRAUD_RULES_BULK_UPDATED",
        details=f"Persisted {len(sanitized)} fraud detection rule(s)",
    )
    return {"success": True, "rules_updated": len(sanitized), "timestamp": datetime.now(timezone.utc).isoformat()}


@router.get("/dashboard")
async def fraud_dashboard(db: Session = Depends(get_db)):
    """Get fraud detection dashboard."""
    return await fraud_summary(db=db)


@router.post("/user-profile/{user_id}")
async def build_user_profile(user_id: int, db: Session = Depends(get_db)):
    """Build user behavioral profile."""
    result = await BehavioralAnalyzer.build_behavioral_profile(db, user_id)
    return {"success": True, "profile": result.get("profile", {}), "timestamp": datetime.now(timezone.utc).isoformat()}
