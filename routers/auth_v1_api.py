"""
Auth API v1 Router - Public Authentication Endpoints
Handles: registration, email verification, password reset
"""

from typing import Optional
from fastapi import APIRouter, HTTPException, status, Depends, Request, Form
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from datetime import timedelta, datetime
from pydantic import BaseModel
import logging
import secrets
import asyncio

from models import User
from crud import create_user, get_user_by_email
from auth_utils import verify_password, create_access_token, decode_access_token
from config import settings
from deps import SessionDep, get_current_user

log = logging.getLogger(__name__)

# Try to import email utility, but don't fail if it's not available
try:
    from email_utils import send_email
    EMAIL_AVAILABLE = True
    print("[STARTUP] [OK] email_utils imported successfully")
except ImportError as e:
    EMAIL_AVAILABLE = False
    print(f"[STARTUP] [FAIL] Failed to import email_utils: {e}")

# ==================== SCHEMAS ====================
class UserRegisterRequest(BaseModel):
    full_name: str
    email: str
    password: str
    confirm_password: Optional[str] = None
    terms_accepted: bool = False
    privacy_accepted: Optional[bool] = None
    data_processing_accepted: Optional[bool] = None
    country: Optional[str] = "US"
    phone: Optional[str] = None
    account_type: Optional[str] = "Checking"
    preferred_currency: Optional[str] = None
    transfer_pin: Optional[str] = None
    challenge_token: Optional[str] = None
    turnstile_token: Optional[str] = None
    role: str = "user"  # Ignored server-side; always STANDARD

class ForgotPasswordRequest(BaseModel):
    email: str

class UserRegisterResponse(BaseModel):
    email: str
    user_id: int
    full_name: str
    access_token: str
    token_type: str
    admin_role: str
    permissions: list
    redirect_url: str

class AuditLogEntry(BaseModel):
    action: str
    email: str
    ip_address: str
    timestamp: str

class LoginRequest(BaseModel):
    email: str
    password: str

# ==================== ROUTER ====================
auth_v1_router = APIRouter(prefix="/api/v1/auth", tags=["auth_v1"])

@auth_v1_router.get("/csrf-token")
async def get_csrf_token(request: Request):
    """
    Generate and return a CSRF token for form protection.
    Token is also set as a cookie for double-submit validation on subsequent requests.
    """
    from config import settings as _app_settings
    csrf_token = secrets.token_urlsafe(32)
    resp = JSONResponse(
        status_code=200,
        content={
            "csrf_token": csrf_token,
            "message": "CSRF token generated successfully"
        },
    )
    resp.set_cookie(
        key="csrf_token",
        value=csrf_token,
        max_age=3600,
        httponly=False,
        secure=str(getattr(_app_settings, "ENVIRONMENT", "development")).lower() == "production",
        samesite="lax",
        path="/",
    )
    return resp


async def _record_auth_audit(
    db_session: AsyncSession,
    user_id: Optional[int],
    action_type: str,
    status_val: str = "success",
    reason: Optional[str] = None,
    details: Optional[dict] = None,
):
    try:
        from models import AuditLog
        import json as _ajson
        if not user_id:
            return
        db_session.add(AuditLog(
            admin_id=user_id,
            user_id=user_id,
            action_type=action_type,
            reason=reason,
            details=_ajson.dumps(details or {}),
            status=status_val,
        ))
        await db_session.commit()
    except Exception:
        try:
            await db_session.rollback()
        except Exception:
            pass


def _check_login_lockout(email: str, ip: str) -> bool:
    from otp_service import otp_service
    raw = otp_service._get(f"finanza:lfail:{email}:{ip}")
    try:
        return int(raw or 0) >= 8
    except Exception:
        return False


def _record_login_failure(email: str, ip: str) -> None:
    from otp_service import otp_service
    key = f"finanza:lfail:{email}:{ip}"
    raw = otp_service._get(key)
    cnt = int(raw or 0) + 1 if str(raw or "").isdigit() else 1
    otp_service._set(key, str(cnt), 900)


def _clear_login_failures(email: str, ip: str) -> None:
    from otp_service import otp_service
    otp_service._delete(f"finanza:lfail:{email}:{ip}")


