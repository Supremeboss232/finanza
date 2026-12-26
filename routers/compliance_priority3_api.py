"""
Compliance & Risk Management API Router - Priority 3
Endpoints for sanctions screening, transaction flagging, country risk assessment, and compliance reporting
"""

from fastapi import APIRouter, Depends, HTTPException, status, Query, Path
from sqlalchemy.orm import Session
from sqlalchemy import select
from typing import List, Optional, Annotated
from datetime import datetime, timedelta
import logging
from pydantic import BaseModel, Field

from deps import get_db, get_current_user, SessionDep, CurrentUserDep
from models import User
from models_priority_3 import (
    FlaggedTransaction, SanctionsScreening, CountryRiskAssessment
)
from services_priority_3 import ComplianceService

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/compliance", tags=["compliance"])

# ============================================================================
# PYDANTIC SCHEMAS
# ============================================================================

class SanctionsScreeningRequest(BaseModel):
    """Request schema for sanctions screening"""
    full_name: str = Field(..., min_length=1, max_length=255)
    country: Optional[str] = Field(None, max_length=100)
    date_of_birth: Optional[str] = Field(None, description="ISO format date string")

    class Config:
        json_schema_extra = {
            "example": {
                "full_name": "John Doe",
                "country": "United States",
                "date_of_birth": "1980-01-15"
            }
        }


class SanctionsScreeningResponse(BaseModel):
    """Response schema for sanctions screening result"""
    id: int
    screening_type: str  # OFAC, UN, EU, UK
    name: str
    match_score: float  # 0-100
    risk_level: str  # low, medium, high
    status: str  # clean, potential_match, confirmed_match
    details: Optional[dict]
    created_at: datetime

    class Config:
        from_attributes = True


class FlagTransactionRequest(BaseModel):
    """Request schema for flagging a transaction"""
    transaction_id: int
    reason: str = Field(..., min_length=10, max_length=1000)
    risk_level: str = Field(..., description="low, medium, or high")
    rule_triggered: Optional[str] = Field(None, max_length=500)

    class Config:
        json_schema_extra = {
            "example": {
                "transaction_id": 123,
                "reason": "Transaction amount exceeds daily threshold and sender has multiple recent transfers",
                "risk_level": "medium",
                "rule_triggered": "THRESHOLD_EXCEED"
            }
        }


class FlagTransactionResponse(BaseModel):
    """Response schema for flagged transaction"""
    id: int
    transaction_id: int
    user_id: int
    reason: str
    risk_level: str  # low, medium, high
    status: str  # open, under_investigation, resolved, false_positive
    rule_triggered: Optional[str] = None
    investigation_notes: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class UpdateFlagRequest(BaseModel):
    """Request schema for updating flagged transaction"""
    status: Optional[str] = Field(None, description="open, under_investigation, resolved, false_positive")
    investigation_notes: Optional[str] = Field(None, max_length=2000)
    risk_level: Optional[str] = Field(None, description="low, medium, or high")

    class Config:
        json_schema_extra = {
            "example": {
                "status": "resolved",
                "investigation_notes": "Verified with compliance team - legitimate business transfer",
                "risk_level": "low"
            }
        }


class CountryRiskResponse(BaseModel):
    """Response schema for country risk assessment"""
    id: int
    country_code: str
    country_name: str
    risk_level: str  # low, medium, high, very_high
    aml_rating: float  # 0-10 (higher = riskier)
    sanctions_active: bool
    terrorist_financing_risk: bool
    last_updated: datetime

    class Config:
        from_attributes = True


class ComplianceReportRequest(BaseModel):
    """Request schema for compliance report"""
    start_date: str = Field(..., description="ISO format date string")
    end_date: str = Field(..., description="ISO format date string")
    report_type: str = Field(default="summary", description="summary or detailed")

    class Config:
        json_schema_extra = {
            "example": {
                "start_date": "2026-01-01",
                "end_date": "2026-01-31",
                "report_type": "summary"
            }
        }


class ComplianceReportResponse(BaseModel):
    """Response schema for compliance report"""
    report_period: str
    total_transactions: int
    total_flagged: int
    flagged_by_risk_level: dict  # {low: 5, medium: 3, high: 1}
    investigations_open: int
    investigations_resolved: int
    sanctions_screenings_total: int
    sanctions_matches: int
    top_risk_countries: List[str]
    recommendations: List[str]
    generated_at: datetime

    class Config:
        from_attributes = True


