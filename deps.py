# deps.py
# Dependency injections for routes, authentication, and admin validation.

import logging
from typing import Annotated, AsyncGenerator, Optional

from fastapi import Depends, HTTPException, status, Form, Cookie
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, selectinload
from pydantic import constr

import auth_utils
import crud
from database import SessionLocal, SyncSessionLocal
from models import User, TokenBlacklist
from config import settings

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token", auto_error=False)


# -----------------------
#  DATABASE DEPENDENCY
# -----------------------
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with SessionLocal() as session:
        yield session

SessionDep = Annotated[AsyncSession, Depends(get_db)]


def get_sync_db():
    """Synchronous SQLAlchemy Session dependency for sync-written routers/services."""
    db = SyncSessionLocal()
    try:
        yield db
    finally:
        db.close()

SyncSessionDep = Annotated[Session, Depends(get_sync_db)]


# ------------------------------------------------
#  TOKEN BLACKLIST CHECK
# ------------------------------------------------
async def is_token_blacklisted(token: str, db: AsyncSession) -> bool:
    """
    Check if a token has been blacklisted (user logged out).
    Returns True if token is blacklisted, False otherwise.
    """
    from sqlalchemy import select
    try:
        result = await db.execute(
            select(TokenBlacklist).where(TokenBlacklist.token == token).limit(1)
        )
        return result.scalars().first() is not None
    except Exception as exc:
        logging.error(f'Fail-closed auth check error: {exc}')
        return True


async def revoke_all_user_sessions(db: AsyncSession, user_id: int) -> None:
    """
    Invalidate all active JWT sessions for a user by recording a user-level revocation timestamp
    in TokenBlacklist (token='USER_REVOKE:{user_id}'). Any JWT issued prior to this timestamp is rejected.
    """
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select
    sentinel = f"USER_REVOKE:{user_id}"
    now_utc = datetime.now(timezone.utc)
    expires_at = now_utc + timedelta(days=30)
    try:
        res = await db.execute(select(TokenBlacklist).where(TokenBlacklist.token == sentinel).limit(1))
        existing = res.scalars().first()
        if existing:
            existing.created_at = now_utc
            existing.expires_at = expires_at
            db.add(existing)
        else:
            db.add(TokenBlacklist(
                token=sentinel,
                user_id=user_id,
                created_at=now_utc,
                expires_at=expires_at,
            ))
        await db.flush()
    except Exception as exc:
        logging.warning(f"Failed to record user-level session revocation for user {user_id}: {exc}")


async def is_user_session_revoked(user_id: int, token: str, db: AsyncSession) -> bool:
    """Return True if the user's sessions were revoked after this JWT was issued."""
    from datetime import timezone
    from sqlalchemy import select
    try:
        sentinel = f"USER_REVOKE:{user_id}"
        res = await db.execute(select(TokenBlacklist).where(TokenBlacklist.token == sentinel).limit(1))
        entry = res.scalars().first()
        if not entry or not entry.created_at:
            return False
        revoked_at = entry.created_at
        if revoked_at.tzinfo is None:
            revoked_at = revoked_at.replace(tzinfo=timezone.utc)
        payload = auth_utils.decode_access_token_full(token) or {}
        token_iat = payload.get("iat")
        if token_iat is None:
            # Legacy token without iat: treat as revoked whenever a revocation sentinel exists
            return True
        return float(token_iat) < revoked_at.timestamp()
    except Exception as exc:
        logging.error(f'Fail-closed auth check error: {exc}')
        return True