@auth_v1_router.post("/login")
async def login_v1(
    request: Request,
    db_session: SessionDep,
    username: str = Form(...),
    password: str = Form(...),
    remember_me: Optional[str] = Form(default="true"),
):
    """
    Login endpoint - accepts HTML form data or FormData
    Accepts username (email or account number) and password
    Returns access token
    """
    try:
        username_input = username.strip().lower() if username else ""
        
        print(f"\n{'='*60}")
        print(f"[LOGIN] [SEC] {username_input}")
        print(f"{'='*60}")
        
        if not username_input or not password:
            print(f"[LOGIN] [FAIL] Missing username or password")
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "detail": "Username and password are required"
                }
            )
        
        # Look up user by email or username
        user = None
        try:
            print(f"[LOGIN] Querying database for: {username_input}")
            # Treat username as email (most common case)
            result = await db_session.execute(
                select(User).where(User.email == username_input)
            )
            user = result.scalar_one_or_none()
            if user:
                print(f"[LOGIN] [OK] User found by email: {username_input}")
            else:
                print(f"[LOGIN] [FAIL] User not found: {username_input}")
        except Exception as db_error:
            print(f"[LOGIN] [FAIL] Database error: {db_error}")
            print(f"[LOGIN] [FAIL] DB Session is None: {db_session is None}")
            return JSONResponse(
                status_code=503,
                content={
                    "success": False,
                    "detail": f"Database error: {str(db_error)}"
                }
            )
        
        from security_validators import extract_client_ip
        req_ip = extract_client_ip(request)
        if _check_login_lockout(username_input, req_ip):
            return JSONResponse(
                status_code=429,
                content={
                    "success": False,
                    "detail": "Too many failed sign-in attempts. Please wait 15 minutes before trying again."
                }
            )

        # Verify user exists and password is correct
        if not user:
            _record_login_failure(username_input, req_ip)
            return JSONResponse(
                status_code=401,
                content={
                    "success": False,
                    "detail": "Invalid email or password"
                }
            )

        # Verify password
        is_password_valid = verify_password(password, user.hashed_password)
        if not is_password_valid:
            _record_login_failure(username_input, req_ip)
            await _record_auth_audit(
                db_session, user.id, "failed_login", status_val="failed",
                reason="Invalid password",
                details={"ip_address": req_ip, "device": (request.headers.get("user-agent") or "")[:160]},
            )
            return JSONResponse(
                status_code=401,
                content={
                    "success": False,
                    "detail": "Invalid email or password"
                }
            )
        _clear_login_failures(username_input, req_ip)
        await _record_auth_audit(
            db_session, user.id, "login", status_val="success",
            details={"ip_address": req_ip, "device": (request.headers.get("user-agent") or "")[:160]},
        )
        
        print(f"[LOGIN] [OK] User authenticated: {user.full_name} (ID: {user.id})")
        
        # Ensure admin safeguard
        if user.email == "admin@admin.com" and not user.is_admin:
            print(f"[LOGIN] Setting admin privileges for: {user.email}")
            user.is_admin = True
            user.admin_role = "SUPER_ADMIN"
            await db_session.commit()
            await db_session.refresh(user)
        
        # Block suspended or deactivated non-admin users from logging in
        is_admin_check = user.email == "admin@admin.com" or bool(user.is_admin)
        if not is_admin_check and (
            not getattr(user, "is_active", True) or getattr(user, "is_suspended", False)
        ):
            print(f"[LOGIN] [BLOCKED] Suspended or inactive user: {user.email}")
            return JSONResponse(
                status_code=403,
                content={
                    "success": False,
                    "detail": "Your account has been suspended or deactivated. Please contact support."
                }
            )

        # Snapshot scalar user fields BEFORE any secondary DB writes/rollbacks
        # so SQLAlchemy never attempts a lazy reload on an expired ORM instance.
        import rbac
        user_id = user.id
        user_email = user.email
        user_full_name = user.full_name
        is_admin = user_email == "admin@admin.com" or bool(user.is_admin)
        admin_role = rbac.resolve_admin_role(user) if is_admin else "STANDARD"
        permissions = rbac.get_effective_permissions(user) if is_admin else []
        mfa_enabled = bool(getattr(user, "mfa_enabled", False))
        has_totp = bool(getattr(user, "mfa_secret", None))

        # Record exact client IP, location, device name/type & session fingerprint for Admin visibility
        try:
            import httpx as _httpx
            import ipaddress as _ipaddr
            import re as _re
            from models import DeviceFingerprint

            def _get_real_client_ip(req: Request) -> str:
                fly_ip = (req.headers.get("fly-client-ip") or "").strip()
                if fly_ip:
                    return fly_ip
                xff = (req.headers.get("x-forwarded-for") or "").strip()
                if xff:
                    return xff.split(",")[0].strip()
                return (req.client.host if req.client else "") or "unknown"

            async def _lookup_ip_location(ip_str: str, req: Request) -> str:
                if not ip_str or ip_str == "unknown":
                    return "Unknown"
                try:
                    ip_obj = _ipaddr.ip_address(ip_str)
                    if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_reserved:
                        return "Local / Private Network"
                except ValueError:
                    return "Unknown"
                try:
                    async with _httpx.AsyncClient(timeout=1.5) as client:
                        resp = await client.get(f"http://ip-api.com/json/{ip_str}?fields=status,city,regionName,country")
                        if resp.status_code == 200:
                            geo = resp.json()
                            if geo.get("status") == "success":
                                parts = [geo.get("city"), geo.get("regionName"), geo.get("country")]
                                loc_str = ", ".join(p for p in parts if p)
                                if loc_str:
                                    return loc_str[:80]
                except Exception:
                    pass
                fly_reg = (req.headers.get("fly-region") or "").strip().upper()
                return f"Region {fly_reg}" if fly_reg else "Unknown"

            client_ip = _get_real_client_ip(request)
            raw_ua = _re.sub(r"\[(REVOKED|LOGGED_OUT|LOC:[^\]]*)\]\s*", "", (request.headers.get("user-agent") or "Unknown Browser")).strip()
            location_label = await _lookup_ip_location(client_ip, request)
            stored_ua = f"[LOC:{location_label}] {raw_ua}"[:250]
            fp_digest = _hashlib.sha256(f"{user_id}|{client_ip}|{raw_ua[:120]}".encode("utf-8")).hexdigest()[:12]
            fp_id = f"dev-{user_id}-{fp_digest}"

            existing_fp_res = await db_session.execute(
                select(DeviceFingerprint).where(
                    DeviceFingerprint.user_id == user_id,
                    DeviceFingerprint.device_id == fp_id,
                ).limit(1)
            )
            existing_fp = existing_fp_res.scalars().first()
            if existing_fp:
                existing_fp.last_used = datetime.utcnow()
                existing_fp.ip_address = client_ip
                existing_fp.user_agent = stored_ua
                db_session.add(existing_fp)
            else:
                db_session.add(DeviceFingerprint(
                    user_id=user_id,
                    device_id=fp_id,
                    ip_address=client_ip,
                    user_agent=stored_ua,
                    last_used=datetime.utcnow(),
                ))
            await db_session.commit()
        except Exception as fp_err:
            log.warning(f"[LOGIN] DeviceFingerprint recording skipped: {fp_err}")
            await db_session.rollback()

        # Enforce 2FA / MFA if enabled on this account (TOTP or Device Biometrics)
        keep_signed_in = str(remember_me or "true").lower() in ("true", "1", "on", "yes")
        biometric_creds = await _get_user_biometric_credentials(db_session, user_id)
        if mfa_enabled and (has_totp or len(biometric_creds) > 0):
            mfa_token = create_access_token(
                data={"sub": user_email, "scope": "mfa_pending", "remember_me": keep_signed_in},
                expires_delta=timedelta(minutes=5),
            )
            return JSONResponse(
                status_code=200,
                content={
                    "success": True,
                    "mfa_required": True,
                    "status": "mfa_required",
                    "mfa_token": mfa_token,
                    "email": user_email,
                    "has_totp": has_totp,
                    "has_biometrics": len(biometric_creds) > 0,
                    "redirect_url": "/mfa-verify",
                    "message": "Multi-factor verification required.",
                },
            )

        # Create access token (respect remember_me flag: 14 days if checked, 12 hours otherwise)
        print(f"[LOGIN] Creating access token...")
        access_token_expires = timedelta(days=14) if keep_signed_in else timedelta(hours=12)
        cookie_max_age = (14 * 24 * 3600) if keep_signed_in else (12 * 3600)
        access_token = create_access_token(
            data={"sub": user_email}, expires_delta=access_token_expires
        )

        log.info("Access token issued for user_id=%s", user_id)
        print(f"[LOGIN] [OK] Admin: {is_admin}, Role: {admin_role}")

        # Determine correct redirect URL based on role and email verification status
        is_verified_flag = True if is_admin else bool(getattr(user, "is_verified", False))
        redirect_url = "/user/admin/dashboard" if is_admin else (
            "/user/dashboard" if is_verified_flag else f"/verify-email?email={user_email}"
        )

        print(f"[LOGIN] Redirect URL: {redirect_url}")

        response_data = {
            "success": True,
            "access_token": access_token,
            "token_type": "bearer",
            "user_id": user_id,
            "email": user_email,
            "full_name": user_full_name,
            "is_verified": is_verified_flag,
            "is_admin": is_admin,
            "admin_role": admin_role,
            "permissions": permissions,
            "redirect_url": redirect_url
        }
        
        print(f"[LOGIN] Creating response with cookie...")
        
        # Create response with JSON data
        response = JSONResponse(content=response_data, status_code=200)
        
        from config import settings as _app_settings
        response.set_cookie(
            key="access_token",
            value=access_token,
            max_age=cookie_max_age,
            httponly=True,
            secure=str(getattr(_app_settings, "ENVIRONMENT", "development")).lower() == "production",
            samesite="lax",
            path="/"
        )
        
        print(f"[LOGIN] [OK] Response sent with cookie and token")
        return response
        
    except Exception as e:
        print(f"[LOGIN] [FAIL] Unexpected error: {e}")
        import traceback
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "detail": "Unable to sign in right now. Please try again in a moment."
            }
        )


@auth_v1_router.get("/verify")
@auth_v1_router.post("/verify")
@auth_v1_router.post("/verify-token")
async def verify_token(
    request: Request,
    db_session: SessionDep
):
    """
    Verify that a user's token or cookie session is still valid.
    Returns 200 if valid, 401 if invalid/expired.
    """
    try:
        auth_header = request.headers.get('Authorization', '')
        token = None
        if auth_header.startswith('Bearer '):
            cand = auth_header.replace('Bearer ', '').strip()
            if cand and cand not in ('null', 'undefined', 'cookie-session'):
                token = cand
        if not token:
            token = request.cookies.get('access_token')

        if not token:
            return JSONResponse(content={"detail": "No token provided"}, status_code=401)

        decoded = decode_access_token(token)
        email = decoded.get("sub") if isinstance(decoded, dict) else decoded
        if not email:
            return JSONResponse(content={"detail": "Invalid or expired token"}, status_code=401)

        result = await db_session.execute(select(User).where(User.email == email))
        user = result.scalar_one_or_none()
        if not user:
            return JSONResponse(content={"detail": "User not found"}, status_code=401)

        is_adm = bool(getattr(user, 'is_admin', False))
        adm_role = getattr(user, 'admin_role', None) or ('SUPER_ADMIN' if is_adm else 'user')
        return JSONResponse(
            content={
                "success": True,
                "valid": True,
                "email": email,
                "user_id": user.id,
                "full_name": user.full_name,
                "is_admin": is_adm,
                "is_active": user.is_active if hasattr(user, 'is_active') else True,
                "role": "Treasury" if is_adm else "user",
                "admin_role": adm_role,
                "roles": ["SUPER_ADMIN", "ADMIN", "Treasury", "Operations", "Compliance", "Support"] if is_adm else ["user"],
            },
            status_code=200
        )
    except Exception as e:
        return JSONResponse(content={"detail": f"Token verification failed: {str(e)}"}, status_code=401)


@auth_v1_router.post("/forgot-password")
async def forgot_password_v1(payload: ForgotPasswordRequest, db_session: SessionDep):
    """
    Initiate password recovery - opaque response (prevents account enumeration)
    Returns same message for both found and not found emails
    """
    # DEBUG: Direct print to see if endpoint is called
    print("\n" + "="*60)
    print("[ENDPOINT] [ERR] forgot_password_v1 CALLED!")
    print("="*60)
    
    try:
        email = payload.email.strip().lower()
        log_instance = logging.getLogger(__name__)
        
        print(f"[DEBUG] Email from payload: {email}")
        log_instance.info(f"[MSG] Processing forgot-password request for: {email}")
        print(f"[DEBUG] Logged to logger")
        
        if not email:
            return {
                "success": True,
                "message": "If this email is registered, a password reset link has been sent"
            }
        
        # Look up user (silently fail if not found)
        user = None
        try:
            print(f"[DEBUG] Querying database for email: {email}")
            result = await db_session.execute(
                select(User).where(User.email == email)
            )
            user = result.scalar_one_or_none()
            print(f"[DEBUG] Database query complete. User found: {user is not None}")
            
            if user:
                print(f"[DEBUG] [OK] User found: {user.full_name} (ID: {user.id})")
                log_instance.info(f"[OK] Found user: {user.full_name} ({user.id})")
            else:
                print(f"[DEBUG] [FAIL] User not found for email: {email}")
                log_instance.info(f"[FAIL] User not found for email: {email}")
        except Exception as db_error:
            print(f"[DEBUG] [FAIL] Database error: {db_error}")
            log_instance.error(f"Database error: {db_error}")
        
        # Generate and send reset email if user found
        print(f"[DEBUG] Checking if user exists: {user is not None}")
        if user:
            print(f"[DEBUG] User exists, proceeding to generate token and send email")
            try:
                from otp_service import otp_service
                reset_token = await otp_service.create_reset_token(user.id)
                base_url = getattr(settings, 'FRONTEND_URL', None) or getattr(settings, 'API_URL', None) or 'http://127.0.0.1:8000'
                reset_link = f"{base_url}/reset-password?token={reset_token}"
                
                log_instance.info("[SEC] Password reset token generated for user_id=%s", user.id)
                
                # Email body
                email_body = f"""
                <html>
                    <body>
                        <h2>Password Reset Request</h2>
                        <p>Hello {user.full_name},</p>
                        <p>We received a request to reset your password. Click the link below to proceed:</p>
                        <p><a href="{reset_link}">Reset Your Password</a></p>
                        <p>Or copy and paste this link: {reset_link}</p>
                        <p>This link will expire in 30 minutes.</p>
                        <p>If you didn't request this, please ignore this email.</p>
                        <p>Regards,<br>Finanza Team</p>
                    </body>
                </html>
                """
                
                # Try to send email
                if EMAIL_AVAILABLE:
                    log_instance.info("Attempting to send password reset email for user_id=%s", user.id)
                    try:
                        result = await send_email(
                            subject="Password Reset Request - Finanza",
                            recipients=[user.email],
                            body=email_body,
                            subtype="html"
                        )
                        log_instance.info("Password reset email sent for user_id=%s", user.id)
                    except Exception as email_error:
                        log_instance.error("Failed to send password reset email for user_id=%s: %s", user.id, email_error, exc_info=True)
                else:
                    log_instance.warning("EMAIL_AVAILABLE is False - email_utils not imported")
                    
            except Exception as token_error:
                print(f"[DEBUG] [FAIL] Error in token generation: {token_error}")
                log_instance.error(f"Error generating reset token: {token_error}", exc_info=True)
        else:
            print(f"[DEBUG] User is None, skipping email send")

        
        # Return SAME message regardless (opaque response)
        return {
            "success": True,
            "message": "If this email is registered, a password reset link has been sent"
        }
        
    except Exception as e:
        log_instance = logging.getLogger(__name__)
        log_instance.error(f"Error in forgot_password: {e}", exc_info=True)
        # Still return success to prevent enumeration
        return {
            "success": True,
            "message": "If this email is registered, a password reset link has been sent"
        }