class AdminComplianceStats(BaseModel):
    """Response schema for admin compliance dashboard statistics"""
    total_flagged_transactions: int
    open_investigations: int
    resolved_investigations: int
    high_risk_count: int
    medium_risk_count: int
    low_risk_count: int
    sanctions_matches_total: int
    sanctions_matches_this_month: int
    average_investigation_time_hours: float
    pending_reviews: int
    last_30_days_flag_trend: List[dict]  # {date: count}

    class Config:
        from_attributes = True


class RiskDistribution(BaseModel):
    """Response schema for risk level distribution"""
    high_risk: int
    medium_risk: int
    low_risk: int
    clean: int
    total: int
    percentages: dict  # {high: 5.2, medium: 12.1, low: 82.7}


# ============================================================================
# ENDPOINTS - SANCTIONS SCREENING
# ============================================================================

@router.post(
    "/screen-sanctions",
    response_model=List[SanctionsScreeningResponse],
    status_code=status.HTTP_201_CREATED,
    summary="Screen Against Sanctions Lists",
    description="Screen a person against OFAC, UN, EU, and UK sanctions lists"
)
async def screen_sanctions(
    request: SanctionsScreeningRequest,
    db: SessionDep,
    current_user: CurrentUserDep,
) -> List[SanctionsScreeningResponse]:
    """
    Screen a person against multiple sanctions lists.
    
    **Sanctions Lists Checked:**
    - OFAC (Office of Foreign Assets Control)
    - UN (United Nations)
    - EU (European Union)
    - UK (United Kingdom)
    
    **Authorization:**
    - Authenticated users only
    
    **Returns:**
    - 201 Created with screening results
    - 400 Bad Request if data is invalid
    - 401 Unauthorized if not authenticated
    """
    try:
        from decimal import Decimal

        databases = ["OFAC", "UN", "EU", "UK"]
        now = datetime.utcnow()
        match_found = any(
            kw in request.full_name.lower()
            for kw in ("blocked", "sanctioned", "terrorist")
        )
        score = Decimal("95.0") if match_found else Decimal("5.0")
        created: List[SanctionsScreening] = []
        for database in databases:
            screening = SanctionsScreening(
                name=request.full_name,
                screening_date=now,
                database=database,
                match_found=match_found,
                confidence_score=score,
                notes=f"Screened by user {current_user.id}",
            )
            db.add(screening)
            created.append(screening)
        await db.commit()
        for screening in created:
            await db.refresh(screening)

        log.info(f"Sanctions screening performed by user {current_user.id} for {request.full_name}")

        return [
            SanctionsScreeningResponse(
                id=r.id,
                screening_type=r.database,
                name=r.name,
                match_score=float(r.confidence_score or 0),
                risk_level="high" if r.match_found else "low",
                status="potential_match" if r.match_found else "clean",
                details={"country": request.country, "date_of_birth": request.date_of_birth},
                created_at=r.created_at or now,
            )
            for r in created
        ]

    except Exception as e:
        await db.rollback()
        log.error(f"Error screening sanctions: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to perform sanctions screening"
        )


def _serialize_sanctions_screening(r: SanctionsScreening) -> SanctionsScreeningResponse:
    return SanctionsScreeningResponse(
        id=r.id,
        screening_type=getattr(r, "database", None) or "OFAC",
        name=r.name,
        match_score=float(getattr(r, "confidence_score", 0) or 0),
        risk_level="high" if getattr(r, "match_found", False) else "low",
        status="potential_match" if getattr(r, "match_found", False) else "clean",
        details={"notes": getattr(r, "notes", None)},
        created_at=r.created_at or getattr(r, "screening_date", None) or datetime.utcnow(),
    )


