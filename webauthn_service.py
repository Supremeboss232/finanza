"""
Real Cryptographic WebAuthn (FIDO2 / Passkey) & Step-Up Verification Service
=============================================================================
Implements genuine cryptographic attestation key extraction and assertion
signature verification using `cryptography` (ES256, RS256, Ed25519), minimal
RFC 8949 CBOR decoding, rpIdHash & origin validation, UP/UV flag enforcement,
sign_count rollback detection, and dynamic-linked step-up challenges.
"""

import base64
import hashlib
import json
import secrets
import struct
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa

from otp_service import otp_service


_WEBAUTHN_CHALLENGE_PREFIX = "finanza:webauthn:chal:"
_STEP_UP_TOKEN_PREFIX = "finanza:webauthn:stepup:"


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(val: str) -> bytes:
    if not isinstance(val, str) or not val:
        raise ValueError("Empty base64url value")
    pad = "=" * ((4 - len(val) % 4) % 4)
    return base64.urlsafe_b64decode(val + pad)


# ---------------------------------------------------------------------------
# Minimal RFC 8949 CBOR Decoder (covers WebAuthn attestationObject & COSE keys)
# ---------------------------------------------------------------------------
def _cbor_decode_item(buf: bytes, pos: int) -> Tuple[Any, int]:
    if pos >= len(buf):
        raise ValueError("Unexpected end of CBOR data")
    initial = buf[pos]
    pos += 1
    major = initial >> 5
    addl = initial & 0x1F

    def _read_uint(ai: int, p: int) -> Tuple[int, int]:
        if ai < 24:
            return ai, p
        if ai == 24:
            return buf[p], p + 1
        if ai == 25:
            return struct.unpack_from(">H", buf, p)[0], p + 2
        if ai == 26:
            return struct.unpack_from(">I", buf, p)[0], p + 4
        if ai == 27:
            return struct.unpack_from(">Q", buf, p)[0], p + 8
        raise ValueError(f"Unsupported CBOR additional info: {ai}")

    if major == 0:  # unsigned int
        return _read_uint(addl, pos)
    if major == 1:  # negative int (-1 - n)
        val, pos = _read_uint(addl, pos)
        return -1 - val, pos
    if major == 2:  # byte string
        length, pos = _read_uint(addl, pos)
        end = pos + length
        if end > len(buf):
            raise ValueError("CBOR byte string truncated")
        return buf[pos:end], end
    if major == 3:  # text string
        length, pos = _read_uint(addl, pos)
        end = pos + length
        if end > len(buf):
            raise ValueError("CBOR text string truncated")
        return buf[pos:end].decode("utf-8"), end
    if major == 4:  # array
        if addl == 31:
            arr = []
            while buf[pos] != 0xFF:
                item, pos = _cbor_decode_item(buf, pos)
                arr.append(item)
            return arr, pos + 1
        length, pos = _read_uint(addl, pos)
        arr = []
        for _ in range(length):
            item, pos = _cbor_decode_item(buf, pos)
            arr.append(item)
        return arr, pos
    if major == 5:  # map
        if addl == 31:
            mp = {}
            while buf[pos] != 0xFF:
                k, pos = _cbor_decode_item(buf, pos)
                v, pos = _cbor_decode_item(buf, pos)
                mp[k] = v
            return mp, pos + 1
        length, pos = _read_uint(addl, pos)
        mp = {}
        for _ in range(length):
            k, pos = _cbor_decode_item(buf, pos)
            v, pos = _cbor_decode_item(buf, pos)
            mp[k] = v
        return mp, pos
    if major == 6:  # tag
        _tag, pos = _read_uint(addl, pos)
        return _cbor_decode_item(buf, pos)
    if major == 7:  # simple / float
        if addl == 20:
            return False, pos
        if addl == 21:
            return True, pos
        if addl in (22, 23):
            return None, pos
        if addl == 24:
            return buf[pos], pos + 1
        if addl == 25:
            return struct.unpack_from(">e", buf, pos)[0], pos + 2
        if addl == 26:
            return struct.unpack_from(">f", buf, pos)[0], pos + 4
        if addl == 27:
            return struct.unpack_from(">d", buf, pos)[0], pos + 8
        if addl < 20:
            return addl, pos
        raise ValueError(f"Unsupported CBOR simple type: {addl}")
    raise ValueError(f"Unsupported CBOR major type: {major}")