@auth_v1_router.get("/register/challenge")
async def get_registration_challenge():
    """Issue a short-lived anti-bot registration challenge token (and Turnstile site key if configured)."""
    import os
    from otp_service import otp_service
    nonce = secrets.token_urlsafe(24)
    otp_service._set(f"finanza:regchal:{nonce}", "1", 600)
    return {
        "success": True,
        "challenge_token": nonce,
        "turnstile_site_key": os.getenv("TURNSTILE_SITE_KEY", ""),
    }


@auth_v1_router.post("/register", status_code=status.HTTP_201_CREATED, response_model=dict)
async def register_user_v1(
    request: UserRegisterRequest,
    db_session: SessionDep,
    http_request: Request,
):
    """
    Register a new customer account with jurisdiction screening, strong password policy,
    consent verification, optional initial Transfer PIN setup, and email OTP verification.
    """
    import os
    from jurisdiction_policy import resolve_jurisdiction_profile
    from otp_service import otp_service
    from security_validators import is_disposable_email, validate_banking_password, extract_client_ip
    import transfer_auth as _ta

    # Enforce Admin Settings allow_signups flag
    try:
        from admin_settings_service import AdminSettingsService
        if not await AdminSettingsService.get_setting(db_session, "allow_signups", True):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="New user registrations are currently disabled by administrator."
            )
    except HTTPException:
        raise
    except Exception:
        pass

    # Verify anti-bot registration challenge when provided
    if request.challenge_token is not None:
        chal_key = f"finanza:regchal:{request.challenge_token.strip()}"
        if not request.challenge_token.strip() or not otp_service._get(chal_key):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Security challenge expired. Please refresh and try again."
            )
        otp_service._delete(chal_key)

    # Verify Cloudflare Turnstile if configured on server
    turnstile_secret = os.getenv("TURNSTILE_SECRET_KEY", "").strip()
    if turnstile_secret:
        if not request.turnstile_token:
            raise HTTPException(status_code=400, detail="Human verification challenge is required.")
        try:
            import aiohttp
            async with aiohttp.ClientSession() as _ts_sess:
                async with _ts_sess.post(
                    "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                    data={"secret": turnstile_secret, "response": request.turnstile_token, "remoteip": extract_client_ip(http_request)},
                    timeout=8,
                ) as _ts_resp:
                    _ts_data = await _ts_resp.json()
                    if not _ts_data.get("success"):
                        raise HTTPException(status_code=400, detail="Human verification failed. Please retry.")
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=503, detail="Unable to complete bot verification check.")

    # Validate input
    if not request.full_name or not request.full_name.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Full name is required"
        )

    if not request.email or not request.email.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email is required"
        )

    clean_email = request.email.lower().strip()
    clean_name = request.full_name.strip()

    if is_disposable_email(clean_email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Disposable or temporary email addresses are not permitted for banking accounts."
        )

    if request.confirm_password is not None and request.password != request.confirm_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Passwords do not match"
        )

    pwd_ok, pwd_msg = validate_banking_password(request.password, email=clean_email, full_name=clean_name)
    if not pwd_ok:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=pwd_msg
        )

    if not request.terms_accepted or request.privacy_accepted is False or request.data_processing_accepted is False:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You must accept Terms of Service, Privacy Policy, and Data Processing consent"
        )

    # Enforce country/jurisdiction screening at signup
    j_profile = resolve_jurisdiction_profile(request.country)
    if not j_profile.allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=j_profile.block_reason or "Registrations are not permitted from this jurisdiction."
        )

    clean_acct_type = (request.account_type or "Checking").strip().title()
    if clean_acct_type not in {"Checking", "Savings", "Business"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Account type must be Checking, Savings, or Business."
        )

    chosen_currency = (request.preferred_currency or j_profile.default_currency or "USD").strip().upper()[:3]

    # Validate optional initial Transfer PIN upfront before DB write
    clean_pin = (request.transfer_pin or "").strip()
    if clean_pin:
        _ta.validate_transfer_pin_strength(clean_pin)
    
    # Check if email already exists
    try:
        existing_user = await get_user_by_email(db_session, email=request.email.lower().strip())
        if existing_user:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Email already registered"
            )
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error checking email: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An error occurred during registration"
        )
    
    try:
        # Create new unverified user
        from pydantic import BaseModel as PydanticModel
        class UserData(PydanticModel):
            full_name: str
            email: str
            password: str
        
        user_data = UserData(
            full_name=request.full_name.strip(),
            email=request.email.lower().strip(),
            password=request.password
        )
        
        new_user = await create_user(
            db=db_session,
            user=user_data,
            is_active=True,
            is_verified=False,
            region=j_profile.country_code,
            account_type=clean_acct_type,
            currency=chosen_currency,
            routing_number="021000021" if j_profile.country_code == "US" else None,
        )

        if clean_pin:
            await _ta.set_transfer_pin(db_session, new_user.id, clean_pin)

        if request.phone and request.phone.strip():
            try:
                from crud import get_or_create_user_settings
                us_row = await get_or_create_user_settings(db_session, new_user.id)
                us_row.phone_number = request.phone.strip()[:40]
                db_session.add(us_row)
                await db_session.commit()
            except Exception:
                pass
        
        # Ensure admin_role is set
        if not hasattr(new_user, 'admin_role') or not new_user.admin_role:
            new_user.admin_role = 'STANDARD'
        
        # Set default permissions for new users
        permissions = []
        
        # Generate and dispatch email verification OTP on registration
        otp_sent = False
        try:
            from otp_service import otp_service
            otp_code = await otp_service.create_email_otp(new_user.email)
            if EMAIL_AVAILABLE:
                email_body = (
                    "<html><body>"
                    "<h2>Welcome to Finanza - Verify Your Email</h2>"
                    f"<p>Hello {new_user.full_name},</p>"
                    f"<p>Your 6-digit verification code is: <strong style='font-size:24px;letter-spacing:4px'>{otp_code}</strong></p>"
                    "<p>This code expires in <strong>10 minutes</strong>.</p>"
                    "</body></html>"
                )
                try:
                    await send_email(
                        subject="Verify your Finanza account",
                        recipients=[new_user.email],
                        body=email_body,
                        subtype="html",
                    )
                    otp_sent = True
                except Exception as email_err:
                    log.warning(f"Registration OTP email delivery skipped/failed for {new_user.email}: {email_err}")
        except Exception as otp_err:
            log.warning(f"Registration OTP generation warning: {otp_err}")

        # Audit registration consent & client metadata
        await _record_auth_audit(
            db_session,
            new_user.id,
            "USER_REGISTERED",
            status_val="success",
            reason="Terms and Privacy Policy accepted at signup",
            details={
                "ip_address": extract_client_ip(http_request),
                "user_agent": (http_request.headers.get("user-agent") or "")[:160],
                "country": j_profile.country_code,
                "account_type": clean_acct_type,
                "currency": chosen_currency,
                "has_transfer_pin": bool(clean_pin),
                "terms_accepted": True,
                "privacy_accepted": True if request.privacy_accepted is None else bool(request.privacy_accepted),
                "data_processing_accepted": True if request.data_processing_accepted is None else bool(request.data_processing_accepted),
            },
        )

        # Issue session token; unverified users are restricted from money-movement endpoints until verified
        access_token_expires = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
        access_token = create_access_token(
            data={"sub": new_user.email},
            expires_delta=access_token_expires
        )

        response_data = {
            "email": new_user.email,
            "user_id": new_user.id,
            "full_name": new_user.full_name,
            "account_number": new_user.account_number,
            "account_type": clean_acct_type,
            "region": j_profile.country_code,
            "currency": chosen_currency,
            "has_transfer_pin": bool(clean_pin),
            "is_verified": False,
            "kyc_status": getattr(new_user, "kyc_status", "not_started"),
            "verification_email_sent": otp_sent,
            "access_token": access_token,
            "token_type": "bearer",
            "admin_role": new_user.admin_role,
            "permissions": permissions,
            "redirect_url": "/verify-email"
        }
        
        response = JSONResponse(content=response_data, status_code=status.HTTP_201_CREATED)
        response.set_cookie(
            key="access_token",
            value=access_token,
            httponly=True,
            secure=str(getattr(settings, "ENVIRONMENT", "development")).lower() == "production",
            max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
            samesite="lax",
            path="/",
        )
        
        return response
        
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error during user registration: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred during registration"
        )