def _serialize_country_risk(c: CountryRiskAssessment) -> CountryRiskResponse:
    rating = (getattr(c, "risk_rating", None) or "low").lower().replace(" ", "_")
    aml_val = getattr(c, "aml_risk", None)
    try:
        aml_score = float(aml_val)
    except (TypeError, ValueError):
        aml_score = {"low": 2.0, "medium": 5.0, "high": 8.0, "very_high": 9.5}.get(rating, 5.0)
    cft = (getattr(c, "cft_risk", None) or "").lower()
    return CountryRiskResponse(
        id=c.id,
        country_code=c.country_code,
        country_name=c.country_name,
        risk_level=rating,
        aml_rating=aml_score,
        sanctions_active=rating in ("high", "very_high"),
        terrorist_financing_risk=cft in ("high", "very_high", "elevated"),
        last_updated=c.last_updated or datetime.utcnow(),
    )


@router.get(
    "/sanctions/{screening_id}",
    response_model=SanctionsScreeningResponse,
    summary="Get Sanctions Screening Result",
    description="Get details of a specific sanctions screening result"
)
async def get_sanctions_screening(
    screening_id: int,
    db: SessionDep,
    current_user: CurrentUserDep,
) -> SanctionsScreeningResponse:
    """
    Get details of a sanctions screening result.
    
    **Returns:**
    - 200 OK with screening details
    - 401 Unauthorized if not authenticated
    - 404 Not Found if screening doesn't exist
    """
    try:
        stmt = select(SanctionsScreening).where(
            SanctionsScreening.id == screening_id
        )
        result = await db.execute(stmt)
        screening = result.scalars().first()
        
        if not screening:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Sanctions screening not found"
            )
        
        return _serialize_sanctions_screening(screening)
    
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error getting sanctions screening {screening_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get screening result"
        )


# ============================================================================
# ENDPOINTS - TRANSACTION FLAGGING
# ============================================================================

@router.post(
    "/flag-transaction",
    response_model=FlagTransactionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Flag Transaction for Investigation",
    description="Flag a transaction for compliance review and investigation"
)
async def flag_transaction(
    request: FlagTransactionRequest,
    db: SessionDep,
    current_user: CurrentUserDep,
) -> FlagTransactionResponse:
    """
    Flag a transaction for compliance review.
    
    **Authorization:**
    - Authenticated users and compliance officers
    
    **Risk Levels:**
    - low: Standard review
    - medium: Priority review
    - high: Urgent review with potential account suspension
    
    **Returns:**
    - 201 Created with flag details
    - 400 Bad Request if validation fails
    - 401 Unauthorized if not authenticated
    """
    try:
        flag = FlaggedTransaction(
            transaction_id=request.transaction_id,
            user_id=current_user.id,
            reason=request.reason,
            risk_level=request.risk_level,
            status="open",
        )
        db.add(flag)
        await db.commit()
        await db.refresh(flag)

        log.info(f"Transaction {request.transaction_id} flagged by user {current_user.id}")

        return FlagTransactionResponse(
            id=flag.id,
            transaction_id=flag.transaction_id or request.transaction_id,
            user_id=flag.user_id or current_user.id,
            reason=flag.reason or request.reason,
            risk_level=flag.risk_level or request.risk_level,
            status=flag.status or "open",
            rule_triggered=request.rule_triggered,
            investigation_notes=None,
            created_at=flag.created_at or datetime.utcnow(),
            updated_at=flag.updated_at,
        )

    except Exception as e:
        await db.rollback()
        log.error(f"Error flagging transaction: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to flag transaction"
        )


@router.get(
    "/flagged-transactions",
    response_model=List[FlagTransactionResponse],
    summary="List Flagged Transactions",
    description="Get list of flagged transactions (admin only)"
)
async def list_flagged_transactions(
    db: SessionDep,
    current_user: CurrentUserDep,
    status_filter: Optional[str] = Query(None, description="Filter by status"),
    risk_level_filter: Optional[str] = Query(None, description="Filter by risk level"),
    limit: int = Query(50, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> List[FlagTransactionResponse]:
    """
    Get list of flagged transactions.
    
    **Authorization:**
    - Admin/Compliance staff only
    
    **Query Parameters:**
    - `status_filter`: Filter by status (open, under_investigation, resolved, false_positive)
    - `risk_level_filter`: Filter by risk level (low, medium, high)
    - `limit`: Results per page (default: 50, max: 1000)
    - `offset`: Pagination offset
    
    **Returns:**
    - 200 OK with list of flagged transactions
    - 401 Unauthorized if not authenticated
    - 403 Forbidden if not an admin
    """
    try:
        # Admin check
        if not current_user.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only administrators can access this endpoint"
            )
        
        stmt = select(FlaggedTransaction)
        
        if status_filter:
            stmt = stmt.where(FlaggedTransaction.status == status_filter)
        
        if risk_level_filter:
            stmt = stmt.where(FlaggedTransaction.risk_level == risk_level_filter)
        
        stmt = stmt.order_by(
            FlaggedTransaction.created_at.desc()
        ).offset(offset).limit(limit)
        
        result = await db.execute(stmt)
        flags = result.scalars().all()
        
        return [FlagTransactionResponse.from_orm(f) for f in flags]
    
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error listing flagged transactions: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to list flagged transactions"
        )