def cbor_decode(buf: bytes) -> Any:
    val, _ = _cbor_decode_item(buf, 0)
    return val


def _cose_to_public_key_pem(cose_map: dict) -> Tuple[str, int]:
    """Convert a COSE_Key map into (PEM_str, cose_alg_int)."""
    if not isinstance(cose_map, dict):
        raise ValueError("Invalid COSE key structure")
    kty = cose_map.get(1)
    alg = cose_map.get(3)

    if kty == 2:  # EC2
        crv = cose_map.get(-1)
        x_bytes = cose_map.get(-2)
        y_bytes = cose_map.get(-3)
        if crv != 1 or not isinstance(x_bytes, bytes) or not isinstance(y_bytes, bytes):
            raise ValueError("Only P-256 EC2 keys are supported for ES256")
        x = int.from_bytes(x_bytes, "big")
        y = int.from_bytes(y_bytes, "big")
        pub_numbers = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1())
        pub_key = pub_numbers.public_key()
        pem = pub_key.public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")
        return pem, int(alg if alg is not None else -7)

    if kty == 3:  # RSA
        n_bytes = cose_map.get(-1)
        e_bytes = cose_map.get(-2)
        if not isinstance(n_bytes, bytes) or not isinstance(e_bytes, bytes):
            raise ValueError("Invalid RSA COSE key parameters")
        n = int.from_bytes(n_bytes, "big")
        e = int.from_bytes(e_bytes, "big")
        pub_key = rsa.RSAPublicNumbers(e, n).public_key()
        pem = pub_key.public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")
        return pem, int(alg if alg is not None else -257)

    if kty == 1:  # OKP (Ed25519)
        crv = cose_map.get(-1)
        x_bytes = cose_map.get(-2)
        if crv != 6 or not isinstance(x_bytes, bytes):
            raise ValueError("Only Ed25519 OKP keys are supported")
        pub_key = ed25519.Ed25519PublicKey.from_public_bytes(x_bytes)
        pem = pub_key.public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")
        return pem, int(alg if alg is not None else -8)

    raise ValueError(f"Unsupported COSE kty: {kty}")


def spki_b64url_to_pem(spki_b64url: str) -> str:
    raw = b64url_decode(spki_b64url)
    pub_key = serialization.load_der_public_key(raw)
    return pub_key.public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")


def parse_attested_auth_data(auth_bytes: bytes) -> Dict[str, Any]:
    """
    Parse WebAuthn authenticatorData (with optional AT attestedCredentialData).
    Returns rp_id_hash, flags, sign_count, and if AT bit set: credential_id, public_key_pem, alg.
    """
    if len(auth_bytes) < 37:
        raise ValueError("authenticatorData too short")
    rp_id_hash = auth_bytes[:32]
    flags = auth_bytes[32]
    sign_count = struct.unpack_from(">I", auth_bytes, 33)[0]

    result: Dict[str, Any] = {
        "rp_id_hash": rp_id_hash,
        "flags": flags,
        "up": bool(flags & 0x01),
        "uv": bool(flags & 0x04),
        "at": bool(flags & 0x40),
        "sign_count": sign_count,
        "credential_id": None,
        "public_key_pem": None,
        "alg": None,
    }
    if flags & 0x40:
        if len(auth_bytes) < 55:
            raise ValueError("Truncated attestedCredentialData")
        cred_id_len = struct.unpack_from(">H", auth_bytes, 53)[0]
        cred_end = 55 + cred_id_len
        if len(auth_bytes) < cred_end:
            raise ValueError("Truncated credentialId in authData")
        cred_id_bytes = auth_bytes[55:cred_end]
        cose_key, _next_pos = _cbor_decode_item(auth_bytes, cred_end)
        pem, alg = _cose_to_public_key_pem(cose_key)
        result["credential_id"] = b64url_encode(cred_id_bytes)
        result["public_key_pem"] = pem
        result["alg"] = alg
    return result