@auth_v1_router.post("/verify-email", status_code=status.HTTP_200_OK)
async def verify_email(
    request: Request,
    db_session: SessionDep,
    email: Optional[str] = None,
    code: Optional[str] = None,
):
    """Verify email with 6-digit OTP code (supports JSON body or query params)."""
    if not email or not code:
        try:
            body = await request.json()
            if isinstance(body, dict):
                email = email or body.get("email")
                code = code or body.get("code")
        except Exception:
            pass

    if not email or not code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email and verification code are required"
        )

    try:
        from otp_service import otp_service
        clean_email = email.lower().strip()
        user = await get_user_by_email(db_session, email=clean_email)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or expired verification code"
            )

        if user.is_verified:
            return {
                "success": True,
                "message": "Email is already verified",
                "redirect_url": "/user/kyc" if user.kyc_status != "approved" else "/user/dashboard"
            }

        ok = await otp_service.verify_email_otp(clean_email, code.strip())
        if not ok:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or expired verification code"
            )

        user.is_verified = True
        user.is_active = True
        db_session.add(user)
        await db_session.commit()
        await _record_auth_audit(db_session, user.id, "EMAIL_VERIFIED", status_val="success")

        return {
            "success": True,
            "message": "Email verified successfully",
            "redirect_url": "/user/kyc" if user.kyc_status != "approved" else "/user/dashboard"
        }

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error during email verification: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An error occurred during email verification"
        )


@auth_v1_router.post("/resend-verification-code")
async def resend_verification_code(
    request: Request,
    db_session: SessionDep,
    email: Optional[str] = None,
):
    """
    Resend verification code to user's email.
    """
    
    if not email:
        try:
            body = await request.json()
            if isinstance(body, dict):
                email = body.get("email")
        except Exception:
            pass
    if not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email is required"
        )

    try:
        from otp_service import otp_service
        clean_email = email.lower().strip()
        cd_key = "finanza:otp_cd:" + clean_email
        if otp_service._get(cd_key):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Please wait 60 seconds before requesting another verification code."
            )
        otp_service._set(cd_key, "1", 60)
        user = await get_user_by_email(db_session, email=clean_email)
        if not user:
            return {
                "success": True,
                "message": "If this email is registered, a new verification code has been sent"
            }
        
        if user.is_verified:
            return {
                "success": True,
                "message": "This email is already verified"
            }
        
        code = await otp_service.create_email_otp(user.email)
        
        if EMAIL_AVAILABLE:
            email_body = f"""
            <html><body>
            <h2>Finanza Email Verification</h2>
            <p>Hello {user.full_name},</p>
            <p>Your verification code is: <strong style='font-size:24px;letter-spacing:4px'>{code}</strong></p>
            <p>This code expires in <strong>10 minutes</strong>.</p>
            <p>If you did not request this, please ignore this email.</p>
            <p>Regards,<br>Finanza Team</p>
            </body></html>
            """
            try:
                await send_email(
                    subject="Verify your Finanza account",
                    recipients=[user.email],
                    body=email_body,
                    subtype="html"
                )
                log.info(f"Verification OTP sent to {user.email}")
            except Exception as email_err:
                log.error(f"Failed to send verification email: {email_err}")
        else:
            log.warning(f"EMAIL_AVAILABLE=False — OTP generated but not sent for {user.email}")
        
        return {
            "success": True,
            "message": "Verification code sent to your email"
        }
        
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error resending verification code: {e}", exc_info=True)
        return {
            "success": True,
            "message": "If this email is registered, a new verification code has been sent"
        }

@auth_v1_router.get("/validate-reset-token")
async def validate_reset_token(
    token: str,
    db_session: SessionDep
):
    """
    Validate password reset token - used by reset_password.html on page load
    Returns 200 if valid, 401 if invalid/expired
    """
    try:
        from otp_service import otp_service
        if not token or len(token) < 10:
            raise HTTPException(status_code=401, detail="Invalid or malformed reset token")
        user_id = await otp_service.verify_reset_token(token)
        if user_id is None:
            raise HTTPException(
                status_code=401,
                detail="This reset link is invalid or has expired"
            )
        # Re-store token so it can still be used by the reset-password call
        # (verify_reset_token consumes it, so we put it back with same TTL)
        await otp_service._set("finanza:rst:" + token, str(user_id), 1800)
        return {
            "valid": True,
            "message": "Token is valid — please set your new password"
        }
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="This reset link is invalid or has expired")

@auth_v1_router.post("/reset-password")
async def reset_password(
    payload: dict,
    db_session: SessionDep
):
    """
    Reset user password using reset token
    Expects: {"token": "...", "password": "..."}
    """
    try:
        token = payload.get("token")
        new_password = payload.get("password")
        
        if not token or not new_password:
            raise HTTPException(status_code=422, detail="Token and password are required")
        
        from security_validators import validate_banking_password
        from otp_service import otp_service
        user_id = await otp_service.verify_reset_token(token)
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid or expired reset token")

        result = await db_session.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=401, detail="Invalid or expired reset token")

        pwd_ok, pwd_msg = validate_banking_password(new_password, email=user.email, full_name=user.full_name)
        if not pwd_ok:
            raise HTTPException(status_code=422, detail=pwd_msg)

        from auth_utils import get_password_hash
        from deps import revoke_all_user_sessions
        user.hashed_password = get_password_hash(new_password)
        db_session.add(user)
        await db_session.commit()
        await revoke_all_user_sessions(db_session, user.id)
        await _record_auth_audit(db_session, user.id, "password_reset", status_val="success")
        log.info(f"Password reset completed for user {user_id}")
        return {
            "success": True,
            "message": "Password reset successful. Please log in with your new password.",
            "redirect_url": "/signin"
        }
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error resetting password: {e}")
        raise HTTPException(
            status_code=500,
            detail="An error occurred while resetting password"
        )

def _sanitize_audit_field(val: Optional[str], max_len: int = 128) -> str:
    import re as _re
    cleaned = _re.sub(r"[\r\n\x00-\x1f\x7f]+", " ", str(val or "")).strip()
    return cleaned[:max_len]


def _extract_request_token(request: Request) -> Optional[str]:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        tok = auth_header[7:].strip()
        if tok and tok not in ("cookie-session", "null", "undefined"):
            return tok
    cookie_tok = request.cookies.get("access_token")
    if cookie_tok and cookie_tok not in ("cookie-session", "null", "undefined"):
        return cookie_tok
    return None


@auth_v1_router.post("/audit-log")
async def log_auth_audit(
    request: Request,
    payload: AuditLogEntry,
):
    """
    Log sanitized authentication-related actions for audit trail (rate-limited).
    """
    log_instance = logging.getLogger(__name__)
    try:
        from rate_limiter import rate_limiter
        client_ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
                     or (request.client.host if request.client else "unknown"))
        allowed, _ = rate_limiter.is_allowed(f"audit-log:{client_ip}", max_requests=20, window_seconds=60)
        if not allowed:
            raise HTTPException(status_code=429, detail="Too many audit log requests")

        safe_action = _sanitize_audit_field(payload.action, 64)
        safe_email = _sanitize_audit_field(payload.email, 128)
        safe_ip = _sanitize_audit_field(client_ip, 64)
        safe_ts = _sanitize_audit_field(payload.timestamp, 48)
        log_instance.info(
            "[SCH] AUDIT LOG: action=%s email=%s ip=%s time=%s",
            safe_action, safe_email, safe_ip, safe_ts,
        )
        return {"success": True, "message": "Audit log recorded"}
    except HTTPException:
        raise
    except Exception as e:
        log_instance.error(f"Error logging audit: {e}")
        return {"success": False, "message": "Audit logging failed (non-critical)"}