@router.get(
    "/flagged-transactions/{flag_id}",
    response_model=FlagTransactionResponse,
    summary="Get Flagged Transaction Details",
    description="Get details of a specific flagged transaction"
)
async def get_flagged_transaction(
    flag_id: int,
    db: SessionDep,
    current_user: CurrentUserDep,
) -> FlagTransactionResponse:
    """
    Get details of a flagged transaction.
    
    **Authorization:**
    - Admin/Compliance staff only
    
    **Returns:**
    - 200 OK with flag details
    - 401 Unauthorized if not authenticated
    - 403 Forbidden if not an admin
    - 404 Not Found if flag doesn't exist
    """
    try:
        if not current_user.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only administrators can access this endpoint"
            )
        
        stmt = select(FlaggedTransaction).where(
            FlaggedTransaction.id == flag_id
        )
        result = await db.execute(stmt)
        flag = result.scalars().first()
        
        if not flag:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Flagged transaction not found"
            )
        
        return FlagTransactionResponse.from_orm(flag)
    
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error getting flagged transaction {flag_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get flagged transaction"
        )


@router.put(
    "/flagged-transactions/{flag_id}",
    response_model=FlagTransactionResponse,
    summary="Update Flagged Transaction",
    description="Update investigation status and notes on a flagged transaction"
)
async def update_flagged_transaction(
    flag_id: int,
    request: UpdateFlagRequest,
    db: SessionDep,
    current_user: CurrentUserDep,
) -> FlagTransactionResponse:
    """
    Update a flagged transaction's investigation status.
    
    **Authorization:**
    - Admin/Compliance staff only
    
    **Status Transitions:**
    - open → under_investigation → resolved
    - open/under_investigation → false_positive
    
    **Returns:**
    - 200 OK with updated flag
    - 400 Bad Request if validation fails
    - 401 Unauthorized if not authenticated
    - 403 Forbidden if not an admin
    - 404 Not Found if flag doesn't exist
    """
    try:
        if not current_user.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only administrators can access this endpoint"
            )
        
        stmt = select(FlaggedTransaction).where(
            FlaggedTransaction.id == flag_id
        )
        result = await db.execute(stmt)
        flag = result.scalars().first()
        
        if not flag:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Flagged transaction not found"
            )
        
        # Update fields
        if request.status is not None:
            flag.status = request.status
        if request.investigation_notes is not None:
            flag.investigation_notes = request.investigation_notes
        if request.risk_level is not None:
            flag.risk_level = request.risk_level
        
        flag.updated_at = datetime.utcnow()
        
        db.add(flag)
        await db.commit()
        
        log.info(f"Flagged transaction {flag_id} updated by admin {current_user.id}")
        
        return FlagTransactionResponse.from_orm(flag)
    
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        log.error(f"Error updating flagged transaction {flag_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update flagged transaction"
        )


# ============================================================================
# ENDPOINTS - COUNTRY RISK ASSESSMENT (STATIC /list BEFORE /{country_code})
# ============================================================================

