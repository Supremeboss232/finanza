"""Jurisdiction & Regional Compliance Policy Engine.

Finanza is a US-headquartered global bank whose permitted payment rails,
single & daily transaction limits, step-up SCA thresholds, KYC requirements,
sanctions screening, and data residency differ by customer country and region.
"""

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re
from typing import Any, Dict, FrozenSet, Optional, Tuple

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class JurisdictionProfile:
    country_code: str
    region_code: str
    region_name: str
    allowed: bool
    permitted_rails: FrozenSet[str]
    max_single_transfer_usd: Decimal
    max_daily_transfer_usd: Decimal
    max_compliance_queued_usd: Decimal
    max_wire_transfer_usd: Decimal
    sca_step_up_threshold_usd: Decimal
    min_kyc_level: str
    data_residency: str
    default_currency: str
    regulations: Tuple[str, ...]
    block_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["permitted_rails"] = sorted(self.permitted_rails)
        d["max_single_transfer_usd"] = float(self.max_single_transfer_usd)
        d["max_daily_transfer_usd"] = float(self.max_daily_transfer_usd)
        d["max_compliance_queued_usd"] = float(self.max_compliance_queued_usd)
        d["max_wire_transfer_usd"] = float(self.max_wire_transfer_usd)
        d["sca_step_up_threshold_usd"] = float(self.sca_step_up_threshold_usd)
        d["regulations"] = list(self.regulations)
        return d


_SANCTIONED_COUNTRIES = frozenset({"KP", "IR", "SY", "CU", "RU", "BY"})

_EEA_COUNTRIES = frozenset({
    "EU", "EEA", "DE", "FR", "NL", "ES", "IT", "IE", "BE", "AT", "PT", "SE", "FI", "DK", "PL", "NO",
})

# High-confidence sanctions / terror-financing counterparty terms (supplementing ComplianceAMLService)
_SANCTIONED_NAME_PATTERNS = (
    re.compile(r"\b(ofac_blocked|sdn_test|al[- ]qaeda|isis|isil|hezbollah|hamas|wagner group|lazarus group)\b", re.I),
)

_US_PROFILE = JurisdictionProfile(
    country_code="US",
    region_code="US",
    region_name="United States",
    allowed=True,
    permitted_rails=frozenset({"internal", "domestic_transfer", "p2p", "bill_pay", "ach", "wire", "rtp", "fednow", "fx", "fx_currency_exchange"}),
    max_single_transfer_usd=Decimal("10000.00"),
    max_daily_transfer_usd=Decimal("50000.00"),
    max_compliance_queued_usd=Decimal("250000.00"),
    max_wire_transfer_usd=Decimal("50000.00"),
    sca_step_up_threshold_usd=Decimal("2500.00"),
    min_kyc_level="approved",
    data_residency="US-EAST",
    default_currency="USD",
    regulations=("BSA/AML", "OFAC", "Reg E", "Reg Z", "NACHA", "GLBA"),
)