@auth_v1_router.post("/login-audit", tags=["audit"])
async def log_login_audit(
    request: Request,
    payload: AuditLogEntry,
    current_user: User = Depends(get_current_user),
):
    """
    Log authenticated login audit trail safely.
    """
    log_instance = logging.getLogger(__name__)
    try:
        client_ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
                     or (request.client.host if request.client else "unknown"))
        safe_action = _sanitize_audit_field(payload.action, 64)
        safe_ts = _sanitize_audit_field(payload.timestamp, 48)
        log_instance.info(
            "[SEC] LOGIN AUDIT: action=%s user_id=%s email=%s ip=%s time=%s",
            safe_action, current_user.id, _sanitize_audit_field(current_user.email, 128),
            _sanitize_audit_field(client_ip, 64), safe_ts,
        )
        return {"success": True, "message": "Login audit recorded"}
    except Exception as e:
        log_instance.error(f"Error logging login audit: {e}")
        return {"success": False, "message": "Login audit failed (non-critical)"}


@auth_v1_router.get("/heartbeat")
@auth_v1_router.post("/heartbeat")
async def heartbeat(request: Request, db_session: SessionDep):
    """
    Authenticated heartbeat endpoint for token validation and session keep-alive.
    Returns 401 if token is missing, invalid, revoked, MFA-pending, or account is inactive/locked.
    """
    from auth_utils import decode_access_token_full, is_token_revoked
    from deps import is_user_session_revoked
    from models import User as DBUser

    token = _extract_request_token(request)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

    decoded = decode_access_token_full(token)
    if not decoded or decoded.get("scope") == "mfa_pending" or not decoded.get("sub"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")

    if await is_token_revoked(token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token has been revoked")

    user = (await db_session.execute(select(DBUser).where(DBUser.email == decoded["sub"]))).scalars().first()
    if not user or not user.is_active or getattr(user, "is_suspended", False) or getattr(user, "is_frozen", False):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account inactive or unavailable")

    if await is_user_session_revoked(user.id, token, db_session):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session has been invalidated")

    return {
        "success": True,
        "status": "healthy",
        "token_expiry": decoded.get("exp"),
        "timestamp": datetime.utcnow().isoformat(),
        "message": "Service is operational",
    }


# ==================== SYSTEM STATUS ====================
# Note: Can be accessed without authentication
system_status_router = APIRouter(prefix="/api/v1/system", tags=["system"])


@system_status_router.get("/status")
async def get_system_status():
    """
    Get system status reflecting live AdminSettingsService maintenance mode and health checks.
    """
    log_instance = logging.getLogger(__name__)
    try:
        from admin_settings_service import AdminSettingsService
        maint = bool(AdminSettingsService._settings_cache.get("maintenance_mode", False))
        maint_msg = str(
            AdminSettingsService._settings_cache.get(
                "maintenance_message",
                "Finanza Bank is undergoing scheduled maintenance. Please check back shortly.",
            )
        )
        return {
            "success": True,
            "maintenance": maint,
            "status": "maintenance" if maint else "operational",
            "message": maint_msg if maint else "System is operational",
            "timestamp": datetime.utcnow().isoformat(),
        }
    except Exception as e:
        log_instance.error(f"[SYSTEM-STATUS] Error: {e}")
        return {
            "success": False,
            "maintenance": False,
            "status": "error",
            "message": "Failed to get system status",
            "timestamp": datetime.utcnow().isoformat(),
        }


@auth_v1_router.post("/refresh")
@auth_v1_router.post("/refresh-token")
async def refresh_token(request: Request, db_session: SessionDep):
    """
    Refresh authentication token for silent token refresh.
    Validates full JWT claims, rejects pre-MFA tokens, checks token revocation and user status,
    rotates the HttpOnly cookie, and returns a refreshed token.
    """
    from auth_utils import decode_access_token_full, is_token_revoked
    from deps import is_user_session_revoked
    from models import User as DBUser
    from config import settings as _app_settings

    log_instance = logging.getLogger(__name__)
    try:
        token = _extract_request_token(request)
        if not token:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="No token provided")

        decoded_token = decode_access_token_full(token)
        if not decoded_token:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")

        if decoded_token.get("scope") == "mfa_pending":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="MFA verification required")

        if await is_token_revoked(token):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token has been revoked")

        user_email = decoded_token.get("sub")
        if not user_email:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

        user = (await db_session.execute(select(DBUser).where(DBUser.email == user_email))).scalars().first()
        if not user or not user.is_active or getattr(user, "is_suspended", False) or getattr(user, "is_frozen", False):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User account unavailable")

        if await is_user_session_revoked(user.id, token, db_session):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session revoked")

        token_claims = {"sub": user.email}
        if decoded_token.get("mfa_verified") is True:
            token_claims["mfa_verified"] = True
        if user.is_admin:
            token_claims["is_admin"] = True
            if getattr(user, "admin_role", None):
                token_claims["role"] = user.admin_role

        access_token_expires = timedelta(days=14)
        cookie_max_age = 14 * 24 * 3600
        new_access_token = create_access_token(data=token_claims, expires_delta=access_token_expires)

        log_instance.info("[REFRESH] [OK] Token refreshed for user_id=%s", user.id)
        resp = JSONResponse(
            status_code=200,
            content={
                "success": True,
                "access_token": new_access_token,
                "token_type": "bearer",
                "expires_in": cookie_max_age,
                "message": "Token refreshed successfully",
            },
        )
        resp.set_cookie(
            key="access_token",
            value=new_access_token,
            max_age=cookie_max_age,
            httponly=True,
            secure=str(getattr(_app_settings, "ENVIRONMENT", "development")).lower() == "production",
            samesite="lax",
            path="/",
        )
        return resp
    except HTTPException:
        raise
    except Exception as e:
        log_instance.error(f"[REFRESH] [FAIL] Error refreshing token: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to refresh token",
        )


@auth_v1_router.get("/check-email")
async def check_email_availability(email: str, db_session: SessionDep):
    """Validate email format & domain policy without enumerating existing accounts."""
    from security_validators import is_disposable_email
    clean = (email or "").strip().lower()
    if not clean or "@" not in clean:
        return {"available": False, "valid": False}
    if is_disposable_email(clean):
        return {"available": False, "valid": False, "reason": "Disposable email addresses are not permitted."}
    return {"available": True, "valid": True}


@auth_v1_router.post("/logout")
@auth_v1_router.get("/logout")
async def logout_v1(request: Request, db_session: SessionDep):
    """Clear authentication cookie and mark the current device session as logged out."""
    try:
        import re as _re
        from models import DeviceFingerprint
        from auth_utils import decode_access_token_full
        raw_tok = request.cookies.get("access_token") or request.cookies.get("token") or ""
        if not raw_tok:
            auth_hdr = request.headers.get("authorization") or ""
            if auth_hdr.lower().startswith("bearer "):
                raw_tok = auth_hdr[7:].strip()
        payload = decode_access_token_full(raw_tok) if raw_tok else None
        email = payload.get("sub") if payload else None
        if email:
            u_res = await db_session.execute(select(User).where(User.email == email).limit(1))
            u = u_res.scalars().first()
            if u:
                fly_ip = (request.headers.get("fly-client-ip") or "").strip()
                xff = (request.headers.get("x-forwarded-for") or "").strip()
                client_ip = fly_ip or (xff.split(",")[0].strip() if xff else "") or (request.client.host if request.client else "")
                raw_ua = _re.sub(r"\[(REVOKED|LOGGED_OUT|LOC:[^\]]*)\]\s*", "", (request.headers.get("user-agent") or "")).strip()
                fp_digest = _hashlib.sha256(f"{u.id}|{client_ip}|{raw_ua[:120]}".encode("utf-8")).hexdigest()[:12]
                fp_id = f"dev-{u.id}-{fp_digest}"
                fp = (await db_session.execute(
                    select(DeviceFingerprint).where(
                        DeviceFingerprint.user_id == u.id,
                        DeviceFingerprint.device_id == fp_id,
                    ).limit(1)
                )).scalars().first()
                if not fp:
                    fp = (await db_session.execute(
                        select(DeviceFingerprint)
                        .where(DeviceFingerprint.user_id == u.id)
                        .order_by(DeviceFingerprint.last_used.desc())
                        .limit(1)
                    )).scalars().first()
                if fp:
                    cur_ua = fp.user_agent or ""
                    if "[REVOKED]" not in cur_ua and "[LOGGED_OUT]" not in cur_ua:
                        fp.user_agent = f"[LOGGED_OUT] {cur_ua}".strip()[:250]
                    fp.last_used = datetime.utcnow()
                    db_session.add(fp)
                    await db_session.commit()
    except Exception as lo_err:
        log.debug(f"[LOGOUT] DeviceFingerprint logout mark skipped: {lo_err}")
        try:
            await db_session.rollback()
        except Exception:
            pass

    response = JSONResponse(content={"success": True, "message": "Logged out successfully"})
    response.delete_cookie(key="access_token", path="/")
    response.delete_cookie(key="token", path="/")
    return response


# ==================== 2FA / MFA & CRYPTOGRAPHIC DEVICE BIOMETRICS (WEBAUTHN + STEP-UP) ====================
import hashlib as _hashlib
import json as _json
import webauthn_service as _wa


async def _get_user_biometric_credentials(db_session: SessionDep, user_id: int) -> list:
    from models import UserSettings
    try:
        res = await db_session.execute(select(UserSettings).where(UserSettings.user_id == user_id))
        s = res.scalars().first()
        if s and s.preferences:
            prefs = _json.loads(s.preferences)
            creds = prefs.get("webauthn_credentials", [])
            return creds if isinstance(creds, list) else []
    except Exception:
        pass
    return []


