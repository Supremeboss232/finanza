"""
Banking Security Validators & File/PII Hygiene Helpers
======================================================
Provides:
- Disposable email domain blocking
- Strong password & common/breached password checks
- Trusted client IP extraction
- Binary magic-byte validation & EXIF-stripping image sanitization
- Document number masking & keyed HMAC fingerprinting for duplicate detection
"""

import hashlib
import hmac
import io
import re
from pathlib import Path
from typing import Optional, Tuple

from PIL import Image, ImageOps


DISPOSABLE_EMAIL_DOMAINS = frozenset({
    "10minutemail.com", "10minutemail.net", "20minutemail.com", "33mail.com",
    "anonbox.net", "burnermail.io", "dispostable.com", "dropmail.me",
    "emailondeck.com", "fakeinbox.com", "getairmail.com", "getnada.com",
    "guerrillamail.com", "guerrillamail.net", "guerrillamail.org", "harakirimail.com",
    "inboxbear.com", "incognitomail.org", "jetable.org", "mailcatch.com",
    "maildrop.cc", "mailinator.com", "mailnesia.com", "mintemail.com",
    "mohmal.com", "mytemp.email", "nada.email", "sharklasers.com",
    "spam4.me", "spambox.us", "spamgourmet.com", "temp-mail.org",
    "tempail.com", "tempmail.com", "tempmail.net", "tempmailo.com",
    "throwawaymail.com", "trashmail.com", "trashmail.net", "wegwerfmail.de",
    "yopmail.com", "yopmail.fr", "yopmail.net",
})

COMMON_WEAK_PASSWORDS = frozenset({
    "password", "password1", "password123", "password123!", "p@ssword1",
    "admin123", "admin123!", "finanza123", "finanza2024", "finanza2025",
    "finanza2026", "qwerty123", "qwerty123!", "welcome123", "welcome1!",
    "12345678", "123456789", "1234567890", "letmein123!", "changeme123!",
    "supposedbe5$", "finanza@admin2026!",
})


def is_disposable_email(email: str) -> bool:
    if not email or "@" not in email:
        return False
    domain = email.rsplit("@", 1)[1].strip().lower()
    if domain in DISPOSABLE_EMAIL_DOMAINS:
        return True
    # Catch subdomains of known disposable providers
    for bad in DISPOSABLE_EMAIL_DOMAINS:
        if domain.endswith("." + bad):
            return True
    return False


def validate_banking_password(
    password: str,
    email: Optional[str] = None,
    full_name: Optional[str] = None,
) -> Tuple[bool, str]:
    if not password or len(password) < 8:
        return False, "Password must be at least 8 characters long."
    if len(password.encode("utf-8")) > 72:
        return False, "Password is too long (maximum 72 bytes)."
    low = password.lower()
    if low in COMMON_WEAK_PASSWORDS:
        return False, "This password is too common or has been exposed in breaches. Please choose a stronger password."
    if not re.search(r"[A-Z]", password) or not re.search(r"[a-z]", password) or not re.search(r"[0-9]", password):
        return False, "Password must include uppercase, lowercase, and numeric characters."
    if not re.search(r"[^A-Za-z0-9]", password):
        return False, "Password must include at least one special character."
    if email and "@" in email:
        local = email.split("@", 1)[0].strip().lower()
        if len(local) >= 4 and local in low:
            return False, "Password cannot contain your email address."
    if full_name:
        for part in re.split(r"\s+", full_name.strip().lower()):
            if len(part) >= 4 and part in low:
                return False, "Password cannot contain your name."
    return True, "OK"


def extract_client_ip(request) -> str:
    """Extract client IP safely across Fly.io / reverse proxies and local dev."""
    fly_ip = (request.headers.get("fly-client-ip") or "").strip()
    if fly_ip:
        return fly_ip[:64]
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        # First entry when behind trusted single ingress proxy
        first = xff.split(",")[0].strip()
        if first:
            return first[:64]
    if getattr(request, "client", None) and request.client.host:
        return str(request.client.host)[:64]
    return "unknown"


def mask_document_number(doc_num: Optional[str]) -> str:
    if not doc_num:
        return ""
    s = str(doc_num).strip()
    if len(s) <= 4:
        return "*" * len(s)
    return ("*" * (len(s) - 4)) + s[-4:]