_COUNTRY_PROFILES: Dict[str, JurisdictionProfile] = {
    "US": _US_PROFILE,
    "GB": JurisdictionProfile(
        country_code="GB",
        region_code="UK",
        region_name="United Kingdom",
        allowed=True,
        permitted_rails=frozenset({"internal", "domestic_transfer", "p2p", "bill_pay", "fps", "wire", "fx", "fx_currency_exchange"}),
        max_single_transfer_usd=Decimal("10000.00"),
        max_daily_transfer_usd=Decimal("35000.00"),
        max_compliance_queued_usd=Decimal("100000.00"),
        max_wire_transfer_usd=Decimal("50000.00"),
        sca_step_up_threshold_usd=Decimal("1000.00"),
        min_kyc_level="approved",
        data_residency="UK-LON",
        default_currency="GBP",
        regulations=("FCA", "UK-GDPR", "PSR"),
    ),
    "CA": JurisdictionProfile(
        country_code="CA",
        region_code="NA-CA",
        region_name="Canada",
        allowed=True,
        permitted_rails=frozenset({"internal", "domestic_transfer", "p2p", "bill_pay", "eft", "wire", "fx", "fx_currency_exchange"}),
        max_single_transfer_usd=Decimal("10000.00"),
        max_daily_transfer_usd=Decimal("35000.00"),
        max_compliance_queued_usd=Decimal("100000.00"),
        max_wire_transfer_usd=Decimal("50000.00"),
        sca_step_up_threshold_usd=Decimal("2000.00"),
        min_kyc_level="approved",
        data_residency="NA-CA",
        default_currency="CAD",
        regulations=("FINTRAC", "PIPEDA"),
    ),
    "SG": JurisdictionProfile(
        country_code="SG",
        region_code="APAC-SG",
        region_name="Singapore",
        allowed=True,
        permitted_rails=frozenset({"internal", "domestic_transfer", "p2p", "bill_pay", "fast", "wire", "fx", "fx_currency_exchange"}),
        max_single_transfer_usd=Decimal("10000.00"),
        max_daily_transfer_usd=Decimal("35000.00"),
        max_compliance_queued_usd=Decimal("100000.00"),
        max_wire_transfer_usd=Decimal("50000.00"),
        sca_step_up_threshold_usd=Decimal("1500.00"),
        min_kyc_level="approved",
        data_residency="APAC-SG",
        default_currency="SGD",
        regulations=("MAS", "PDPA"),
    ),
    "AU": JurisdictionProfile(
        country_code="AU",
        region_code="APAC-AU",
        region_name="Australia",
        allowed=True,
        permitted_rails=frozenset({"internal", "domestic_transfer", "p2p", "bill_pay", "npp", "wire", "fx", "fx_currency_exchange"}),
        max_single_transfer_usd=Decimal("10000.00"),
        max_daily_transfer_usd=Decimal("35000.00"),
        max_compliance_queued_usd=Decimal("100000.00"),
        max_wire_transfer_usd=Decimal("50000.00"),
        sca_step_up_threshold_usd=Decimal("1500.00"),
        min_kyc_level="approved",
        data_residency="APAC-AU",
        default_currency="AUD",
        regulations=("AUSTRAC", "APRA", "Privacy Act"),
    ),
    "CH": JurisdictionProfile(
        country_code="CH",
        region_code="EU-CH",
        region_name="Switzerland",
        allowed=True,
        permitted_rails=frozenset({"internal", "domestic_transfer", "p2p", "bill_pay", "sic", "wire", "fx", "fx_currency_exchange"}),
        max_single_transfer_usd=Decimal("10000.00"),
        max_daily_transfer_usd=Decimal("35000.00"),
        max_compliance_queued_usd=Decimal("100000.00"),
        max_wire_transfer_usd=Decimal("50000.00"),
        sca_step_up_threshold_usd=Decimal("1000.00"),
        min_kyc_level="approved",
        data_residency="EU-CH",
        default_currency="CHF",
        regulations=("FINMA", "FADP"),
    ),
    "JP": JurisdictionProfile(
        country_code="JP",
        region_code="APAC-JP",
        region_name="Japan",
        allowed=True,
        permitted_rails=frozenset({"internal", "domestic_transfer", "p2p", "bill_pay", "zengin", "wire", "fx", "fx_currency_exchange"}),
        max_single_transfer_usd=Decimal("10000.00"),
        max_daily_transfer_usd=Decimal("35000.00"),
        max_compliance_queued_usd=Decimal("100000.00"),
        max_wire_transfer_usd=Decimal("50000.00"),
        sca_step_up_threshold_usd=Decimal("1500.00"),
        min_kyc_level="approved",
        data_residency="APAC-JP",
        default_currency="JPY",
        regulations=("FSA", "APPI"),
    ),
    "BR": JurisdictionProfile(
        country_code="BR",
        region_code="LATAM-BR",
        region_name="Brazil",
        allowed=True,
        permitted_rails=frozenset({"internal", "domestic_transfer", "p2p", "bill_pay", "pix", "wire", "fx", "fx_currency_exchange"}),
        max_single_transfer_usd=Decimal("5000.00"),
        max_daily_transfer_usd=Decimal("15000.00"),
        max_compliance_queued_usd=Decimal("25000.00"),
        max_wire_transfer_usd=Decimal("25000.00"),
        sca_step_up_threshold_usd=Decimal("1000.00"),
        min_kyc_level="approved",
        data_residency="LATAM-BR",
        default_currency="BRL",
        regulations=("BCB", "LGPD"),
    ),
    "NG": JurisdictionProfile(
        country_code="NG",
        region_code="AF-NG",
        region_name="Nigeria",
        allowed=True,
        permitted_rails=frozenset({"internal", "domestic_transfer", "p2p", "bill_pay", "nip", "wire", "fx", "fx_currency_exchange"}),
        max_single_transfer_usd=Decimal("5000.00"),
        max_daily_transfer_usd=Decimal("15000.00"),
        max_compliance_queued_usd=Decimal("25000.00"),
        max_wire_transfer_usd=Decimal("20000.00"),
        sca_step_up_threshold_usd=Decimal("500.00"),
        min_kyc_level="approved",
        data_residency="AF-NG",
        default_currency="NGN",
        regulations=("CBN", "NDPR"),
    ),
}


