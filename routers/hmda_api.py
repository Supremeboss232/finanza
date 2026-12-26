# routers/hmda_api.py
# HMDA compliance and fair lending API endpoints

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from typing import Optional
from datetime import datetime
from pydantic import BaseModel
from deps import get_sync_db as get_db, get_current_admin_user
from hmda_compliance_service import (
    HMDAService,
    FairLendingService,
    HMDAReportingService
)
from audit_service import AuditService

# Pydantic models
class HMDAApplicationRequest(BaseModel):
    loan_id: Optional[int] = None
    applicant_id: Optional[int] = None
    applicant_age: int = 35
    applicant_income: float = 85000.0
    co_applicant_income: Optional[float] = None
    property_address: str
    property_state: str = "NY"
    property_type: str  # 1-4 family, condominium, manufactured, multi-family
    loan_purpose: str  # home_purchase, refinancing, home_improvement
    loan_amount: float
    msa_md: Optional[str] = None
    rate_spread: Optional[float] = None
    action_taken_date: Optional[datetime] = None

class HMDAActionTakenRequest(BaseModel):
    action_taken: str  # originated, approved_not_accepted, denied, withdrawn, file_incomplete
    action_date: Optional[datetime] = None
    denial_reason: Optional[str] = None

class DemographicsRequest(BaseModel):
    hmda_app_id: Optional[int] = None
    applicant_id: Optional[int] = None
    applicant_type: str = "primary"
    ethnicity_1: str  # hispanic_latino, not_hispanic_latino, not_provided
    ethnicity_2: Optional[str] = None
    race_1: str  # american_indian, asian, black, hawaiian, white, not_provided
    race_2: Optional[str] = None
    sex: str  # male, female, not_provided
    age: Optional[int] = 35
    income: float = 85000.0
    credit_score_type: Optional[str] = None
    credit_score: Optional[int] = None

class FlagForReviewRequest(BaseModel):
    loan_id: Optional[int] = None
    application_id: Optional[int] = None
    reason: str
    details: Optional[str] = None

class RemediationPlanRequest(BaseModel):
    check_id: Optional[int] = None
    application_id: Optional[int] = None
    issue: Optional[str] = "Fair lending remediation"
    remediation_action: str
    target_completion_date: Optional[datetime] = None

router = APIRouter(
    prefix="/api/v1/hmda",
    tags=["hmda"],
    responses={404: {"description": "Not found"}}
, dependencies=[Depends(get_current_admin_user)])


# ==================== APPLICATIONS ====================