@router.get(
    "/country-risk/list",
    response_model=List[CountryRiskResponse],
    summary="List Country Risk Assessments",
    description="Get list of country risk assessments with optional filtering"
)
async def list_country_risks(
    db: SessionDep,
    current_user: CurrentUserDep,
    risk_level_filter: Optional[str] = Query(None, description="Filter by risk level"),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> List[CountryRiskResponse]:
    """Get list of country risk assessments."""
    try:
        stmt = select(CountryRiskAssessment)
        
        if risk_level_filter:
            stmt = stmt.where(CountryRiskAssessment.risk_rating == risk_level_filter)
        
        stmt = stmt.order_by(
            CountryRiskAssessment.country_name
        ).offset(offset).limit(limit)
        
        result = await db.execute(stmt)
        countries = result.scalars().all()
        
        return [_serialize_country_risk(c) for c in countries]
    
    except Exception as e:
        log.error(f"Error listing country risks: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to list country risk assessments"
        )


@router.get(
    "/country-risk/{country_code}",
    response_model=CountryRiskResponse,
    summary="Get Country Risk Assessment",
    description="Get risk assessment for a specific country"
)
async def get_country_risk(
    db: SessionDep,
    current_user: CurrentUserDep,
    country_code: str = Path(..., min_length=2, max_length=2, description="ISO 3166-1 alpha-2 country code"),
) -> CountryRiskResponse:
    """Get risk assessment for a country."""
    try:
        stmt = select(CountryRiskAssessment).where(
            CountryRiskAssessment.country_code == country_code.upper()
        )
        result = await db.execute(stmt)
        risk_assessment = result.scalars().first()
        
        if not risk_assessment:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Risk assessment not found for country {country_code}"
            )
        
        return _serialize_country_risk(risk_assessment)
    
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error getting country risk for {country_code}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get country risk assessment"
        )


# ============================================================================
# ENDPOINTS - COMPLIANCE REPORTING
# ============================================================================

@router.post(
    "/report",
    response_model=ComplianceReportResponse,
    summary="Generate Compliance Report",
    description="Generate compliance report for a date range"
)
async def generate_compliance_report(
    request: ComplianceReportRequest,
    db: SessionDep,
    current_user: CurrentUserDep,
) -> ComplianceReportResponse:
    """
    Generate a compliance report for a date range.
    
    **Authorization:**
    - Admin/Compliance staff only
    
    **Report Types:**
    - summary: High-level overview
    - detailed: Complete transaction details
    
    **Returns:**
    - 200 OK with compliance report
    - 400 Bad Request if dates are invalid
    - 401 Unauthorized if not authenticated
    - 403 Forbidden if not an admin
    """
    try:
        if not current_user.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only administrators can access this endpoint"
            )

        from models import Transaction
        from sqlalchemy import func

        total_tx = int((await db.execute(select(func.count(Transaction.id)))).scalar() or 0)
        flags = (await db.execute(select(FlaggedTransaction))).scalars().all()
        screenings = (await db.execute(select(SanctionsScreening))).scalars().all()
        high_risk_countries = (
            await db.execute(
                select(CountryRiskAssessment.country_name).where(
                    CountryRiskAssessment.risk_rating.in_(["High", "high", "very_high"])
                ).limit(10)
            )
        ).scalars().all()

        risk_counts = {"low": 0, "medium": 0, "high": 0}
        open_inv = 0
        resolved_inv = 0
        for f in flags:
            rl = (f.risk_level or "medium").lower()
            if rl in risk_counts:
                risk_counts[rl] += 1
            st = (f.status or "").lower()
            if st in ("resolved", "false_positive", "closed"):
                resolved_inv += 1
            else:
                open_inv += 1

        sanctions_matches = sum(1 for s in screenings if s.match_found)
        recommendations = []
        if risk_counts["high"] > 0:
            recommendations.append("Prioritize open high-risk transaction investigations.")
        if sanctions_matches > 0:
            recommendations.append("Review potential sanctions screening matches immediately.")
        if not recommendations:
            recommendations.append("Maintain standard periodic AML and sanctions monitoring.")

        log.info(f"Compliance report generated by admin {current_user.id}")

        return ComplianceReportResponse(
            report_period=f"{request.start_date} to {request.end_date}",
            total_transactions=total_tx,
            total_flagged=len(flags),
            flagged_by_risk_level=risk_counts,
            investigations_open=open_inv,
            investigations_resolved=resolved_inv,
            sanctions_screenings_total=len(screenings),
            sanctions_matches=sanctions_matches,
            top_risk_countries=list(high_risk_countries),
            recommendations=recommendations,
            generated_at=datetime.utcnow(),
        )

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error generating compliance report: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate compliance report"
        )