def resolve_jurisdiction_profile(country_or_region: Optional[str]) -> JurisdictionProfile:
    """Resolve the effective compliance profile for a customer country/region code."""
    code = (country_or_region or "").strip().upper()
    if not code or code in ("US", "USA", "UNITED STATES", "US-EAST", "NORTH AMERICA"):
        return _US_PROFILE
    if code == "UK":
        code = "GB"
    if code in _SANCTIONED_COUNTRIES:
        return JurisdictionProfile(
            country_code=code,
            region_code="SANCTIONED",
            region_name=f"Restricted / Sanctioned ({code})",
            allowed=False,
            permitted_rails=frozenset(),
            max_single_transfer_usd=Decimal("0.00"),
            max_daily_transfer_usd=Decimal("0.00"),
            max_compliance_queued_usd=Decimal("0.00"),
            max_wire_transfer_usd=Decimal("0.00"),
            sca_step_up_threshold_usd=Decimal("0.00"),
            min_kyc_level="blocked",
            data_residency="US-EAST",
            default_currency="USD",
            regulations=("OFAC", "EU/UN Sanctions"),
            block_reason=f"Financial services are prohibited in sanctioned jurisdiction '{code}'",
        )
    if code in _EEA_COUNTRIES:
        return JurisdictionProfile(
            country_code=code,
            region_code="EU",
            region_name=f"European Economic Area ({code})",
            allowed=True,
            permitted_rails=frozenset({"internal", "domestic_transfer", "p2p", "bill_pay", "sepa", "wire", "fx", "fx_currency_exchange"}),
            max_single_transfer_usd=Decimal("10000.00"),
            max_daily_transfer_usd=Decimal("35000.00"),
            max_compliance_queued_usd=Decimal("100000.00"),
            max_wire_transfer_usd=Decimal("50000.00"),
            sca_step_up_threshold_usd=Decimal("1000.00"),
            min_kyc_level="approved",
            data_residency="EU-WEST",
            default_currency="EUR",
            regulations=("PSD2 SCA", "GDPR", "AMLD6"),
        )
    if code in _COUNTRY_PROFILES:
        return _COUNTRY_PROFILES[code]
    return JurisdictionProfile(
        country_code=code,
        region_code="RESTRICTED",
        region_name=f"International Restricted ({code})",
        allowed=True,
        permitted_rails=frozenset({"internal", "domestic_transfer", "p2p", "bill_pay", "wire"}),
        max_single_transfer_usd=Decimal("2500.00"),
        max_daily_transfer_usd=Decimal("5000.00"),
        max_compliance_queued_usd=Decimal("10000.00"),
        max_wire_transfer_usd=Decimal("5000.00"),
        sca_step_up_threshold_usd=Decimal("500.00"),
        min_kyc_level="approved",
        data_residency="GLOBAL-REVIEW",
        default_currency="USD",
        regulations=("BSA/AML", "OFAC", "Enhanced Due Diligence"),
    )


def get_user_country_code(user: Any) -> str:
    return (getattr(user, "region", None) or "US").strip().upper()


def screen_counterparty_sanctions(recipient_name: Optional[str], destination_country: Optional[str]) -> None:
    """Block sanctioned destination countries or OFAC-matched counterparty names."""
    dest = (destination_country or "").strip().upper()
    if dest in _SANCTIONED_COUNTRIES:
        raise HTTPException(
            status_code=403,
            detail=f"Transfers to sanctioned destination jurisdiction '{dest}' are prohibited under OFAC/AML policy.",
        )
    if recipient_name:
        for rx in _SANCTIONED_NAME_PATTERNS:
            if rx.search(recipient_name):
                raise HTTPException(
                    status_code=403,
                    detail="Transfer blocked: counterparty matched sanctions screening list.",
                )


async def _get_24h_outbound_total(db: Any, user_id: int) -> Decimal:
    from models import Transaction

    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    stmt = select(func.coalesce(func.sum(func.abs(Transaction.amount)), 0)).where(
        Transaction.user_id == user_id,
        Transaction.direction == "debit",
        Transaction.status.in_(["completed", "pending", "pending_compliance"]),
        Transaction.created_at >= cutoff,
    )
    res = await db.execute(stmt) if isinstance(db, AsyncSession) else db.execute(stmt)
    raw = res.scalar() or 0
    return Decimal(str(raw)).quantize(Decimal("0.01"))