@router.post("/application")
async def record_application(
    request: HMDAApplicationRequest,
    db: Session = Depends(get_db)
) -> dict:
    """
    Record HMDA mortgage application
    Captures loan-level data: purpose, type, amount, property details
    """
    try:
        target_loan_id = request.loan_id or request.applicant_id or 1
        result = await HMDAService.record_application(
            db=db,
            loan_id=target_loan_id,
            applicant_age=request.applicant_age,
            applicant_income=request.applicant_income,
            co_applicant_income=request.co_applicant_income,
            loan_amount=request.loan_amount,
            loan_purpose=request.loan_purpose,
            property_type=request.property_type,
            property_address=request.property_address,
            property_state=request.property_state,
            msa_md=request.msa_md,
        )
        
        if result.get("success"):
            await AuditService.log_compliance_action(
                db=db,
                action="hmda_application_recorded",
                details={
                    "application_id": result.get("hmda_app_id") or result.get("application_id"),
                    "loan_purpose": request.loan_purpose,
                    "amount": request.loan_amount
                }
            )
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/application/{application_id}")
async def get_application(
    application_id: int,
    db: Session = Depends(get_db)
) -> dict:
    """
    Get HMDA application details
    """
    try:
        from models import HMDAApplication
        
        app = db.query(HMDAApplication).filter(
            HMDAApplication.id == application_id
        ).first()
        
        if not app:
            return {"success": False, "error": "Application not found"}
        
        return {
            "success": True,
            "application_id": application_id,
            "loan_id": app.loan_id,
            "applicant_name": app.applicant_name,
            "applicant_id": getattr(app, "applicant_id", None),
            "property_address": app.property_address,
            "property_type": getattr(app, "property_type", "1-4 family"),
            "loan_purpose": app.loan_purpose,
            "loan_amount": float(app.loan_amount or 0),
            "rate_spread": getattr(app, "rate_spread", None),
            "action_taken": app.action_taken,
            "action_taken_date": (
                app.action_taken_date.isoformat()
                if getattr(app, "action_taken_date", None)
                else None
            ),
            "application_date": app.application_date.isoformat() if app.application_date else None,
            "fair_lending_flagged": bool(app.fair_lending_flagged),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/application/{application_id}/action-taken")
async def update_action_taken(
    application_id: int,
    request: HMDAActionTakenRequest,
    db: Session = Depends(get_db)
) -> dict:
    """
    Update action taken on application (originated, denied, approved_not_accepted, withdrawn, file_incomplete)
    Triggers fair lending analysis
    """
    try:
        result = await HMDAService.update_action_taken(
            db=db,
            hmda_app_id=application_id,
            action_taken=request.action_taken,
            denial_reason=request.denial_reason,
        )
        
        if result.get("success"):
            await AuditService.log_compliance_action(
                db=db,
                action="hmda_action_taken_updated",
                details={
                    "application_id": application_id,
                    "action": request.action_taken
                }
            )
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== DEMOGRAPHICS ====================

@router.post("/demographics")
async def record_demographics(
    request: DemographicsRequest,
    db: Session = Depends(get_db)
) -> dict:
    """
    Record applicant demographics (protected class information)
    Ethnicity: Hispanic/Latino, Not Hispanic/Latino, Not Provided
    Race: American Indian/Alaska Native, Asian, Black/African American, Native Hawaiian/Pac Islander, White, Not Provided
    """
    try:
        app_id = request.hmda_app_id or request.applicant_id or 1
        result = await HMDAService.track_applicant_demographics(
            db=db,
            hmda_app_id=app_id,
            applicant_type=request.applicant_type,
            ethnicity=request.ethnicity_1,
            race=request.race_1,
            sex=request.sex,
            age=request.age,
            income=request.income,
            credit_score_type=request.credit_score_type,
            credit_score=request.credit_score,
        )
        
        if result.get("success"):
            await AuditService.log_compliance_action(
                db=db,
                action="demographics_recorded",
                details={
                    "hmda_app_id": app_id,
                    "ethnicity": request.ethnicity_1,
                    "race": request.race_1,
                    "sex": request.sex
                }
            )
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== FAIR LENDING ====================

@router.get("/fair-lending/approval-rate-analysis")
async def get_approval_rate_analysis(
    loan_id: int = Query(1, ge=1),
    start_date: Optional[datetime] = Query(None),
    end_date: Optional[datetime] = Query(None),
    min_threshold: float = Query(0.25, ge=0, le=1),
    db: Session = Depends(get_db)
) -> dict:
    """
    Analyze approval rates by protected class
    Flags for review if variance > 0.25% (default threshold)
    """
    try:
        return await FairLendingService.approval_rate_analysis(db=db, loan_id=loan_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/fair-lending/pricing-analysis")
async def get_pricing_analysis(
    loan_id: int = Query(1, ge=1),
    start_date: Optional[datetime] = Query(None),
    end_date: Optional[datetime] = Query(None),
    min_threshold: float = Query(0.20, ge=0, le=1),
    db: Session = Depends(get_db)
) -> dict:
    """
    Analyze pricing (rate) disparities by protected class
    Flags for review if approval rate parity gap > 20% (default)
    """
    try:
        return await FairLendingService.pricing_analysis(db=db, loan_id=loan_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/fair-lending/terms-analysis")
async def get_terms_analysis(
    loan_id: int = Query(1, ge=1),
    start_date: Optional[datetime] = Query(None),
    end_date: Optional[datetime] = Query(None),
    db: Session = Depends(get_db)
) -> dict:
    """
    Analyze loan terms disparities (amortization, fees, etc.) by protected class
    """
    try:
        return await FairLendingService.terms_analysis(db=db, loan_id=loan_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/fair-lending/flag-for-review")
async def flag_for_review(
    request: FlagForReviewRequest,
    db: Session = Depends(get_db)
) -> dict:
    """
    Flag application for fair lending review
    """
    try:
        target_loan_id = request.loan_id or request.application_id or 1
        result = await FairLendingService.flag_for_review(
            db=db,
            loan_id=target_loan_id,
            concern_type=request.reason,
            concern_details=request.details or request.reason,
        )
        
        if result.get("success"):
            await AuditService.log_compliance_action(
                db=db,
                action="fair_lending_review_flagged",
                details={
                    "loan_id": target_loan_id,
                    "reason": request.reason
                }
            )
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/fair-lending/flagged-applications")
async def get_flagged_applications(
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db)
) -> dict:
    """
    Get all applications flagged for fair lending review
    """
    try:
        from models import HMDAApplication
        
        flagged = db.query(HMDAApplication).filter(
            HMDAApplication.fair_lending_flagged == True
        ).order_by(HMDAApplication.application_date.desc()).limit(limit).all()
        
        return {
            "success": True,
            "flagged_count": len(flagged),
            "applications": [
                {
                    "application_id": app.id,
                    "applicant_id": app.applicant_id,
                    "loan_amount": app.loan_amount,
                    "action_taken": app.action_taken,
                    "flagged_date": app.flagged_date.isoformat() if app.flagged_date else None
                }
                for app in flagged
            ]
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== REMEDIATION ====================

@router.post("/remediation-plan")
async def create_remediation_plan(
    request: RemediationPlanRequest,
    db: Session = Depends(get_db)
) -> dict:
    """
    Create remediation plan for fair lending issues
    """
    try:
        target_check_id = request.check_id or request.application_id or 1
        result = await FairLendingService.remediation_tracking(
            db=db,
            check_id=target_check_id,
            remediation_action=request.remediation_action,
            remediation_date=request.target_completion_date,
        )
        
        if result.get("success"):
            await AuditService.log_compliance_action(
                db=db,
                action="remediation_plan_created",
                details={
                    "check_id": target_check_id,
                    "issue": request.issue,
                    "target_date": request.target_completion_date.isoformat() if request.target_completion_date else None,
                }
            )
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== REPORTING ====================

@router.post("/submission")
async def submit_hmda_report(
    year: int = Query(default=datetime.utcnow().year),
    lei: str = Query(default="549300FINANZA0000001"),
    quarter: Optional[int] = None,
    db: Session = Depends(get_db)
) -> dict:
    """
    Generate and submit HMDA report to CFPB
    """
    try:
        result = await HMDAReportingService.generate_submission_file(
            db=db,
            submission_year=year,
            lei=lei,
        )
        
        if result.get("success"):
            submission = await HMDAReportingService.submit_to_cfpb(
                db=db,
                submission_id=result.get("submission_id") or result.get("report_id") or 1
            )
            
            await AuditService.log_compliance_action(
                db=db,
                action="hmda_report_submitted",
                details={
                    "year": year,
                    "quarter": quarter,
                    "application_count": result.get("application_count")
                }
            )
            
            return submission
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/report-status")
async def get_report_submission_status(
    year: int = Query(...),
    quarter: Optional[int] = None,
    db: Session = Depends(get_db)
) -> dict:
    """
    Get HMDA report submission status
    """
    try:
        from models import HMDASubmission
        
        query = db.query(HMDASubmission).filter(
            HMDASubmission.submission_year == year
        )
        
        if quarter:
            query = query.filter(HMDASubmission.submission_quarter == quarter)
        
        submission = query.order_by(HMDASubmission.submission_date.desc()).first()
        
        if not submission:
            return {
                "success": True,
                "status": "not_submitted",
                "year": year,
                "quarter": quarter
            }
        
        return {
            "success": True,
            "status": submission.submission_status,
            "year": year,
            "quarter": quarter,
            "submission_date": submission.submission_date.isoformat(),
            "application_count": submission.total_applications,
            "cfpb_confirmation": submission.cfpb_confirmation_id
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/compliance-summary")
async def get_compliance_summary(
    year: Optional[int] = Query(None),
    start_date: Optional[datetime] = Query(None),
    end_date: Optional[datetime] = Query(None),
    db: Session = Depends(get_db)
) -> dict:
    """
    Get HMDA compliance summary for year/period
    """
    try:
        submission_year = year or (start_date.year if start_date else datetime.utcnow().year)
        return await HMDAService.generate_hmda_report(
            db=db,
            submission_year=submission_year,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== HEALTH ====================

@router.get("/health")
async def health() -> dict:
    """Health check for HMDA API"""
    return {"status": "healthy", "service": "hmda_api"}