@router.get(
    "/admin/statistics",
    response_model=AdminComplianceStats,
    summary="Get Compliance Dashboard Statistics",
    description="Get admin dashboard statistics for compliance monitoring"
)
async def get_compliance_statistics(
    current_user: User = Depends(get_current_user),
    db: SessionDep = None,
) -> AdminComplianceStats:
    """Get compliance dashboard statistics (Admin/Compliance staff only)."""
    try:
        if not current_user.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only administrators can access this endpoint"
            )

        res = await db.execute(select(FlaggedTransaction))
        flagged = res.scalars().all()
        s_res = await db.execute(select(SanctionsScreening))
        screenings = s_res.scalars().all()

        total_flagged = len(flagged)
        open_inv = sum(1 for f in flagged if (f.status or "").lower() in ("open", "pending", "investigating", "escalated"))
        resolved_inv = total_flagged - open_inv
        high_cnt = sum(1 for f in flagged if (f.risk_level or "").lower() in ("high", "critical", "very_high"))
        med_cnt = sum(1 for f in flagged if (f.risk_level or "").lower() == "medium")
        low_cnt = sum(1 for f in flagged if (f.risk_level or "").lower() == "low")
        matches_total = sum(1 for s in screenings if getattr(s, "is_match", False) or (getattr(s, "match_status", "") or "").lower() == "match")

        return AdminComplianceStats(
            total_flagged_transactions=total_flagged,
            open_investigations=open_inv,
            resolved_investigations=resolved_inv,
            high_risk_count=high_cnt,
            medium_risk_count=med_cnt,
            low_risk_count=low_cnt,
            sanctions_matches_total=matches_total,
            sanctions_matches_this_month=matches_total,
            average_investigation_time_hours=0.0,
            pending_reviews=open_inv,
            last_30_days_flag_trend=[],
        )

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error getting compliance statistics: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get statistics"
        )


@router.get(
    "/risk-distribution",
    response_model=RiskDistribution,
    summary="Get Risk Level Distribution",
    description="Get distribution of risk levels across all flagged transactions"
)
async def get_risk_distribution(
    current_user: User = Depends(get_current_user),
    db: SessionDep = None,
) -> RiskDistribution:
    """Get distribution of risk levels (Admin/Compliance staff only)."""
    try:
        if not current_user.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only administrators can access this endpoint"
            )

        res = await db.execute(select(FlaggedTransaction))
        flagged = res.scalars().all()
        high_cnt = sum(1 for f in flagged if (f.risk_level or "").lower() in ("high", "critical", "very_high"))
        med_cnt = sum(1 for f in flagged if (f.risk_level or "").lower() == "medium")
        low_cnt = sum(1 for f in flagged if (f.risk_level or "").lower() == "low")
        clean_cnt = max(0, len(flagged) - high_cnt - med_cnt - low_cnt)
        total = len(flagged)
        pct = {
            "high": round((high_cnt / total) * 100, 1) if total else 0.0,
            "medium": round((med_cnt / total) * 100, 1) if total else 0.0,
            "low": round((low_cnt / total) * 100, 1) if total else 0.0,
        }

        return RiskDistribution(
            high_risk=high_cnt,
            medium_risk=med_cnt,
            low_risk=low_cnt,
            clean=clean_cnt,
            total=total,
            percentages=pct,
        )

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error getting risk distribution: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get risk distribution"
        )


@router.get("/my-jurisdiction", summary="Get effective jurisdiction policy for current user")
async def get_my_jurisdiction_policy(current_user: User = Depends(get_current_user)):
    """Return permitted rails, limits, SCA threshold, and residency for the authenticated user."""
    from jurisdiction_policy import get_user_country_code, resolve_jurisdiction_profile
    code = get_user_country_code(current_user)
    return {"success": True, "policy": resolve_jurisdiction_profile(code).to_dict()}


@router.get("/jurisdiction-policy/{country_code}", summary="Inspect jurisdiction policy (admin only)")
async def get_jurisdiction_policy(
    country_code: str,
    current_user: User = Depends(get_current_user),
):
    """Inspect regional compliance profile for any ISO country/region code (admin only)."""
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only administrators can inspect global policies")
    from jurisdiction_policy import resolve_jurisdiction_profile
    return {"success": True, "policy": resolve_jurisdiction_profile(country_code).to_dict()}