async def _save_user_biometric_credentials(db_session: SessionDep, user_id: int, creds: list) -> None:
    from models import UserSettings
    res = await db_session.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    s = res.scalars().first()
    prefs = {}
    if s and s.preferences:
        try:
            prefs = _json.loads(s.preferences)
            if not isinstance(prefs, dict):
                prefs = {}
        except Exception:
            prefs = {}
    prefs["webauthn_credentials"] = creds
    if s:
        s.preferences = _json.dumps(prefs)
        db_session.add(s)
    else:
        db_session.add(UserSettings(user_id=user_id, preferences=_json.dumps(prefs)))
    await db_session.commit()


def _sanitized_device_list(creds: list) -> list:
    return [
        {
            "credential_id": c.get("credential_id"),
            "device_name": c.get("device_name", "This Device"),
            "created_at": c.get("created_at"),
            "last_used": c.get("last_used"),
            "user_verified": bool(c.get("user_verified", True)),
            "has_public_key": bool(c.get("public_key_pem")),
            "sign_count": c.get("sign_count", 0),
        }
        for c in creds
    ]


def _issue_full_login_response(user: User, remember_me: bool = True) -> JSONResponse:
    import rbac
    from config import settings as _app_settings

    is_admin = user.email == "admin@admin.com" or bool(user.is_admin)
    admin_role = rbac.resolve_admin_role(user) if is_admin else "STANDARD"
    permissions = rbac.get_effective_permissions(user) if is_admin else []
    redirect_url = "/user/admin/dashboard" if is_admin else "/user/dashboard"

    access_token_expires = timedelta(days=14) if remember_me else timedelta(hours=12)
    cookie_max_age = (14 * 24 * 3600) if remember_me else (12 * 3600)
    access_token = create_access_token(
        data={"sub": user.email}, expires_delta=access_token_expires
    )

    resp = JSONResponse(
        status_code=200,
        content={
            "success": True,
            "access_token": access_token,
            "token_type": "bearer",
            "user_id": user.id,
            "email": user.email,
            "full_name": user.full_name,
            "is_admin": is_admin,
            "admin_role": admin_role,
            "permissions": permissions,
            "redirect_url": redirect_url,
        },
    )
    resp.set_cookie(
        key="access_token",
        value=access_token,
        max_age=cookie_max_age,
        httponly=True,
        secure=str(getattr(_app_settings, "ENVIRONMENT", "development")).lower() == "production",
        samesite="lax",
        path="/",
    )
    return resp


@auth_v1_router.post("/mfa-verify")
async def verify_mfa_login(payload: dict, db_session: SessionDep):
    """Complete login after verifying 6-digit TOTP code or 8-character backup code."""
    from auth_utils import decode_access_token_full
    from mfa_service import MFAService

    mfa_token = (payload.get("mfa_token") or "").strip()
    code = (payload.get("code") or "").strip()
    if not mfa_token or not code:
        raise HTTPException(status_code=400, detail="MFA token and verification code are required.")

    decoded = decode_access_token_full(mfa_token)
    if not decoded or decoded.get("scope") != "mfa_pending" or not decoded.get("sub"):
        raise HTTPException(status_code=401, detail="MFA session expired or invalid. Please sign in again.")

    user = await get_user_by_email(db_session, email=decoded["sub"])
    if not user:
        raise HTTPException(status_code=401, detail="Account not found.")

    is_admin = user.email == "admin@admin.com" or bool(user.is_admin)
    if not is_admin and (not getattr(user, "is_active", True) or getattr(user, "is_suspended", False)):
        raise HTTPException(status_code=403, detail="Account is suspended or deactivated.")

    totp_ok = bool(user.mfa_secret) and MFAService.verify_token(user.mfa_secret, code)
    backup_ok = False
    if not totp_ok:
        backup_ok = await MFAService.verify_backup_code(db_session, user.id, code)

    if not (totp_ok or backup_ok):
        await _record_auth_audit(db_session, user.id, "MFA_FAILED", status_val="failed")
        raise HTTPException(status_code=401, detail="Invalid authenticator or backup code.")

    await _record_auth_audit(db_session, user.id, "MFA_VERIFIED", status_val="success")
    return _issue_full_login_response(user, remember_me=bool(decoded.get("remember_me", True)))


