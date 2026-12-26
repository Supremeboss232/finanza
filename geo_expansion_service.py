# geo_expansion_service.py
# Multi-region support and geographic expansion service

from sqlalchemy.orm import Session
from datetime import datetime
from typing import Optional, List
import logging

log = logging.getLogger(__name__)


class RegionService:
    """Service for managing regions and region configuration"""
    
    @staticmethod
    async def create_region(
        db: Session,
        region_code: str,
        region_name: str,
        country: str,
        timezone: str,
        currency: str,
        regulatory_framework: str,
        compliance_level: str,
        is_active: bool = True,
        created_by: Optional[int] = None
    ) -> dict:
        """
        Create a new region configuration
        
        Args:
            region_code: ISO code (US, CA, UK, etc.)
            regulatory_framework: FDIC, OCC, FINRA, FCA, etc.
            compliance_level: basic, standard, enhanced
        
        Returns:
            {"success": bool, "region_id": int}
        """
        try:
            from models import Region
            
            # Check if region already exists
            existing = db.query(Region).filter(
                Region.code == region_code
            ).first()
            
            if existing:
                return {"success": False, "error": "Region already exists"}
            
            region = Region(
                code=region_code,
                name=region_name,
                description=f"{country} ({currency}, {regulatory_framework}, {compliance_level})",
            )
            
            db.add(region)
            db.commit()
            db.refresh(region)
            
            log.info(f"Region created: {region_code} - {region_name}")
            
            return {
                "success": True,
                "region_id": region.id,
                "region_code": region_code,
                "region_name": region_name
            }
        except Exception as e:
            db.rollback()
            log.error(f"Error creating region: {e}")
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def get_region(
        db: Session,
        region_code: str
    ) -> dict:
        """
        Get region configuration by code
        
        Returns:
            {"success": bool, "region": {...}}
        """
        try:
            from models import Region
            
            region = db.query(Region).filter(
                Region.code == region_code
            ).first()
            
            if not region:
                return {"success": False, "error": "Region not found"}
            
            return {
                "success": True,
                "region": {
                    "region_id": region.id,
                    "region_code": region.code,
                    "region_name": region.name,
                    "country": getattr(region, "country", region.code),
                    "timezone": getattr(region, "timezone", "UTC"),
                    "currency": getattr(region, "currency", "USD"),
                    "regulatory_framework": getattr(region, "regulatory_framework", "standard"),
                    "compliance_level": getattr(region, "compliance_level", "standard"),
                    "is_active": getattr(region, "is_active", True)
                }
            }
        except Exception as e:
            log.error(f"Error fetching region: {e}")
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def list_regions(db: Session, active_only: bool = True) -> dict:
        """
        Get all regions (optionally filtered to active_only)
        
        Returns:
            {"success": bool, "regions": [...]}
        """
        try:
            from models import Region
            
            q = db.query(Region)
            if active_only and hasattr(Region, "is_active"):
                q = q.filter(Region.is_active == True)
            regions = q.all()
            
            return {
                "success": True,
                "region_count": len(regions),
                "regions": [
                    {
                        "region_id": r.id,
                        "region_code": r.code,
                        "region_name": r.name,
                        "country": getattr(r, "country", r.code),
                        "timezone": getattr(r, "timezone", "UTC"),
                        "currency": getattr(r, "currency", "USD"),
                        "regulatory_framework": getattr(r, "regulatory_framework", "standard"),
                        "compliance_level": getattr(r, "compliance_level", "standard")
                    }
                    for r in regions
                ]
            }
        except Exception as e:
            log.error(f"Error listing regions: {e}")
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def update_region(
        db: Session,
        region_code: str,
        **kwargs
    ) -> dict:
        """
        Update region configuration
        
        Returns:
            {"success": bool, "region_id": int}
        """
        try:
            from models import Region
            
            region = db.query(Region).filter(
                Region.code == region_code
            ).first()
            
            if not region:
                return {"success": False, "error": "Region not found"}
            
            # Update allowed fields mapped onto real Region columns
            if kwargs.get("region_name"):
                region.name = kwargs["region_name"]
            if kwargs.get("description"):
                region.description = kwargs["description"]
            
            db.commit()
            
            log.info(f"Region updated: {region_code}")
            
            return {
                "success": True,
                "region_id": region.id,
                "region_code": region_code
            }
        except Exception as e:
            db.rollback()
            log.error(f"Error updating region: {e}")
            return {"success": False, "error": str(e)}