# ------------------------------------------------
#  FIXED TOKEN HANDLING (COOKIE + BEARER SUPPORT)
# ------------------------------------------------
async def get_current_user(
    db: SessionDep,
    cookie_token: Annotated[Optional[str], Cookie(alias="access_token")] = None,
    alt_cookie_token: Annotated[Optional[str], Cookie(alias="token")] = None,
    bearer_token: Annotated[Optional[str], Depends(oauth2_scheme)] = None,
):
    """
    Accepts authentication from:
    - Authorization Header: Bearer <token>
    - Cookie: access_token or token
    """

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    def _clean(raw: Optional[str]) -> Optional[str]:
        if not raw:
            return None
        val = raw.strip().strip('"').strip("'")
        if val.lower().startswith("bearer "):
            val = val[7:].strip()
        if val in ("null", "undefined", "cookie-session", ""):
            return None
        return val

    email = None
    token = None

    for candidate in (_clean(bearer_token), _clean(cookie_token), _clean(alt_cookie_token)):
        if candidate:
            decoded_payload = auth_utils.decode_access_token_full(candidate)
            if decoded_payload and decoded_payload.get("sub"):
                # Never accept a short-lived MFA-pending token as a full session
                if decoded_payload.get("scope") == "mfa_pending":
                    continue
                email = decoded_payload.get("sub")
                token = candidate
                break

    if not token or not email:
        logging.warning("Authentication failed: Invalid, expired, or missing token.")
        raise credentials_exception

    # Check if token has been blacklisted (user logged out)
    if await is_token_blacklisted(token, db):
        logging.warning("Authentication failed: Token has been blacklisted (user logged out).")
        raise credentials_exception

    logging.info(f"Token decoded successfully for email: {email}")

    # Eagerly load relationships to prevent separate queries later
    user = await crud.get_user_by_email(
        db, 
        email=email, 
        options=[selectinload(User.accounts), selectinload(User.investments), selectinload(User.loans)]
    )
    if user is None:
        logging.warning(f"Authentication failed: User {email} not found.")
        raise credentials_exception

    # Refresh user data to ensure is_admin, is_active, and is_suspended status are current
    # This allows admin panel changes to take effect immediately
    await db.refresh(user)

    # Reject sessions invalidated via admin Revoke Session / password reset / block
    if await is_user_session_revoked(user.id, token, db):
        logging.warning(f"Authentication failed: Session revoked for user {email}.")
        raise credentials_exception

    # Block deactivated or suspended non-admin users immediately on active sessions
    is_admin_user = user.email == settings.ADMIN_EMAIL or bool(getattr(user, "is_admin", False))
    if not is_admin_user and (
        not getattr(user, "is_active", True) or getattr(user, "is_suspended", False)
    ):
        logging.warning(f"Authentication failed: Inactive or suspended user {email}.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Inactive user: Account is suspended or deactivated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return user


CurrentUserDep = Annotated[User, Depends(get_current_user)]


# -----------------------
#  ACTIVE USER CHECK
# -----------------------
async def get_current_active_user(current_user: CurrentUserDep) -> User:
    if not current_user.is_active:
        raise HTTPException(status_code=400, detail="Inactive user")
    return current_user

ActiveUserDep = Annotated[User, Depends(get_current_active_user)]


# -----------------------
#  ADMIN CHECK
# -----------------------
async def get_current_admin_user(current_user: ActiveUserDep) -> User:
    # Admin access: either is_admin=True OR email matches configured admin email
    is_admin = current_user.email == settings.ADMIN_EMAIL or current_user.is_admin
    if not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, 
            detail="Not an admin user"
        )
    return current_user

CurrentAdminUserDep = Annotated[User, Depends(get_current_admin_user)]


# -----------------------
#  PASSWORD VALIDATION
# -----------------------
def validate_password_length(password: Annotated[constr(min_length=8), Form()]) -> str:
    """
    Validates that the password meets minimum requirements.
    """
    return password


async def get_optional_current_user(
    db: SessionDep,
    cookie_token: Annotated[Optional[str], Cookie(alias="access_token")] = None,
    alt_cookie_token: Annotated[Optional[str], Cookie(alias="token")] = None,
    bearer_token: Annotated[Optional[str], Depends(oauth2_scheme)] = None,
) -> Optional[User]:
    """Return authenticated user if valid credentials are provided, otherwise None."""
    try:
        return await get_current_user(
            db=db,
            cookie_token=cookie_token,
            alt_cookie_token=alt_cookie_token,
            bearer_token=bearer_token,
        )
    except HTTPException:
        return None


async def get_current_verified_user(current_user: ActiveUserDep) -> User:
    """Require verified email (or admin) before performing financial operations."""
    is_admin_user = current_user.email == settings.ADMIN_EMAIL or bool(getattr(current_user, "is_admin", False))
    if not is_admin_user and not bool(getattr(current_user, "is_verified", False)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email verification is required before using banking features. Please verify your email at /verify-email.",
        )
    return current_user


VerifiedUserDep = Annotated[User, Depends(get_current_verified_user)]


async def get_current_kyc_approved_user(current_user: VerifiedUserDep) -> User:
    """Require verified email AND approved KYC (or admin) for regulated transactions."""
    is_admin_user = current_user.email == settings.ADMIN_EMAIL or bool(getattr(current_user, "is_admin", False))
    if not is_admin_user and getattr(current_user, "kyc_status", "pending") != "approved":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Completed KYC identity verification is required for this banking action.",
        )
    return current_user


KYCApprovedUserDep = Annotated[User, Depends(get_current_kyc_approved_user)]