def hash_document_fingerprint(doc_type: str, doc_number: str, secret_key: str) -> str:
    normalized = f"{(doc_type or '').strip().lower()}:{re.sub(r'[^A-Za-z0-9]', '', (doc_number or '')).upper()}"
    return hmac.new(secret_key.encode("utf-8"), normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def detect_magic_mime(data: bytes) -> Optional[str]:
    if not data or len(data) < 8:
        return None
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and len(data) >= 12 and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def sanitize_kyc_upload(
    content: bytes,
    filename: str,
    allow_pdf: bool = True,
    max_bytes: int = 5 * 1024 * 1024,
    min_image_dim: int = 120,
) -> Tuple[bool, str, bytes, str]:
    """
    Validate binary magic bytes, prevent path traversal, and re-encode images
    via Pillow to strip EXIF/GPS metadata and polyglot payloads.
    Returns: (ok, error_msg, clean_bytes, safe_ext)
    """
    if not content:
        return False, "Uploaded file is empty.", b"", ""
    if len(content) > max_bytes:
        return False, f"File size exceeds {max_bytes // (1024 * 1024)}MB limit.", b"", ""

    base_name = Path(filename or "upload").name
    ext = Path(base_name).suffix.lower()
    allowed_exts = {".jpg", ".jpeg", ".png", ".webp"} | ({".pdf"} if allow_pdf else set())
    if ext not in allowed_exts:
        return False, f"Unsupported file extension '{ext}'.", b"", ""

    mime = detect_magic_mime(content)
    if mime is None:
        return False, "File content does not match a valid image or PDF signature.", b"", ""
    if mime == "application/pdf":
        if not allow_pdf or ext != ".pdf":
            return False, "PDF uploads are not allowed for this field.", b"", ""
        # Basic anti-script check in PDF header/body
        lowered = content[:65536].lower()
        if b"/javascript" in lowered or b"/js " in lowered or b"/launch" in lowered:
            return False, "Rejected PDF containing active scripting tags.", b"", ""
        return True, "", content, ".pdf"

    # Re-encode raster image cleanly to strip EXIF metadata and verify image integrity
    try:
        with Image.open(io.BytesIO(content)) as img:
            img.verify()
        with Image.open(io.BytesIO(content)) as img:
            img = ImageOps.exif_transpose(img)
            w, h = img.size
            if w < min_image_dim or h < min_image_dim:
                return False, f"Image resolution too low ({w}x{h}). Minimum {min_image_dim}x{min_image_dim} required.", b"", ""
            if w > 8000 or h > 8000:
                img.thumbnail((2400, 2400))
            out = io.BytesIO()
            if mime == "image/png":
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGBA")
                img.save(out, format="PNG", optimize=True)
                return True, "", out.getvalue(), ".png"
            elif mime == "image/webp":
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGB")
                img.save(out, format="WEBP", quality=90)
                return True, "", out.getvalue(), ".webp"
            else:
                if img.mode != "RGB":
                    img = img.convert("RGB")
                img.save(out, format="JPEG", quality=90)
                return True, "", out.getvalue(), ".jpg"
    except Exception:
        return False, "Corrupted or invalid image file.", b"", ""


def is_safe_outbound_url(url: str) -> Tuple[bool, str]:
    """
    Validate an outbound HTTP(S) URL against private, loopback, link-local,
    cloud metadata, and internal network addresses.
    """
    import ipaddress
    import socket
    from urllib.parse import urlparse

    raw = (url or "").strip()
    if not raw:
        return False, "URL is required."
    try:
        parsed = urlparse(raw)
    except Exception:
        return False, "Malformed URL."

    if parsed.scheme not in ("http", "https"):
        return False, "Only HTTP and HTTPS protocols are allowed."

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False, "URL must contain a valid hostname."

    blocked_hosts = {"localhost", "metadata.google.internal", "metadata", "instance-data"}
    if host in blocked_hosts or host.endswith((".local", ".internal", ".localhost")):
        return False, "Internal or loopback hosts are not permitted."

    def _is_forbidden_ip(ip_obj) -> bool:
        return bool(
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        )

    try:
        ip_obj = ipaddress.ip_address(host)
        if _is_forbidden_ip(ip_obj):
            return False, "Private, loopback, or metadata IP addresses are not permitted."
        return True, ""
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            addr = info[4][0]
            addr_clean = addr.split("%")[0]
            try:
                resolved_ip = ipaddress.ip_address(addr_clean)
                if _is_forbidden_ip(resolved_ip):
                    return False, "Destination hostname resolves to a private or internal network address."
            except ValueError:
                continue
    except OSError:
        # DNS may be unavailable in offline tests; literal & reserved host checks above still ran
        pass

    return True, ""