class ComplianceService:
    """Service for managing region-specific compliance rules"""
    
    @staticmethod
    async def get_compliance_requirements(
        db: Session,
        region_code: str
    ) -> dict:
        """
        Get compliance requirements for region
        
        Returns:
            {"success": bool, "requirements": {...}}
        """
        try:
            from models import Region, RegionCompliance
            
            region = db.query(Region).filter(
                Region.code == region_code
            ).first()
            
            if not region:
                return {"success": False, "error": "Region not found"}
            
            from sqlalchemy import or_
            compliance = db.query(RegionCompliance).filter(
                or_(
                    RegionCompliance.region_name == region.name,
                    RegionCompliance.region_name == region.code,
                    RegionCompliance.country_code == region_code,
                )
            ).first()
            
            if not compliance:
                return {
                    "success": True,
                    "compliance": {
                        "region_code": region_code,
                        "region_name": region.name,
                        "kyc_required": True,
                        "aml_level": "standard",
                        "transaction_limit": 50000.0,
                    },
                }
            
            return {
                "success": True,
                "compliance": {
                    "region_code": region_code,
                    "region_name": compliance.region_name,
                    "country_code": compliance.country_code,
                    "kyc_required": bool(compliance.kyc_required),
                    "aml_level": compliance.aml_level,
                    "transaction_limit": float(compliance.transaction_limit or 50000.0),
                }
            }
        except Exception as e:
            log.error(f"Error getting compliance requirements: {e}")
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def check_account_compliance(
        db: Session,
        account_id: int,
        region_code: str
    ) -> dict:
        """
        Check if account meets region compliance requirements
        
        Returns:
            {"success": bool, "compliant": bool, "issues": [...]}
        """
        try:
            from sqlalchemy import or_
            from models import Account, Region, RegionCompliance, KYCInfo, User
            
            account = db.query(Account).filter(Account.id == account_id).first()
            if not account:
                return {"success": False, "error": "Account not found"}
            
            region = db.query(Region).filter(
                Region.code == region_code
            ).first()
            if not region:
                return {"success": False, "error": "Region not found"}
            
            compliance = db.query(RegionCompliance).filter(
                or_(
                    RegionCompliance.region_name == region.name,
                    RegionCompliance.region_name == region.code,
                    RegionCompliance.country_code == region_code,
                )
            ).first()
            
            issues = []
            kyc_required = bool(getattr(compliance, "kyc_required", True))
            aml_level = getattr(compliance, "aml_level", "standard")
            
            # Check KYC requirement
            if kyc_required:
                kyc = db.query(KYCInfo).filter(
                    KYCInfo.user_id == account.owner_id
                ).first()
                owner = db.query(User).filter(User.id == account.owner_id).first()
                kyc_status_val = getattr(kyc, "status", None) or getattr(owner, "kyc_status", None)
                if kyc_status_val != "approved":
                    issues.append(f"KYC approval ({aml_level}) required")
            
            # Check data residency
            if compliance and getattr(compliance, "data_residency", False):
                acct_reg_code = account.region.code if getattr(account, "region", None) else "US"
                if acct_reg_code != region_code:
                    issues.append(f"Data must reside in {region_code}")
            
            compliant = len(issues) == 0
            
            log.info(f"Compliance check: Account {account_id} in {region_code} - Compliant: {compliant}")
            
            return {
                "success": True,
                "account_id": account_id,
                "region_code": region_code,
                "compliant": compliant,
                "issues": issues
            }
        except Exception as e:
            log.error(f"Error checking compliance: {e}")
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def enforce_data_residency(
        db: Session,
        account_id: int,
        target_region: str
    ) -> dict:
        """
        Enforce data residency for account (mark data location)
        """
        try:
            from models import Account, Region
            
            account = db.query(Account).filter(Account.id == account_id).first()
            if not account:
                return {"success": False, "error": "Account not found"}

            clean_code = (target_region or "US").strip().upper()
            reg = db.query(Region).filter(Region.code == clean_code).first()
            if not reg:
                reg = Region(code=clean_code, name=f"Region {clean_code}", description="Auto-registered residency region")
                db.add(reg)
                db.flush()
            account.region_id = reg.id
            db.commit()
            
            log.info(f"Data residency enforced: Account {account_id} → {clean_code}")
            
            return {
                "success": True,
                "account_id": account_id,
                "region": clean_code
            }
        except Exception as e:
            db.rollback()
            log.error(f"Error enforcing data residency: {e}")
            return {"success": False, "error": str(e)}