def is_origin_allowed(origin: str, expected_rp_id: str) -> bool:
    if not origin or not isinstance(origin, str):
        return False
    parsed = urlparse(origin)
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    expected = (expected_rp_id or "").lower()
    if host != expected and not host.endswith("." + expected):
        return False
    # WebAuthn requires HTTPS except localhost / 127.0.0.1 in development
    if parsed.scheme == "https":
        return True
    from config import settings as _wa_settings
    is_prod = str(getattr(_wa_settings, "ENVIRONMENT", "development")).lower() == "production"
    if parsed.scheme == "http" and (host in ("localhost", "127.0.0.1") or (not is_prod and host == "testserver")):
        return True
    return False


def verify_assertion_signature(
    public_key_pem: str,
    auth_bytes: bytes,
    client_data_bytes: bytes,
    signature_bytes: bytes,
    alg: Optional[int] = -7,
) -> bool:
    """Cryptographically verify WebAuthn assertion signature over authData || SHA256(clientDataJSON)."""
    try:
        pub_key = serialization.load_pem_public_key(public_key_pem.encode("ascii"))
    except Exception:
        return False

    signed_payload = auth_bytes + hashlib.sha256(client_data_bytes).digest()
    try:
        if isinstance(pub_key, ec.EllipticCurvePublicKey):
            pub_key.verify(signature_bytes, signed_payload, ec.ECDSA(hashes.SHA256()))
            return True
        if isinstance(pub_key, rsa.RSAPublicKey):
            pub_key.verify(signature_bytes, signed_payload, padding.PKCS1v15(), hashes.SHA256())
            return True
        if isinstance(pub_key, ed25519.Ed25519PublicKey):
            pub_key.verify(signature_bytes, signed_payload)
            return True
        return False
    except InvalidSignature:
        return False
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Challenge & Step-Up Token Persistence (Redis-backed with Memory Fallback)
# ---------------------------------------------------------------------------
def store_challenge(challenge: str, record: Dict[str, Any], ttl_seconds: int = 300) -> None:
    record_with_exp = {**record, "exp": time.time() + ttl_seconds}
    otp_service._set(_WEBAUTHN_CHALLENGE_PREFIX + challenge, json.dumps(record_with_exp), ttl_seconds)


def pop_challenge(challenge: str) -> Optional[Dict[str, Any]]:
    if not challenge:
        return None
    key = _WEBAUTHN_CHALLENGE_PREFIX + challenge
    raw = otp_service._get(key)
    if raw is None:
        return None
    otp_service._delete(key)
    try:
        rec = json.loads(raw)
        if rec.get("exp", 0) < time.time():
            return None
        return rec
    except Exception:
        return None


def issue_step_up_token(user_id: int, action: str, ttl_seconds: int = 300) -> str:
    token = secrets.token_urlsafe(32)
    payload = {"user_id": user_id, "action": action, "exp": time.time() + ttl_seconds}
    otp_service._set(_STEP_UP_TOKEN_PREFIX + token, json.dumps(payload), ttl_seconds)
    return token


def consume_step_up_token(token: str, user_id: int, action: Optional[str] = None) -> bool:
    if not token:
        return False
    key = _STEP_UP_TOKEN_PREFIX + token
    raw = otp_service._get(key)
    if raw is None:
        return False
    try:
        rec = json.loads(raw)
    except Exception:
        return False
    if rec.get("exp", 0) < time.time():
        otp_service._delete(key)
        return False
    if rec.get("user_id") != user_id:
        return False
    if action and rec.get("action") not in (action, "any"):
        return False
    otp_service._delete(key)
    return True