async def enforce_jurisdiction_policy(
    db: Any,
    user: Any,
    *,
    rail: str,
    amount_usd: Decimal,
    destination_country: Optional[str] = None,
    recipient_name: Optional[str] = None,
    allow_compliance_queue: bool = False,
    is_admin_override: bool = False,
) -> JurisdictionProfile:
    """Enforce country/region availability, sanctions, rail eligibility, single cap, and 24h velocity."""
    code = get_user_country_code(user)
    profile = resolve_jurisdiction_profile(code)

    if not is_admin_override:
        screen_counterparty_sanctions(recipient_name, destination_country)

    # Check optional DB-level Region / RegionCompliance threshold override inside savepoint
    try:
        from models import Region, RegionCompliance

        async def _check_region_rules():
            reg_stmt = select(Region).where(Region.code == profile.region_code).limit(1)
            reg = (await db.execute(reg_stmt)).scalar_one_or_none() if isinstance(db, AsyncSession) else db.execute(reg_stmt).scalar_one_or_none()
            if reg is not None and not getattr(reg, "is_active", True) and not is_admin_override:
                raise HTTPException(status_code=403, detail=f"Services are currently suspended for region {profile.region_code}")
            if reg is not None:
                comp_stmt = select(RegionCompliance).where(RegionCompliance.region_name == reg.name).limit(1)
                comp = (await db.execute(comp_stmt)).scalar_one_or_none() if isinstance(db, AsyncSession) else db.execute(comp_stmt).scalar_one_or_none()
                cap_raw = getattr(comp, "aml_threshold", None) or getattr(comp, "transaction_limit", None) if comp else None
                if cap_raw and not allow_compliance_queue:
                    db_cap = Decimal(str(cap_raw))
                    if db_cap > 0 and amount_usd > db_cap and not is_admin_override:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Amount exceeds regional compliance limit (${db_cap:,.2f}) for {profile.region_code}",
                        )

        if isinstance(db, AsyncSession):
            async with db.begin_nested():
                await _check_region_rules()
        else:
            await _check_region_rules()
    except HTTPException:
        raise
    except Exception:
        pass

    if not profile.allowed and not is_admin_override:
        raise HTTPException(status_code=403, detail=profile.block_reason or "Jurisdiction blocked")

    rail_norm = rail.strip().lower()
    # Map UI & protocol rail aliases onto canonical jurisdiction rails
    if "wire" in rail_norm or "swift" in rail_norm:
        rail_check = "wire"
    elif "ach" in rail_norm:
        rail_check = "ach"
    elif "fednow" in rail_norm:
        rail_check = "fednow"
    elif "rtp" in rail_norm:
        rail_check = "rtp"
    elif "p2p" in rail_norm:
        rail_check = "p2p"
    elif "sepa" in rail_norm:
        rail_check = "sepa"
    elif "fps" in rail_norm:
        rail_check = "fps"
    elif "eft" in rail_norm:
        rail_check = "eft"
    elif "bill" in rail_norm:
        rail_check = "bill_pay"
    elif "fx" in rail_norm or "currency" in rail_norm:
        rail_check = "fx"
    elif rail_norm.startswith("scheduled_") or "domestic" in rail_norm or rail_norm in ("internal", "external", "standard", "transfer"):
        rail_check = "domestic_transfer"
    else:
        rail_check = rail_norm

    if rail_check not in profile.permitted_rails and not is_admin_override:
        raise HTTPException(
            status_code=403,
            detail=f"Payment rail '{rail_norm}' is not available in jurisdiction '{profile.country_code}' ({profile.region_name})",
        )

    if not is_admin_override:
        if allow_compliance_queue:
            cap = profile.max_compliance_queued_usd
        elif rail_check == "wire":
            cap = profile.max_wire_transfer_usd
        else:
            cap = profile.max_single_transfer_usd

        if amount_usd > cap:
            raise HTTPException(
                status_code=400,
                detail=f"Amount exceeds single-transaction limit (${cap:,.2f}) for jurisdiction '{profile.country_code}'",
            )

        # Cumulative 24-hour velocity cap (applies to instant execution; compliance-queued >= $10k still checked against daily limit unless queued)
        if not (allow_compliance_queue and amount_usd >= Decimal("10000.00")):
            used_24h = await _get_24h_outbound_total(db, user.id)
            if used_24h + amount_usd > profile.max_daily_transfer_usd:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"24-hour outbound transfer limit (${profile.max_daily_transfer_usd:,.2f}) exceeded "
                        f"for jurisdiction '{profile.country_code}' (used: ${used_24h:,.2f})."
                    ),
                )

    return profile