class RegionRoutingService:
    """Service for routing requests to correct region"""
    
    @staticmethod
    async def get_account_region(
        db: Session,
        account_id: int
    ) -> dict:
        """
        Get region for account
        
        Returns:
            {"success": bool, "region_code": str}
        """
        try:
            from models import Account
            
            account = db.query(Account).filter(Account.id == account_id).first()
            if not account:
                return {"success": False, "error": "Account not found"}
            
            region_code = account.region.code if getattr(account, "region", None) else "US"
            
            return {
                "success": True,
                "account_id": account_id,
                "region_code": region_code
            }
        except Exception as e:
            log.error(f"Error getting account region: {e}")
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def route_transaction(
        db: Session,
        account_id: int,
        transaction_amount: float,
        transaction_type: str
    ) -> dict:
        """
        Route transaction to correct region processor
        
        Returns:
            {"success": bool, "region_code": str, "processor": str}
        """
        try:
            from models import Account
            
            account = db.query(Account).filter(Account.id == account_id).first()
            if not account:
                return {"success": False, "error": "Account not found"}
            
            region_code = account.region.code if getattr(account, "region", None) else "US"
            
            # Determine processor based on region
            processor_mapping = {
                "US": "domestic_ach",
                "CA": "canadian_eft",
                "UK": "faster_payments",
                "EU": "sepa",
                "AU": "bpay"
            }
            
            processor = processor_mapping.get(region_code, "international_swift")
            
            log.info(f"Transaction routed: {transaction_type} → {region_code} ({processor})")
            
            return {
                "success": True,
                "account_id": account_id,
                "region_code": region_code,
                "processor": processor,
                "amount": transaction_amount,
                "transaction_type": transaction_type
            }
        except Exception as e:
            log.error(f"Error routing transaction: {e}")
            return {"success": False, "error": str(e)}
    
    @staticmethod
    async def check_region_availability(
        db: Session,
        region_code: str,
        service_type: Optional[str] = None,
        service_name: Optional[str] = None,
    ) -> dict:
        """
        Check if service is available in region
        
        Returns:
            {"success": bool, "available": bool}
        """
        svc = service_type or service_name or ""
        try:
            import models
            region_service_cls = getattr(models, "RegionService", None)
            if region_service_cls is None:
                return {
                    "success": True,
                    "region_code": region_code,
                    "service_type": svc,
                    "service_name": svc,
                    "available": True,
                    "reason": "Default global availability"
                }

            service = db.query(region_service_cls).filter(
                region_service_cls.region_code == region_code,
                region_service_cls.service_name == svc
            ).first()
            
            if not service:
                return {
                    "success": True,
                    "region_code": region_code,
                    "service_type": svc,
                    "service_name": svc,
                    "available": False,
                    "reason": "Service not available in this region"
                }
            
            available = service.is_available
            
            return {
                "success": True,
                "region_code": region_code,
                "service_type": svc,
                "service_name": svc,
                "available": available,
                "launch_date": service.launch_date.isoformat() if service.launch_date else None
            }
        except Exception as e:
            log.error(f"Error checking region availability: {e}")
            return {"success": False, "error": str(e)}