@auth_v1_router.post("/biometric/register/options")
async def biometric_register_options(
    request: Request,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Issue WebAuthn platform authenticator creation options (enforces UV=required)."""
    rp_id = ((request.headers.get("x-forwarded-host") or request.url.hostname or "localhost").split(",")[0].split(":")[0].strip().lower())
    challenge = _wa.b64url_encode(secrets.token_bytes(32))
    _wa.store_challenge(challenge, {
        "user_id": current_user.id,
        "email": current_user.email,
        "rp_id": rp_id,
        "action": "register",
    }, ttl_seconds=300)
    existing = await _get_user_biometric_credentials(db_session, current_user.id)
    return {
        "challenge": challenge,
        "rp": {"name": "Finanza Digital Banking", "id": rp_id},
        "user": {
            "id": _wa.b64url_encode(str(current_user.id).encode("utf-8")),
            "name": current_user.email,
            "displayName": current_user.full_name or current_user.email,
        },
        "pubKeyCredParams": [
            {"type": "public-key", "alg": -7},
            {"type": "public-key", "alg": -257},
            {"type": "public-key", "alg": -8},
        ],
        "timeout": 60000,
        "attestation": "none",
        "authenticatorSelection": {
            "authenticatorAttachment": "platform",
            "userVerification": "required",
            "residentKey": "preferred",
        },
        "excludeCredentials": [
            {"type": "public-key", "id": c["credential_id"], "transports": ["internal"]}
            for c in existing if c.get("credential_id")
        ],
    }


@auth_v1_router.post("/biometric/register/verify")
async def biometric_register_verify(
    request: Request,
    payload: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Cryptographically verify WebAuthn attestation, extract public key, and enroll passkey."""
    from models import Notification as DBNotification

    credential_id = (payload.get("credential_id") or "").strip()
    client_data_b64 = (payload.get("clientDataJSON") or "").strip()
    auth_data_b64 = (payload.get("authenticatorData") or "").strip()
    attestation_b64 = (payload.get("attestationObject") or "").strip()
    spki_b64 = (payload.get("publicKey") or "").strip()
    alg_hint = payload.get("publicKeyAlgorithm")
    device_name = (payload.get("device_name") or "This Device").strip()[:80]

    if not credential_id or not client_data_b64:
        raise HTTPException(status_code=400, detail="Missing WebAuthn credential attestation data.")

    try:
        client_data_bytes = _wa.b64url_decode(client_data_b64)
        client_data = _json.loads(client_data_bytes.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid clientDataJSON encoding.")

    challenge = client_data.get("challenge", "")
    rec = _wa.pop_challenge(challenge)
    if not rec or rec.get("action") != "register" or rec.get("user_id") != current_user.id:
        raise HTTPException(status_code=400, detail="Biometric registration challenge expired or invalid.")

    if client_data.get("type") != "webauthn.create":
        raise HTTPException(status_code=400, detail="Invalid WebAuthn ceremony type.")

    expected_rp_id = (rec.get("rp_id") or request.url.hostname or "localhost").lower()
    origin = client_data.get("origin", "")
    if not _wa.is_origin_allowed(origin, expected_rp_id):
        raise HTTPException(status_code=403, detail="Origin mismatch in WebAuthn attestation.")

    auth_bytes = b""
    if attestation_b64:
        try:
            att_obj = _wa.cbor_decode(_wa.b64url_decode(attestation_b64))
            if isinstance(att_obj, dict) and isinstance(att_obj.get("authData"), bytes):
                auth_bytes = att_obj["authData"]
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid WebAuthn attestationObject CBOR.")
    elif auth_data_b64:
        try:
            auth_bytes = _wa.b64url_decode(auth_data_b64)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid authenticatorData encoding.")

    if not auth_bytes:
        raise HTTPException(status_code=400, detail="Missing authenticatorData/attestationObject for key extraction.")

    try:
        parsed_auth = _wa.parse_attested_auth_data(auth_bytes)
    except Exception as parse_err:
        raise HTTPException(status_code=400, detail=f"Invalid authenticatorData structure: {parse_err}")

    if parsed_auth["rp_id_hash"] != _hashlib.sha256(expected_rp_id.encode("utf-8")).digest():
        raise HTTPException(status_code=403, detail="RP ID hash mismatch during biometric registration.")

    if not (parsed_auth["up"] and parsed_auth["uv"]):
        raise HTTPException(
            status_code=403,
            detail="Device biometric / screenlock user verification (UV) was not completed.",
        )

    pub_pem = parsed_auth.get("public_key_pem")
    alg = parsed_auth.get("alg")
    if not pub_pem and spki_b64:
        try:
            pub_pem = _wa.spki_b64url_to_pem(spki_b64)
            alg = int(alg_hint) if alg_hint is not None else -7
        except Exception:
            pub_pem = None

    if not pub_pem:
        raise HTTPException(
            status_code=400,
            detail="Public key could not be extracted from WebAuthn attestation. Please retry with a compliant authenticator.",
        )

    creds = await _get_user_biometric_credentials(db_session, current_user.id)
    if not any(c.get("credential_id") == credential_id for c in creds):
        creds.append({
            "credential_id": credential_id,
            "public_key_pem": pub_pem,
            "alg": alg if alg is not None else -7,
            "sign_count": int(parsed_auth.get("sign_count", 0)),
            "device_name": device_name,
            "user_agent": (request.headers.get("user-agent") or "")[:160],
            "created_at": datetime.utcnow().isoformat() + "Z",
            "last_used": datetime.utcnow().isoformat() + "Z",
            "user_verified": True,
        })
        await _save_user_biometric_credentials(db_session, current_user.id, creds)

    await _record_auth_audit(
        db_session, current_user.id, "BIOMETRIC_ENROLLED", status_val="success",
        details={"device_name": device_name, "credential_id": credential_id[:24]},
    )

    try:
        db_session.add(DBNotification(
            user_id=current_user.id,
            title="Device Biometrics Enrolled",
            message=f"Platform biometric passkey registered for '{device_name}'.",
            notification_type="security",
            is_read=False,
        ))
        await db_session.commit()
    except Exception:
        await db_session.rollback()

    return {"success": True, "message": f"Device biometrics enrolled for {device_name}.", "devices": _sanitized_device_list(creds)}


@auth_v1_router.get("/biometric/devices")
async def list_biometric_devices(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    creds = await _get_user_biometric_credentials(db_session, current_user.id)
    return {"success": True, "devices": _sanitized_device_list(creds)}


@auth_v1_router.delete("/biometric/devices/{credential_id}")
async def delete_biometric_device(
    credential_id: str,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    creds = await _get_user_biometric_credentials(db_session, current_user.id)
    updated = [c for c in creds if c.get("credential_id") != credential_id]
    if len(updated) == len(creds):
        raise HTTPException(status_code=404, detail="Biometric device not found.")
    await _save_user_biometric_credentials(db_session, current_user.id, updated)
    await _record_auth_audit(
        db_session, current_user.id, "BIOMETRIC_REMOVED", status_val="success",
        details={"credential_id": credential_id[:24]},
    )
    return {"success": True, "message": "Biometric device removed.", "devices": _sanitized_device_list(updated)}


@auth_v1_router.post("/biometric/login/options")
async def biometric_login_options(
    request: Request,
    payload: dict,
    db_session: SessionDep,
):
    """Issue WebAuthn assertion options enforcing userVerification='required'."""
    from auth_utils import decode_access_token_full

    mfa_token = (payload.get("mfa_token") or "").strip()
    email = (payload.get("email") or "").strip().lower()
    remember_me = True

    if mfa_token:
        decoded = decode_access_token_full(mfa_token)
        if not decoded or decoded.get("scope") != "mfa_pending" or not decoded.get("sub"):
            raise HTTPException(status_code=401, detail="MFA session expired. Please sign in again.")
        email = decoded["sub"].lower()
        remember_me = bool(decoded.get("remember_me", True))

    rp_id = ((request.headers.get("x-forwarded-host") or request.url.hostname or "localhost").split(",")[0].split(":")[0].strip().lower())
    challenge = _wa.b64url_encode(secrets.token_bytes(32))

    # Discoverable passkey (username-less) flow when user clicks Biometric Sign-In without entering email
    if not email:
        _wa.store_challenge(challenge, {
            "user_id": None,
            "email": None,
            "discoverable": True,
            "rp_id": rp_id,
            "action": "login",
            "remember_me": remember_me,
        }, ttl_seconds=300)
        return {
            "challenge": challenge,
            "rpId": rp_id,
            "timeout": 60000,
            "userVerification": "required",
            "allowCredentials": [],
            "discoverable": True,
        }

    user = await get_user_by_email(db_session, email=email)
    creds = [c for c in await _get_user_biometric_credentials(db_session, user.id) if c.get("public_key_pem")] if user else []
    if not user or not creds:
        raise HTTPException(status_code=404, detail="No compliant biometric passkey available for this request.")

    _wa.store_challenge(challenge, {
        "user_id": user.id,
        "email": user.email,
        "rp_id": rp_id,
        "action": "login",
        "remember_me": remember_me,
    }, ttl_seconds=300)
    return {
        "challenge": challenge,
        "rpId": rp_id,
        "timeout": 60000,
        "userVerification": "required",
        "allowCredentials": [
            {"type": "public-key", "id": c["credential_id"], "transports": ["internal"]}
            for c in creds if c.get("credential_id")
        ],
    }


async def _find_user_by_biometric_credential(
    db_session: SessionDep, credential_id: str, user_handle_b64: str = ""
):
    """Resolve user for discoverable WebAuthn assertions via userHandle hint or credential_id scan."""
    if user_handle_b64:
        try:
            uid_str = _wa.b64url_decode(user_handle_b64).decode("utf-8").strip()
            if uid_str.isdigit():
                u_res = await db_session.execute(select(User).where(User.id == int(uid_str)).limit(1))
                cand_user = u_res.scalars().first()
                if cand_user:
                    creds = await _get_user_biometric_credentials(db_session, cand_user.id)
                    matched = next(
                        (c for c in creds if c.get("credential_id") == credential_id and c.get("public_key_pem")),
                        None,
                    )
                    if matched:
                        return cand_user, creds, matched
        except Exception:
            pass

    from models import UserSettings
    rows_res = await db_session.execute(
        select(UserSettings).where(UserSettings.preferences.contains("webauthn_credentials"))
    )
    for s in rows_res.scalars().all():
        try:
            prefs = _json.loads(s.preferences or "{}")
            creds = prefs.get("webauthn_credentials") if isinstance(prefs, dict) else None
            if not isinstance(creds, list):
                continue
            matched = next(
                (c for c in creds if c.get("credential_id") == credential_id and c.get("public_key_pem")),
                None,
            )
            if matched:
                u_res = await db_session.execute(select(User).where(User.id == s.user_id).limit(1))
                cand_user = u_res.scalars().first()
                if cand_user:
                    return cand_user, creds, matched
        except Exception:
            continue
    return None, [], None


@auth_v1_router.post("/biometric/login/verify")
async def biometric_login_verify(
    request: Request,
    payload: dict,
    db_session: SessionDep,
):
    """Cryptographically verify WebAuthn assertion (signature, rpIdHash, origin, UV, sign_count) and complete login."""
    credential_id = (payload.get("credential_id") or "").strip()
    client_data_b64 = (payload.get("clientDataJSON") or "").strip()
    auth_data_b64 = (payload.get("authenticatorData") or "").strip()
    signature_b64 = (payload.get("signature") or "").strip()

    if not credential_id or not client_data_b64 or not auth_data_b64 or not signature_b64:
        raise HTTPException(
            status_code=400,
            detail="Real device WebAuthn assertion (clientDataJSON, authenticatorData, signature) is required.",
        )

    try:
        client_data_bytes = _wa.b64url_decode(client_data_b64)
        client_data = _json.loads(client_data_bytes.decode("utf-8"))
        auth_bytes = _wa.b64url_decode(auth_data_b64)
        sig_bytes = _wa.b64url_decode(signature_b64)
    except Exception:
        raise HTTPException(status_code=400, detail="Malformed WebAuthn assertion payload.")

    challenge = client_data.get("challenge", "")
    rec = _wa.pop_challenge(challenge)
    if not rec or rec.get("action") != "login":
        raise HTTPException(status_code=401, detail="Biometric challenge expired or invalid.")

    if client_data.get("type") != "webauthn.get":
        raise HTTPException(status_code=400, detail="Invalid WebAuthn assertion type.")

    expected_rp_id = (rec.get("rp_id") or request.url.hostname or "localhost").lower()
    if not _wa.is_origin_allowed(client_data.get("origin", ""), expected_rp_id):
        raise HTTPException(status_code=403, detail="Origin mismatch in WebAuthn assertion.")

    if len(auth_bytes) < 37 or auth_bytes[:32] != _hashlib.sha256(expected_rp_id.encode("utf-8")).digest():
        raise HTTPException(status_code=403, detail="RP ID hash verification failed.")

    if (auth_bytes[32] & 0x05) != 0x05:
        raise HTTPException(
            status_code=403,
            detail="Device biometric / screenlock verification failed (User Verification flag missing).",
        )

    if rec.get("email"):
        user = await get_user_by_email(db_session, email=rec["email"])
        if not user:
            raise HTTPException(status_code=401, detail="Account not found.")
        creds = await _get_user_biometric_credentials(db_session, user.id)
        matched = next((c for c in creds if c.get("credential_id") == credential_id), None)
    else:
        user, creds, matched = await _find_user_by_biometric_credential(
            db_session, credential_id, (payload.get("userHandle") or "").strip()
        )
        if not user:
            raise HTTPException(status_code=401, detail="Unrecognized or legacy biometric credential.")

    is_admin = user.email == "admin@admin.com" or bool(user.is_admin)
    if not is_admin and (not getattr(user, "is_active", True) or getattr(user, "is_suspended", False)):
        raise HTTPException(status_code=403, detail="Account is suspended or deactivated.")

    if not matched or not matched.get("public_key_pem"):
        await _record_auth_audit(db_session, user.id, "BIOMETRIC_LOGIN_FAILED", status_val="failed")
        raise HTTPException(status_code=401, detail="Unrecognized or legacy biometric credential.")

    if not _wa.verify_assertion_signature(
        public_key_pem=matched["public_key_pem"],
        auth_bytes=auth_bytes,
        client_data_bytes=client_data_bytes,
        signature_bytes=sig_bytes,
        alg=matched.get("alg"),
    ):
        await _record_auth_audit(db_session, user.id, "BIOMETRIC_LOGIN_FAILED", status_val="failed", reason="Invalid cryptographic signature")
        raise HTTPException(status_code=401, detail="Biometric cryptographic signature verification failed.")

    import struct as _struct
    new_sign_count = _struct.unpack_from(">I", auth_bytes, 33)[0]
    old_sign_count = int(matched.get("sign_count", 0))
    if old_sign_count > 0 and new_sign_count > 0 and new_sign_count <= old_sign_count:
        await _record_auth_audit(db_session, user.id, "BIOMETRIC_CLONE_DETECTED", status_val="failed")
        raise HTTPException(status_code=403, detail="Authenticator sign count rollback detected. Device blocked.")

    matched["sign_count"] = new_sign_count
    matched["last_used"] = datetime.utcnow().isoformat() + "Z"
    await _save_user_biometric_credentials(db_session, user.id, creds)
    await _record_auth_audit(db_session, user.id, "BIOMETRIC_LOGIN", status_val="success")

    return _issue_full_login_response(user, remember_me=bool(rec.get("remember_me", True)))


@auth_v1_router.get("/transfer-pin/status")
async def transfer_pin_status(
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Return Transfer PIN, biometric/TOTP factors, jurisdictional SCA threshold, and KYC/verification readiness."""
    from transfer_auth import get_user_security_factors
    from jurisdiction_policy import get_user_country_code, resolve_jurisdiction_profile
    factors = await get_user_security_factors(db_session, current_user)
    j_profile = resolve_jurisdiction_profile(get_user_country_code(current_user))
    is_admin = current_user.email == "admin@admin.com" or bool(getattr(current_user, "is_admin", False))
    kyc_status = (getattr(current_user, "kyc_status", "") or "not_started").strip().lower()
    return {
        "success": True,
        **factors,
        "sca_step_up_threshold_usd": float(j_profile.sca_step_up_threshold_usd),
        "country_code": j_profile.country_code,
        "is_verified": True if is_admin else bool(getattr(current_user, "is_verified", False)),
        "kyc_status": kyc_status,
        "kyc_approved": True if is_admin else (kyc_status == "approved"),
    }


@auth_v1_router.post("/transfer-pin/set")
async def set_user_transfer_pin(
    payload: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Set or update the user's 4-6 digit Transfer PIN (verified via banking password or current PIN)."""
    from transfer_auth import get_user_security_factors, set_transfer_pin, verify_transfer_pin

    new_pin = str(payload.get("new_pin") or payload.get("pin") or "").strip()
    current_pin = str(payload.get("current_pin") or "").strip()
    current_password = str(payload.get("current_password") or payload.get("password") or "")

    factors = await get_user_security_factors(db_session, current_user)
    if factors["has_transfer_pin"]:
        if current_pin:
            await verify_transfer_pin(db_session, current_user.id, current_pin)
        elif current_password and verify_password(current_password, current_user.hashed_password):
            pass
        else:
            raise HTTPException(status_code=403, detail="Current Transfer PIN or banking password is required to update your PIN.")
    else:
        if not current_password or not verify_password(current_password, current_user.hashed_password):
            raise HTTPException(status_code=403, detail="Current banking password is required to set a Transfer PIN.")

    await set_transfer_pin(db_session, current_user.id, new_pin)
    await _record_auth_audit(db_session, current_user.id, "TRANSFER_PIN_SET", status_val="success")
    return {"success": True, "message": "Transfer PIN saved. Transfers now require PIN or biometric authorization."}


@auth_v1_router.post("/step-up/options")
async def step_up_options(
    request: Request,
    payload: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Issue step-up challenge for high-risk actions (transfers, beneficiary, security changes)."""
    from transfer_auth import get_user_security_factors
    action = (payload.get("action") or "transfer").strip()[:64]
    creds = [c for c in await _get_user_biometric_credentials(db_session, current_user.id) if c.get("public_key_pem")]
    factors = await get_user_security_factors(db_session, current_user)
    rp_id = ((request.headers.get("x-forwarded-host") or request.url.hostname or "localhost").split(",")[0].split(":")[0].strip().lower())
    challenge = _wa.b64url_encode(secrets.token_bytes(32))
    _wa.store_challenge(challenge, {
        "user_id": current_user.id,
        "email": current_user.email,
        "rp_id": rp_id,
        "action": f"step_up:{action}",
    }, ttl_seconds=180)
    return {
        "success": True,
        "action": action,
        "has_transfer_pin": factors["has_transfer_pin"],
        "has_biometrics": len(creds) > 0,
        "has_totp": factors["has_totp"],
        "challenge": challenge,
        "rpId": rp_id,
        "timeout": 60000,
        "userVerification": "required",
        "allowCredentials": [
            {"type": "public-key", "id": c["credential_id"], "transports": ["internal"]}
            for c in creds
        ],
    }


@auth_v1_router.post("/step-up/verify")
async def step_up_verify(
    request: Request,
    payload: dict,
    db_session: SessionDep,
    current_user: User = Depends(get_current_user),
):
    """Verify step-up via Transfer PIN, WebAuthn biometric assertion, OR TOTP code and return single-use X-Step-Up-Token."""
    from mfa_service import MFAService
    from transfer_auth import verify_transfer_pin
    action = (payload.get("action") or "transfer").strip()[:64]
    pin = (payload.get("pin") or "").strip()
    totp_code = (payload.get("code") or "").strip()

    if pin:
        await verify_transfer_pin(db_session, current_user.id, pin)
        token = _wa.issue_step_up_token(current_user.id, action=action, ttl_seconds=300)
        await _record_auth_audit(db_session, current_user.id, "STEP_UP_TRANSFER_PIN", status_val="success", details={"action": action})
        return {"success": True, "step_up_token": token, "expires_in": 300}

    if totp_code:
        if not current_user.mfa_secret or not MFAService.verify_token(current_user.mfa_secret, totp_code):
            raise HTTPException(status_code=401, detail="Invalid authenticator code for step-up verification.")
        token = _wa.issue_step_up_token(current_user.id, action=action, ttl_seconds=300)
        await _record_auth_audit(db_session, current_user.id, "STEP_UP_TOTP", status_val="success", details={"action": action})
        return {"success": True, "step_up_token": token, "expires_in": 300}

    credential_id = (payload.get("credential_id") or "").strip()
    client_data_b64 = (payload.get("clientDataJSON") or "").strip()
    auth_data_b64 = (payload.get("authenticatorData") or "").strip()
    signature_b64 = (payload.get("signature") or "").strip()
    if not credential_id or not client_data_b64 or not auth_data_b64 or not signature_b64:
        raise HTTPException(status_code=400, detail="Provide either TOTP code or WebAuthn biometric assertion.")

    try:
        client_data_bytes = _wa.b64url_decode(client_data_b64)
        client_data = _json.loads(client_data_bytes.decode("utf-8"))
        auth_bytes = _wa.b64url_decode(auth_data_b64)
        sig_bytes = _wa.b64url_decode(signature_b64)
    except Exception:
        raise HTTPException(status_code=400, detail="Malformed WebAuthn step-up payload.")

    rec = _wa.pop_challenge(client_data.get("challenge", ""))
    if not rec or rec.get("user_id") != current_user.id or rec.get("action") != f"step_up:{action}":
        raise HTTPException(status_code=401, detail="Step-up challenge expired or invalid.")

    expected_rp_id = (rec.get("rp_id") or request.url.hostname or "localhost").lower()
    if not _wa.is_origin_allowed(client_data.get("origin", ""), expected_rp_id):
        raise HTTPException(status_code=403, detail="Origin mismatch in step-up assertion.")
    if len(auth_bytes) < 37 or auth_bytes[:32] != _hashlib.sha256(expected_rp_id.encode("utf-8")).digest():
        raise HTTPException(status_code=403, detail="RP ID mismatch in step-up assertion.")
    if (auth_bytes[32] & 0x05) != 0x05:
        raise HTTPException(status_code=403, detail="User verification flag missing.")

    creds = await _get_user_biometric_credentials(db_session, current_user.id)
    matched = next((c for c in creds if c.get("credential_id") == credential_id), None)
    if not matched or not matched.get("public_key_pem"):
        raise HTTPException(status_code=401, detail="Unrecognized biometric credential.")

    if not _wa.verify_assertion_signature(matched["public_key_pem"], auth_bytes, client_data_bytes, sig_bytes, matched.get("alg")):
        raise HTTPException(status_code=401, detail="Step-up biometric signature verification failed.")

    token = _wa.issue_step_up_token(current_user.id, action=action, ttl_seconds=300)
    await _record_auth_audit(db_session, current_user.id, "STEP_UP_BIOMETRIC", status_val="success", details={"action": action})
    return {"success": True, "step_up_token": token, "expires_in": 300}
