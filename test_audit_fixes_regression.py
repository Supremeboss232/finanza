"""Regression tests for security, runtime, money-integrity, and route-auth fixes."""

import hashlib
import json
import os
import re
import struct
import time

os.environ.setdefault("USE_LOCAL_DB", "true")

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient


AUTH_KEYS = (
    "user", "admin", "auth", "token", "permission", "scope", "role",
    "require", "verify", "api_key", "signature", "guard",
)

PUBLIC_ALLOWLIST = [
    r"^/(health|manifest\.json|sw\.js|404(\.html)?)$",
    r"^/api/config$",
    r"^/api/v1/config(/allow-signups|/maintenance-mode)?$",
    r"^/api/v1/system/status$",
    r"^/api/v1/auth/(login|forgot-password|resend-verification-code|reset-password|"
    r"check-email|heartbeat|logout|login-audit|signup|register(/challenge)?|csrf-token|refresh|"
    r"biometric/login/options|biometric/login/verify)$",
    r"^/api/v1/support/(public|track)$",
    r"^/auth/(login|register|logout|token|signup)$",
    r"^/(logout|user/logout)$",
    r"^/api/v1/audit/(login|page-access|dashboard-session)$",
    r"^/webhooks/.*$",
    r"^/api/v1/settlement/(webhook|ach)$",
    r"^/(static/)?[a-z0-9_\-]*(\.html)?$",
    r"^/(dashboard(/signup)?|signin|signup|forgot-password|reset-password)$",
]
_ALLOW_RX = [re.compile(p) for p in PUBLIC_ALLOWLIST]


def _dep_names(dep, acc):
    if dep is None:
        return
    call = getattr(dep, "call", None)
    if call is not None:
        acc.append(getattr(call, "__name__", str(call)).lower())
    for d in getattr(dep, "dependencies", []) or []:
        _dep_names(d, acc)


def _walk_routes(routes, prefix="", extra=()):
    for r in routes:
        if type(r).__name__ == "_IncludedRouter":
            ctx = r.include_context
            ex = list(extra)
            for d in (getattr(ctx, "dependencies", None) or []):
                ex.append(getattr(getattr(d, "dependency", d), "__name__", str(d)).lower())
            for d in (getattr(r.original_router, "dependencies", None) or []):
                ex.append(getattr(getattr(d, "dependency", d), "__name__", str(d)).lower())
            yield from _walk_routes(r.original_router.routes, prefix + (getattr(ctx, "prefix", "") or ""), ex)
        elif isinstance(r, APIRoute):
            acc = list(extra)
            _dep_names(r.dependant, acc)
            yield prefix + r.path, sorted(r.methods), acc


def test_every_route_is_authenticated_or_allowlisted():
    import main

    offenders = []
    for path, methods, deps in _walk_routes(main.app.routes):
        if any(k in d for d in deps for k in AUTH_KEYS):
            continue
        if any(rx.match(path) for rx in _ALLOW_RX) and set(methods) <= {"GET", "HEAD", "POST", "OPTIONS"}:
            continue
        offenders.append(f"{','.join(methods)} {path}")
    assert not offenders, "Unauthenticated routes not on allow-list:\n" + "\n".join(sorted(offenders))


def test_lending_idor_admin_and_reporting_and_websocket(monkeypatch):
    import main
    import routers.auth_v1_api as auth_v1
    from rate_limiter_service import get_rate_limiter
    from starlette.websockets import WebSocketDisconnect

    async def _noop_email(*args, **kwargs):
        return {"success": True}

    monkeypatch.setattr(auth_v1, "send_email", _noop_email, raising=False)
    get_rate_limiter().requests.clear()
    with TestClient(main.app) as client:
        # 1. Reporting routes no longer raise NameError; reject anon and serve admin
        assert client.get("/api/v1/reports/tasks").status_code in (401, 403)
        assert client.get("/api/v1/reports/schedules").status_code in (401, 403)

        # Register two regular users (Alice & Bob)
        tokens = {}
        for email in ("alice_audit@example.com", "bob_audit@example.com"):
            reg = client.post("/api/v1/auth/register", json={
                "email": email,
                "password": "StrongPassword!123",
                "full_name": email.split("@")[0] + " User",
                "terms_accepted": True,
                "privacy_accepted": True,
            })
            assert reg.status_code == 201, reg.text
            tokens[email] = reg.json()["access_token"]
        alice_hdr = {"Authorization": f"Bearer {tokens['alice_audit@example.com']}"}
        bob_hdr = {"Authorization": f"Bearer {tokens['bob_audit@example.com']}"}

        # 2. Unauthenticated WebSocket on /api/v1/realtime/ws/{client_id} must be rejected
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/api/v1/realtime/ws/999"):
                pass
        assert exc_info.value.code == 1008

        # 3. Non-admin cannot charge-off loans or view /api/v1/reports/tasks
        assert client.get("/api/v1/reports/tasks", headers=alice_hdr).status_code == 403
        assert client.post("/api/v1/loans/1/charge-off?principal_amount=10&interest_amount=1", headers=alice_hdr).status_code == 403
        assert client.post("/api/v1/loans/1/collections/escalate", headers=alice_hdr, json={"reason": "test"}).status_code == 403
        assert client.post("/api/v1/loans/1/modification/1/approve", headers=alice_hdr, json={"approved_by": 1}).status_code == 403

        # 4. Create a loan for Alice directly via sync DB, verify Bob gets 403 IDOR block and Alice gets 200
        from deps import SyncSessionLocal
        from models import Loan, User

        with SyncSessionLocal() as db:
            alice = db.query(User).filter(User.email == "alice_audit@example.com").first()
            loan = Loan(user_id=alice.id, amount=1000.0, interest_rate=5.0, term_months=12, status="active")
            db.add(loan)
            db.commit()
            db.refresh(loan)
            alice_loan_id = loan.id

        assert client.get(f"/api/v1/loans/{alice_loan_id}/schedule", headers=bob_hdr).status_code == 403
        assert client.get(f"/api/v1/loans/{alice_loan_id}/payment-history", headers=bob_hdr).status_code == 403
        sched_resp = client.get(f"/api/v1/loans/{alice_loan_id}/schedule", headers=alice_hdr)
        assert sched_resp.status_code == 200, sched_resp.text
        assert sched_resp.json()["success"] is True

        # 5. KYC-unapproved user cannot submit ACH payment rail transfer
        ach_resp = client.post(
            "/api/v1/payments/ach",
            headers=alice_hdr,
            json={"receiving_account": "123456789", "receiving_routing": "021000021", "amount": 50.0},
        )
        assert ach_resp.status_code == 403

        # 6. Admin can access reporting tasks & schedules without NameError
        from config import settings
        admin_tok = client.post("/api/v1/auth/login", data={"username": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD}).json()["access_token"]
        admin_hdr = {"Authorization": f"Bearer {admin_tok}"}
        assert client.get("/api/v1/reports/tasks", headers=admin_hdr).status_code == 200
        assert client.get("/api/v1/reports/schedules", headers=admin_hdr).status_code == 200
        assert client.get("/api/v1/reports/task/nonexistent/status", headers=admin_hdr).status_code == 200



def test_crypto_vault_audit_chain_csrf_and_jurisdiction_engine(monkeypatch):
    import pyotp
    from fastapi.testclient import TestClient
    import main
    import routers.auth_v1_api as auth_v1
    from crypto_vault import decrypt_field, encrypt_field, is_encrypted
    from deps import SyncSessionLocal
    from mfa_service import MFAService
    from models import AuditLog, User
    from rate_limiter_service import get_rate_limiter

    async def _noop_email(*args, **kwargs):
        return {"success": True}

    monkeypatch.setattr(auth_v1, "send_email", _noop_email, raising=False)
    get_rate_limiter().requests.clear()

    # 1. Field-level AES-256-GCM encryption & TOTP compatibility
    raw_totp = MFAService.generate_secret()
    enc_totp = MFAService.encrypt_secret(raw_totp)
    assert is_encrypted(enc_totp) and raw_totp not in enc_totp
    assert decrypt_field(enc_totp) == raw_totp
    code_now = pyotp.TOTP(raw_totp).now()
    assert MFAService.verify_token(enc_totp, code_now) is True
    assert MFAService.verify_token(raw_totp, code_now) is True  # legacy plaintext fallback

    with TestClient(main.app) as client:
        from config import settings

        admin_tok = client.post(
            "/api/v1/auth/login",
            data={"username": settings.ADMIN_EMAIL, "password": settings.ADMIN_PASSWORD},
        ).json()["access_token"]
        admin_hdr = {"Authorization": f"Bearer {admin_tok}"}

        # Register EU (DE) and Sanctioned (KP) KYC-approved users to verify regional policies
        for email, region in (("eu_user@example.com", "DE"), ("kp_user@example.com", "KP")):
            reg = client.post("/api/v1/auth/register", json={
                "email": email,
                "password": "StrongPassword!123",
                "full_name": email.split("@")[0] + " User",
                "terms_accepted": True,
                "privacy_accepted": True,
            })
            assert reg.status_code == 201, reg.text

        with SyncSessionLocal() as db:
            eu_u = db.query(User).filter(User.email == "eu_user@example.com").first()
            kp_u = db.query(User).filter(User.email == "kp_user@example.com").first()
            eu_u.region = "DE"
            eu_u.kyc_status = "approved"
            kp_u.region = "KP"
            kp_u.kyc_status = "approved"
            db.commit()

        eu_tok = client.post("/api/v1/auth/login", data={"username": "eu_user@example.com", "password": "StrongPassword!123"}).json()["access_token"]
        kp_tok = client.post("/api/v1/auth/login", data={"username": "kp_user@example.com", "password": "StrongPassword!123"}).json()["access_token"]

        # 2. Jurisdiction policies differ by customer country and fail closed for sanctioned countries
        eu_pol = client.get("/api/v1/compliance/my-jurisdiction", headers={"Authorization": f"Bearer {eu_tok}"})
        assert eu_pol.status_code == 200
        assert eu_pol.json()["policy"]["region_code"] == "EU"
        assert eu_pol.json()["policy"]["data_residency"] == "EU-WEST"
        assert eu_pol.json()["policy"]["sca_step_up_threshold_usd"] == 1000.0
        assert "sepa" in eu_pol.json()["policy"]["permitted_rails"]
        assert "ach" not in eu_pol.json()["policy"]["permitted_rails"]

        # EU customer blocked from US-only ACH rail (403); Sanctioned KP customer blocked from Wire (403)
        ach_eu = client.post(
            "/api/v1/payments/ach",
            headers={"Authorization": f"Bearer {eu_tok}"},
            json={"receiving_account": "123456789", "receiving_routing": "021000021", "amount": 25.0},
        )
        assert ach_eu.status_code == 403
        wire_kp = client.post(
            "/api/v1/payments/wire",
            headers={"Authorization": f"Bearer {kp_tok}"},
            json={"receiving_bank": "Bank", "receiving_routing": "021000021", "receiving_account": "123", "amount": 25.0},
        )
        assert wire_kp.status_code == 403

        # 3. CSRF middleware blocks cookie-only state-changing requests when csrf_token cookie mismatches or Origin is cross-site
        client.cookies.clear()
        client.cookies.set("access_token", eu_tok)
        csrf_tok = client.get("/api/v1/auth/csrf-token").json()["csrf_token"]
        bad_csrf = client.post(
            "/api/v1/loans/1/payment",
            json={"payment_amount": 10.0},
            headers={"X-CSRF-Token": "wrong-token"},
        )
        assert bad_csrf.status_code == 403
        assert bad_csrf.headers.get("X-CSRF-Token-Invalid") == "true"

        cross_origin = client.post(
            "/api/v1/loans/1/payment",
            json={"payment_amount": 10.0},
            headers={"Origin": "https://evil.attacker", "X-CSRF-Token": csrf_tok},
        )
        assert cross_origin.status_code == 403
        client.cookies.clear()

        # 4. Tamper-evident audit log chain detects tampering
        assert client.get("/api/v1/audit/verify-chain", headers={"Authorization": f"Bearer {eu_tok}"}).status_code == 403
        # Create an audit log via admin loan charge-off failure/success or direct AuditService
        import asyncio
        from audit_service import AuditService
        from database import SessionLocal

        async def _write_audit():
            async with SessionLocal() as adb:
                await AuditService.log_action(adb, "security_self_test", "system", 1, user_id=1, new_value={"ok": True})

        asyncio.run(_write_audit())
        vc1 = client.get("/api/v1/audit/verify-chain", headers=admin_hdr)
        assert vc1.status_code == 200
        assert vc1.json()["valid"] is True
        assert vc1.json()["checked_chained_entries"] >= 1

        # Tamper with the latest chained audit log entry and confirm detection
        with SyncSessionLocal() as db:
            last_entry = db.query(AuditLog).order_by(AuditLog.id.desc()).first()
            tampered_id = last_entry.id
            last_entry.details = last_entry.details.replace('"ok": true', '"ok": false')
            db.commit()

        vc2 = client.get("/api/v1/audit/verify-chain", headers=admin_hdr)
        assert vc2.status_code == 200
        assert vc2.json()["valid"] is False
        assert tampered_id in vc2.json()["broken_ids"]



def test_transfer_hardening_sanctions_velocity_paybill_and_directory_privacy(monkeypatch):
    from fastapi.testclient import TestClient
    import main
    import routers.auth_v1_api as auth_v1
    from deps import SyncSessionLocal
    from models import Account, Ledger, User
    from rate_limiter_service import get_rate_limiter

    async def _noop_email(*args, **kwargs):
        return {"success": True}

    monkeypatch.setattr(auth_v1, "send_email", _noop_email, raising=False)
    get_rate_limiter().requests.clear()

    with TestClient(main.app) as client:
        for email in ("tr_sender@example.com", "tr_other@example.com"):
            reg = client.post("/api/v1/auth/register", json={
                "email": email,
                "password": "StrongPassword!123",
                "full_name": email.split("@")[0] + " User",
                "terms_accepted": True,
                "privacy_accepted": True,
            })
            assert reg.status_code == 201, reg.text

        with SyncSessionLocal() as db:
            sender = db.query(User).filter(User.email == "tr_sender@example.com").first()
            other = db.query(User).filter(User.email == "tr_other@example.com").first()
            sender.kyc_status = "approved"
            sender.is_verified = True
            sender.region = "US"
            other.kyc_status = "approved"
            other.is_verified = True

            s_acc = db.query(Account).filter(Account.owner_id == sender.id).first()
            if not s_acc:
                s_acc = Account(owner_id=sender.id, account_number="1099001122", account_type="checking", balance=60000.0, status="active")
                db.add(s_acc)
            else:
                s_acc.balance = 60000.0
            o_acc = db.query(Account).filter(Account.owner_id == other.id).first()
            if not o_acc:
                o_acc = Account(owner_id=other.id, account_number="1099003344", account_type="checking", balance=1000.0, status="active")
                db.add(o_acc)
            db.commit()
            sender_id = sender.id

        s_tok = client.post("/api/v1/auth/login", data={"username": "tr_sender@example.com", "password": "StrongPassword!123"}).json()["access_token"]
        o_tok = client.post("/api/v1/auth/login", data={"username": "tr_other@example.com", "password": "StrongPassword!123"}).json()["access_token"]
        s_hdr = {"Authorization": f"Bearer {s_tok}"}
        o_hdr = {"Authorization": f"Bearer {o_tok}"}

        # 1. GET /api/recipients must NOT leak other users' email or account_number
        recs = client.get("/api/recipients", headers=s_hdr)
        assert recs.status_code == 200
        assert "1099003344" not in recs.text
        assert "tr_other@example.com" not in recs.text

        # 2. Sanctioned destination country & OFAC-matched counterparty name blocked on /api/user/transfers
        r_dest = client.post(
            "/api/user/transfers",
            headers=s_hdr,
            json={"recipient_name": "John Doe", "recipient_account": "99998888", "amount": 50, "country": "IR"},
        )
        assert r_dest.status_code == 403
        r_sdn = client.post(
            "/api/user/transfers",
            headers=s_hdr,
            json={"recipient_name": "OFAC_BLOCKED Holdings", "recipient_account": "99998888", "amount": 50, "country": "US"},
        )
        assert r_sdn.status_code == 403

        # 3. /api/bills rejects NaN, supports Idempotency-Key, and creates a LedgerEntry debit
        assert client.post("/api/bills", headers=s_hdr, json={"biller": "Electric Co", "amount": "NaN"}).status_code == 400
        bill_ok = client.post(
            "/api/bills",
            headers={**s_hdr, "Idempotency-Key": "bill-idem-1"},
            json={"biller": "Electric Co", "amount": 125.50},
        )
        assert bill_ok.status_code == 201, bill_ok.text
        bill_replay = client.post(
            "/api/bills",
            headers={**s_hdr, "Idempotency-Key": "bill-idem-1"},
            json={"biller": "Electric Co", "amount": 125.50},
        )
        assert bill_replay.status_code == 201
        assert bill_replay.json()["reference_number"] == bill_ok.json()["reference_number"]

        with SyncSessionLocal() as db:
            le = db.query(Ledger).filter(Ledger.reference_number == bill_ok.json()["reference_number"]).first()
            assert le is not None and float(le.amount) == 125.50

        # 4. /api/transfers/{id} confirm & cancel cannot be invoked by another user (403)
        tx_id = bill_ok.json()["id"]
        assert client.get(f"/api/transfers/{tx_id}", headers=o_hdr).status_code == 403
        assert client.post(f"/api/transfers/{tx_id}/confirm", headers=o_hdr).status_code == 403
        assert client.post(f"/api/transfers/{tx_id}/cancel", headers=o_hdr).status_code == 403
        assert client.post(f"/api/transfers/{tx_id}/cancel", headers=s_hdr).status_code == 400  # already completed


def test_transfer_pin_and_biometric_only_step_up(monkeypatch):
    import base64
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from fastapi.testclient import TestClient
    import main
    import routers.auth_v1_api as auth_v1
    from deps import SyncSessionLocal
    from models import Account, User
    from otp_service import otp_service as _otp_svc
    from payment_rail_service import PaymentRailService
    from rate_limiter_service import get_rate_limiter

    async def _noop_email(*args, **kwargs):
        return {"success": True}

    async def _mock_payrail(endpoint: str, method: str = "POST", data=None):
        if endpoint == "/console/accounts":
            return [{"id": "acc_test_1", "account_number": "88997766"}]
        if endpoint == "/v1/payment_intents":
            return {"id": "pi_test_1", "status": "requires_confirmation"}
        if endpoint.endswith("/confirm"):
            return {"id": "pi_test_1", "status": "succeeded", "routing_logs": []}
        return {"status": "ok"}

    monkeypatch.setattr(auth_v1, "send_email", _noop_email, raising=False)
    monkeypatch.setattr(PaymentRailService, "_call_payrail", staticmethod(_mock_payrail))
    get_rate_limiter().requests.clear()

    def _b64u(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    with TestClient(main.app) as client:
        for email in ("pin_user@example.com", "bio_user@example.com", "pin_dest@example.com"):
            _otp_svc._delete(f"finanza:pin_fail:{email}")
            reg = client.post("/api/v1/auth/register", json={
                "email": email,
                "password": "StrongPassword!123",
                "full_name": email.split("@")[0],
                "terms_accepted": True,
                "privacy_accepted": True,
            })
            assert reg.status_code == 201, reg.text

        with SyncSessionLocal() as db:
            pin_u = db.query(User).filter(User.email == "pin_user@example.com").first()
            bio_u = db.query(User).filter(User.email == "bio_user@example.com").first()
            dest_u = db.query(User).filter(User.email == "pin_dest@example.com").first()
            for idx, u in enumerate((pin_u, bio_u, dest_u), start=1):
                u.kyc_status = "approved"
                u.is_verified = True
                u.region = "US"
                u.mfa_enabled = False
                u.mfa_secret = None
                acc = db.query(Account).filter(Account.owner_id == u.id).first()
                if not acc:
                    acc = Account(
                        owner_id=u.id,
                        account_number=f"20990000{idx}",
                        account_type="checking",
                        balance=50000.0,
                        status="active",
                    )
                    db.add(acc)
                else:
                    acc.balance = 50000.0
                    acc.status = "active"
            # Give pin_user a second checking account for FX transfer testing
            pin_eur_acc = Account(
                owner_id=pin_u.id,
                account_number="2099000099",
                account_type="savings",
                currency="USD",
                balance=1000.0,
                status="active",
            )
            db.add(pin_eur_acc)
            db.commit()
            pin_uid = pin_u.id
            bio_uid = bio_u.id
            pin_acc_id = db.query(Account).filter(Account.owner_id == pin_uid, Account.account_number != "2099000099").first().id
            pin_acc2_id = pin_eur_acc.id
            dest_acc_num = db.query(Account).filter(Account.owner_id == dest_u.id).first().account_number

        _otp_svc._delete(f"finanza:pin_fail:{pin_uid}")
        pin_tok = client.post("/api/v1/auth/login", data={"username": "pin_user@example.com", "password": "StrongPassword!123"}).json()["access_token"]
        bio_tok = client.post("/api/v1/auth/login", data={"username": "bio_user@example.com", "password": "StrongPassword!123"}).json()["access_token"]
        pin_hdr = {"Authorization": f"Bearer {pin_tok}"}
        bio_hdr = {"Authorization": f"Bearer {bio_tok}"}

        # 1. Weak PIN & wrong account password rejected
        assert client.post(
            "/api/v1/auth/transfer-pin/set",
            headers=pin_hdr,
            json={"new_pin": "1234", "current_password": "StrongPassword!123"},
        ).status_code == 400
        assert client.post(
            "/api/v1/auth/transfer-pin/set",
            headers=pin_hdr,
            json={"new_pin": "4829", "current_password": "WrongPassword!"},
        ).status_code in (401, 403)

        # 2. Setting valid Transfer PIN updates /transfer-pin/status and /step-up/options
        set_res = client.post(
            "/api/v1/auth/transfer-pin/set",
            headers=pin_hdr,
            json={"new_pin": "4829", "current_password": "StrongPassword!123"},
        )
        assert set_res.status_code == 200, set_res.text
        st = client.get("/api/v1/auth/transfer-pin/status", headers=pin_hdr)
        assert st.status_code == 200 and st.json()["has_transfer_pin"] is True
        opts = client.post("/api/v1/auth/step-up/options", headers=pin_hdr, json={"action": "transfer"})
        assert opts.status_code == 200 and opts.json()["has_transfer_pin"] is True

        # Enable currencies on pin_acc_id so FX rail can execute once authorized
        assert client.post(
            "/api/v1/currencies/enable",
            headers=pin_hdr,
            json={"account_id": pin_acc_id, "base_currency": "USD", "secondary_currencies": "EUR,GBP"},
        ).status_code == 200

        def _get_pin_step_up() -> str:
            r = client.post("/api/v1/auth/step-up/verify", headers=pin_hdr, json={"action": "transfer", "pin": "4829"})
            assert r.status_code == 200, r.text
            return r.json()["step_up_token"]

        # 3. With Transfer PIN enabled, even small ($25) outbound calls require X-Step-Up-Token
        tr_body = {"recipient_account": dest_acc_num, "amount": 25.0, "transfer_type": "internal", "description": "Small pin transfer"}
        assert client.post("/api/user/transfers", headers=pin_hdr, json=tr_body).status_code == 403
        assert client.post(
            "/api/user/transfers",
            headers={**pin_hdr, "X-Step-Up-Token": _get_pin_step_up()},
            json=tr_body,
        ).status_code == 200

        bill_body = {"biller": "Water Utility", "amount": 25.0}
        assert client.post("/api/bills", headers=pin_hdr, json=bill_body).status_code == 403
        assert client.post(
            "/api/bills",
            headers={**pin_hdr, "X-Step-Up-Token": _get_pin_step_up()},
            json=bill_body,
        ).status_code == 201

        ach_body = {"receiving_account": "88997766", "receiving_routing": "021000021", "amount": 25.0, "description": "Small ACH"}
        assert client.post("/api/v1/payments/ach", headers=pin_hdr, json=ach_body).status_code == 403
        assert client.post(
            "/api/v1/payments/ach",
            headers={**pin_hdr, "X-Step-Up-Token": _get_pin_step_up()},
            json=ach_body,
        ).status_code == 200

        fx_body = {"from_account_id": pin_acc_id, "to_account_id": pin_acc2_id, "from_currency": "USD", "to_currency": "EUR", "amount": 25.0}
        assert client.post("/api/v1/fx/transfer", headers=pin_hdr, json=fx_body).status_code == 403
        fx_ok = client.post(
            "/api/v1/fx/transfer",
            headers={**pin_hdr, "X-Step-Up-Token": _get_pin_step_up()},
            json=fx_body,
        )
        assert fx_ok.status_code != 403

        # 4. Five wrong PIN attempts lock out with 429
        for attempt in range(5):
            r_bad = client.post("/api/v1/auth/step-up/verify", headers=pin_hdr, json={"action": "transfer", "pin": "9999"})
            if attempt < 4:
                assert r_bad.status_code == 401
                assert "x-auth-redirect" not in {k.lower(): v for k, v in r_bad.headers.items()}
            else:
                assert r_bad.status_code == 429

        from pathlib import Path as _Path
        pwa_js = (_Path(__file__).resolve().parent / "static" / "js" / "pwa-init.js").read_text(encoding="utf-8")
        shell_js = (_Path(__file__).resolve().parent / "static" / "js" / "user-shell.js").read_text(encoding="utf-8")
        assert "/auth/step-up" in pwa_js and "/auth/transfer-pin" in pwa_js
        assert "isFactorVerification" in shell_js
        assert client.post("/api/v1/auth/step-up/verify", headers=pin_hdr, json={"action": "transfer", "pin": "4829"}).status_code == 429

        # 5. Biometric-only user (no TOTP, no PIN) blocked >= $2,500 without step-up, allowed via WebAuthn assertion
        priv_key = ec.generate_private_key(ec.SECP256R1())
        spki_der = priv_key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        cred_id = _b64u(b"bio-only-cred-001")

        reg_opts = client.post("/api/v1/auth/biometric/register/options", headers=bio_hdr).json()
        rp_id = reg_opts["rp"]["id"]
        reg_origin = f"https://{rp_id}"
        reg_cdata = json.dumps({
            "type": "webauthn.create",
            "challenge": reg_opts["challenge"],
            "origin": reg_origin,
        }).encode("utf-8")
        reg_auth = hashlib.sha256(rp_id.encode("utf-8")).digest() + bytes([0x05]) + struct.pack(">I", 1)
        reg_ver = client.post(
            "/api/v1/auth/biometric/register/verify",
            headers={**bio_hdr, "Origin": reg_origin},
            json={
                "credential_id": cred_id,
                "clientDataJSON": _b64u(reg_cdata),
                "authenticatorData": _b64u(reg_auth),
                "publicKey": _b64u(spki_der),
                "publicKeyAlgorithm": -7,
                "device_name": "Test FaceID",
            },
        )
        assert reg_ver.status_code == 200, reg_ver.text

        high_tr = {"recipient_account": dest_acc_num, "amount": 2600.0, "transfer_type": "internal", "description": "Bio SCA"}
        assert client.post("/api/user/transfers", headers=bio_hdr, json=high_tr).status_code == 403

        su_opts = client.post("/api/v1/auth/step-up/options", headers=bio_hdr, json={"action": "transfer"}).json()
        assert su_opts["has_biometrics"] is True
        su_rp = su_opts["rpId"]
        su_origin = f"https://{su_rp}"
        su_cdata = json.dumps({
            "type": "webauthn.get",
            "challenge": su_opts["challenge"],
            "origin": su_origin,
        }).encode("utf-8")
        su_auth = hashlib.sha256(su_rp.encode("utf-8")).digest() + bytes([0x05]) + struct.pack(">I", 2)
        su_sig = priv_key.sign(su_auth + hashlib.sha256(su_cdata).digest(), ec.ECDSA(hashes.SHA256()))
        su_ver = client.post(
            "/api/v1/auth/step-up/verify",
            headers={**bio_hdr, "Origin": su_origin},
            json={
                "action": "transfer",
                "credential_id": cred_id,
                "clientDataJSON": _b64u(su_cdata),
                "authenticatorData": _b64u(su_auth),
                "signature": _b64u(su_sig),
            },
        )
        assert su_ver.status_code == 200, su_ver.text
        bio_step_tok = su_ver.json()["step_up_token"]
        assert client.post(
            "/api/user/transfers",
            headers={**bio_hdr, "X-Step-Up-Token": bio_step_tok},
            json=high_tr,
        ).status_code == 200
        assert bio_uid > 0


def test_customer_care_complaints_and_signup_workflow(monkeypatch):
    from fastapi.testclient import TestClient
    import main
    import routers.auth_v1_api as auth_v1
    from deps import SyncSessionLocal
    from models import Account, User
    from otp_service import otp_service as _otp_svc
    from rate_limiter_service import get_rate_limiter

    async def _noop_email(*args, **kwargs):
        return {"success": True}

    monkeypatch.setattr(auth_v1, "send_email", _noop_email, raising=False)
    get_rate_limiter().requests.clear()

    with TestClient(main.app) as client:
        # 1. Legal pages & registration challenge are live
        assert client.get("/terms").status_code == 200
        assert client.get("/privacy").status_code == 200
        chal = client.get("/api/v1/auth/register/challenge")
        assert chal.status_code == 200 and chal.json()["challenge_token"]
        chal_tok = chal.json()["challenge_token"]

        # 2. Sanctioned jurisdiction, weak Transfer PIN, and declined privacy blocked
        assert client.post("/api/v1/auth/register", json={
            "full_name": "Sanctioned Test",
            "email": "iran_blocked@example.com",
            "password": "StrongPassword!123",
            "confirm_password": "StrongPassword!123",
            "terms_accepted": True,
            "privacy_accepted": True,
            "country": "IR",
        }).status_code == 403
        assert client.post("/api/v1/auth/register", json={
            "full_name": "Weak Pin User",
            "email": "weak_pin@example.com",
            "password": "StrongPassword!123",
            "confirm_password": "StrongPassword!123",
            "terms_accepted": True,
            "privacy_accepted": True,
            "country": "US",
            "transfer_pin": "1234",
        }).status_code == 400
        assert client.post("/api/v1/auth/register", json={
            "full_name": "No Privacy",
            "email": "no_priv@example.com",
            "password": "StrongPassword!123",
            "confirm_password": "StrongPassword!123",
            "terms_accepted": True,
            "privacy_accepted": False,
        }).status_code == 400

        # 3. Full UK global signup sets account_number on BOTH User & Account, region=GB, GBP, & Transfer PIN
        reg = client.post("/api/v1/auth/register", json={
            "full_name": "José UK Client",
            "email": "uk_signup@example.com",
            "password": "StrongPassword!123",
            "confirm_password": "StrongPassword!123",
            "terms_accepted": True,
            "privacy_accepted": True,
            "data_processing_accepted": True,
            "country": "GB",
            "account_type": "Savings",
            "phone": "+44 20 7946 0958",
            "transfer_pin": "7391",
            "challenge_token": chal_tok,
        })
        assert reg.status_code == 201, reg.text
        rj = reg.json()
        assert rj["region"] == "GB"
        assert rj["currency"] == "GBP"
        assert rj["account_type"] == "Savings"
        assert rj["has_transfer_pin"] is True
        assert rj["account_number"].startswith("AC-")

        # Challenge token cannot be replayed
        assert client.post("/api/v1/auth/register", json={
            "full_name": "Replay Bot",
            "email": "replay_bot@example.com",
            "password": "StrongPassword!123",
            "confirm_password": "StrongPassword!123",
            "terms_accepted": True,
            "challenge_token": chal_tok,
        }).status_code == 400

        with SyncSessionLocal() as db:
            uk_u = db.query(User).filter(User.email == "uk_signup@example.com").first()
            uk_acc = db.query(Account).filter(Account.owner_id == uk_u.id).first()
            assert uk_u.account_number == uk_acc.account_number
            assert uk_acc.currency == "GBP"
            assert uk_u.region == "GB"
            # Grant KYC only in DB while leaving is_verified=False to test email-verification gate
            uk_u.kyc_status = "approved"
            db.commit()
            uk_acc_id = uk_acc.id

        # Unverified login returns 200 with redirect_url -> /verify-email
        unv_login = client.post("/api/v1/auth/login", data={"username": "uk_signup@example.com", "password": "StrongPassword!123"})
        assert unv_login.status_code == 200
        assert unv_login.json()["is_verified"] is False
        assert "/verify-email" in unv_login.json()["redirect_url"]
        unv_hdr = {"Authorization": f"Bearer {unv_login.json()['access_token']}"}

        # Unverified email cannot initiate money-movement endpoints (403)
        assert client.post("/api/user/transfers", headers=unv_hdr, json={"recipient_account": "999999", "amount": 10}).status_code == 403
        assert client.post("/api/bills", headers=unv_hdr, json={"biller": "Utility", "amount": 10}).status_code == 403
        assert client.post("/api/v1/fx/transfer", headers=unv_hdr, json={"from_account_id": uk_acc_id, "to_account_id": uk_acc_id, "from_currency": "USD", "to_currency": "EUR", "amount": 10}).status_code == 403

        # Resend verification code enforces 429 cooldown (not swallowed!)
        _otp_svc._delete("finanza:otp_cd:uk_signup@example.com")
        assert client.post("/api/v1/auth/resend-verification-code", json={"email": "uk_signup@example.com"}).status_code == 200
        assert client.post("/api/v1/auth/resend-verification-code", json={"email": "uk_signup@example.com"}).status_code == 429

        # Verify email via OTP
        raw_otp = _otp_svc._get("finanza:otp:uk_signup@example.com").split(":", 1)[0]
        assert client.post("/api/v1/auth/verify-email", json={"email": "uk_signup@example.com", "code": raw_otp}).status_code == 200

        # 4. Public Customer Care & Formal Complaint workflow + IDOR & retention checks
        # Clear cookies on client so guest submission truly simulates an unauthenticated visitor
        client.cookies.clear()
        pub = client.post("/api/v1/support/public", json={
            "name": "Guest Complainant",
            "email": "guest_care@example.com",
            "category": "complaint",
            "priority": "normal",
            "subject": "Delayed wire settlement inquiry",
            "message": "My incoming international wire has not settled after 48 hours.",
        })
        assert pub.status_code == 201, pub.text
        pj = pub.json()
        assert pj["category"] == "complaint"
        assert pj["priority"] == "high"  # complaint auto-escalates from normal -> high
        tkt_id = pj["id"]
        tkt_num = pj["ticket_number"]
        track_tok = pj["tracking_token"]

        # Public tracking requires exact tracking token (no IDOR)
        assert client.get(f"/api/v1/support/track?ticket_number={tkt_num}&token=wrongtoken123").status_code == 404
        trk_ok = client.get(f"/api/v1/support/track?ticket_number={tkt_num}&token={track_tok}")
        assert trk_ok.status_code == 200 and trk_ok.json()["status"] == "open"
        assert client.get(f"/api/v1/support/{tkt_id}").status_code == 401
        assert client.get(f"/api/v1/support/{tkt_id}", headers=unv_hdr).status_code == 403

        # Portal authenticated complaint submission + reply
        portal_tkt = client.post("/api/user/support-tickets", headers=unv_hdr, json={
            "subject": "Formal Fee Dispute",
            "category": "complaint",
            "priority": "normal",
            "transaction_ref": "TRF-TEST999",
            "message": "Unexpected FX fee was applied on conversion.",
        })
        assert portal_tkt.status_code == 200, portal_tkt.text
        pt = portal_tkt.json()["ticket"]
        assert pt["category"] == "complaint"
        assert pt["priority"] == "high"
        assert pt["transaction_ref"] == "TRF-TEST999"

        listed = client.get("/api/user/support-tickets", headers=unv_hdr).json()
        assert any(x["id"] == pt["id"] and x["category"] == "complaint" for x in listed)

        reply = client.post(f"/api/v1/support/{pt['db_id']}/reply", headers=unv_hdr, json={"message": "Uploading receipt ref TRF-TEST999."})
        assert reply.status_code == 200 and "Uploading receipt" in reply.json()["message"]

        # Admin triage, response, immutable retention check
        adm_pw = os.environ.get("ADMIN_PASSWORD", "TestAdminPass123!")
        adm_tok = client.post("/api/v1/auth/login", data={"username": "admin@admin.com", "password": adm_pw}).json()["access_token"]
        adm_hdr = {"Authorization": f"Bearer {adm_tok}"}
        adm_all = client.get("/api/v1/support/admin/all?category_filter=complaint", headers=adm_hdr)
        assert adm_all.status_code == 200 and len(adm_all.json()) >= 2

        upd = client.put(f"/api/v1/support/{tkt_id}", headers=adm_hdr, json={"status": "resolved", "admin_response": "Wire settled; tracking complete."})
        assert upd.status_code == 200 and upd.json()["status"] == "resolved"
        trk_after = client.get(f"/api/v1/support/track?ticket_number={tkt_num}&token={track_tok}").json()
        assert trk_after["status"] == "resolved" and "Wire settled" in trk_after["admin_response"]

        # Hard DELETE forbidden on complaint/support records
        assert client.delete(f"/api/v1/support/{tkt_id}", headers=adm_hdr).status_code == 403
    get_rate_limiter().requests.clear()


def test_admin_multi_account_and_cards_and_fund_approvals(monkeypatch):
    from fastapi.testclient import TestClient
    import main
    import routers.auth_v1_api as auth_v1
    from card_processing_service import CardProcessingService
    from deps import SyncSessionLocal
    from models import Account, User
    from rate_limiter_service import get_rate_limiter

    async def _noop_email(*args, **kwargs):
        return {"success": True}

    monkeypatch.setattr(auth_v1, "send_email", _noop_email, raising=False)
    get_rate_limiter().requests.clear()

    with TestClient(main.app) as client:
        for em in ("multi_acct@example.com", "other_card@example.com"):
            r = client.post("/api/v1/auth/register", json={
                "full_name": em.split("@")[0],
                "email": em,
                "password": "StrongPassword!123",
                "confirm_password": "StrongPassword!123",
                "terms_accepted": True,
                "privacy_accepted": True,
            })
            assert r.status_code == 201, r.text

        with SyncSessionLocal() as db:
            u = db.query(User).filter(User.email == "multi_acct@example.com").first()
            o = db.query(User).filter(User.email == "other_card@example.com").first()
            u.is_verified = True
            u.kyc_status = "approved"
            o.is_verified = True
            o.kyc_status = "approved"
            acc1 = db.query(Account).filter(Account.owner_id == u.id).first()
            acc1.balance = 100.0
            db.commit()
            uid = u.id
            acc1_id = acc1.id

        u_tok = client.post("/api/v1/auth/login", data={"username": "multi_acct@example.com", "password": "StrongPassword!123"}).json()["access_token"]
        o_tok = client.post("/api/v1/auth/login", data={"username": "other_card@example.com", "password": "StrongPassword!123"}).json()["access_token"]
        adm_pw = os.environ.get("ADMIN_PASSWORD", "TestAdminPass123!")
        adm_tok = client.post("/api/v1/auth/login", data={"username": "admin@admin.com", "password": adm_pw}).json()["access_token"]
        u_hdr = {"Authorization": f"Bearer {u_tok}"}
        o_hdr = {"Authorization": f"Bearer {o_tok}"}
        adm_hdr = {"Authorization": f"Bearer {adm_tok}"}

        # 1. Admin opens additional Business (EUR) and $0 Savings accounts for user
        biz_res = client.post(
            f"/api/admin/users/{uid}/accounts",
            headers=adm_hdr,
            json={"account_type": "business", "currency": "EUR", "initial_deposit": 200.0},
        )
        assert biz_res.status_code == 201, biz_res.text
        biz_acc = biz_res.json()["account"]
        assert biz_acc["account_type"] == "business" and biz_acc["currency"] == "EUR" and biz_acc["balance"] == 200.0
        biz_id = biz_acc["id"]

        sav_res = client.post(
            f"/api/admin/users/{uid}/accounts",
            headers=adm_hdr,
            json={"account_type": "savings", "currency": "USD", "initial_deposit": 0.0},
        )
        assert sav_res.status_code == 201
        sav_id = sav_res.json()["account"]["id"]

        # Admin lists ALL accounts globally and per-user
        all_accts = client.get(f"/api/admin/accounts?user_id={uid}", headers=adm_hdr)
        assert all_accts.status_code == 200 and len(all_accts.json()["accounts"]) == 3
        u_accts = client.get(f"/api/admin/users/{uid}/accounts", headers=adm_hdr)
        assert u_accts.status_code == 200 and abs(u_accts.json()["total_balance"] - 300.0) < 0.01

        # 2. Admin freezes/unfreezes ONLY business sub-account (primary checking stays active)
        assert client.post(f"/api/admin/accounts/{biz_id}/freeze", headers=adm_hdr, json={"reason": "KYB review"}).status_code == 200
        with SyncSessionLocal() as db:
            assert db.query(Account).filter(Account.id == acc1_id).first().status == "active"
            assert db.query(Account).filter(Account.id == biz_id).first().status == "frozen"
        assert client.post(f"/api/admin/accounts/{biz_id}/unfreeze", headers=adm_hdr).status_code == 200

        # 3. Manual balance adjust targeting biz_id updates ONLY biz_id (does NOT overwrite acc1 or corrupt with combined total)
        adj = client.post(
            "/api/admin/intervention/balance/adjust",
            headers=adm_hdr,
            json={"user_id": uid, "account_id": biz_id, "amount": 50.0, "reason_code": "REFUND", "description": "Targeted business credit"},
        )
        assert adj.status_code == 200, adj.text
        assert adj.json()["account_id"] == biz_id
        assert adj.json()["account_balance"] == 250.0
        with SyncSessionLocal() as db:
            assert float(db.query(Account).filter(Account.id == acc1_id).first().balance) == 100.0
            assert float(db.query(Account).filter(Account.id == biz_id).first().balance) == 250.0

        # 4. Fund >$500 targeting biz_id queues in SQL ApprovalRequest and credits biz_id upon approval
        q_fund = client.post(
            "/api/v1/fund/transfer",
            headers=adm_hdr,
            json={"user_id": uid, "account_id": biz_id, "account_type": "business", "amount": 600.0, "notes": "Treasury wire credit"},
        )
        assert q_fund.status_code == 202, q_fund.text
        app_id = q_fund.json()["approval_id"]
        pend = client.get("/api/v1/fund/approvals/pending", headers=adm_hdr).json()["approvals"]
        assert any(p["id"] == app_id for p in pend)
        app_ok = client.post(f"/api/v1/fund/approvals/{app_id}/approve", headers=adm_hdr)
        assert app_ok.status_code == 200 and abs(app_ok.json()["new_balance"] - 850.0) < 0.01

        # 5. Closing funded account rejected (400); closing $0 savings sub-account succeeds (200)
        assert client.post(f"/api/admin/accounts/{biz_id}/close", headers=adm_hdr, json={"reason": "test"}).status_code == 400
        assert client.post(f"/api/admin/accounts/{sav_id}/close", headers=adm_hdr, json={"reason": "unused"}).status_code == 200

        # 6. Admin cards UI/API: user requests card -> admin sees in /cards/admin/all -> admin approves & updates limits
        req_card = client.post("/api/v1/cards/request?card_type=credit&billing_address=123+Main+St", headers=u_hdr)
        assert req_card.status_code == 200, req_card.text
        cid = req_card.json()["card_id"]
        all_cards = client.get(f"/api/v1/cards/admin/all?user_id={uid}", headers=adm_hdr)
        assert all_cards.status_code == 200 and any(c["id"] == cid and c["status"] == "requested" for c in all_cards.json()["cards"])

        assert client.post(f"/api/v1/cards/approve/{cid}", headers=adm_hdr).status_code == 200
        upd_c = client.put(
            f"/api/admin/users/{uid}/cards/{cid}",
            headers=adm_hdr,
            json={"status": "active", "credit_limit": 15000.0, "transaction_limit": 4500.0},
        )
        assert upd_c.status_code == 200, upd_c.text

        # Card validation endpoint checks Luhn & blocks other users from validating another customer's card
        adm_pan = CardProcessingService.generate_card_number("453201")
        created_c = client.post(
            f"/api/admin/users/{uid}/cards",
            headers=adm_hdr,
            json={"card_type": "debit", "card_number": adm_pan, "card_holder_name": "MULTI ACCT", "expiry_date": "12/29", "status": "active"},
        )
        assert created_c.status_code == 201, created_c.text
        assert client.post("/cards/validate", headers=o_hdr, json={"card_number": adm_pan, "amount": 10}).status_code == 403
        assert client.post("/cards/validate", headers=u_hdr, json={"card_number": adm_pan, "amount": 10}).status_code == 200

        # 7. User portal cards + sub-account consistency (/api/user/cards pending_approval -> admin approve + /api/user/accounts multi_currency)
        u_mc = client.post("/api/user/accounts", headers=u_hdr, json={"account_type": "multi_currency", "currency": "EUR", "initial_deposit": 0})
        assert u_mc.status_code == 200, u_mc.text
        assert u_mc.json()["account"]["account_type"] == "multi_currency"
        u_bc = client.post("/api/user/accounts", headers=u_hdr, json={"account_type": "business_checking", "currency": "USD", "initial_deposit": 0})
        assert u_bc.status_code == 200, u_bc.text
        assert u_bc.json()["account"]["account_type"] == "business"

        u_cc = client.post("/api/user/cards", headers=u_hdr, json={"card_type": "credit"})
        assert u_cc.status_code == 200, u_cc.text
        cc2_id = u_cc.json()["id"]
        assert u_cc.json()["status"] == "pending_approval"
        app_cc2 = client.post(f"/api/v1/cards/approve/{cc2_id}", headers=adm_hdr)
        assert app_cc2.status_code == 200, app_cc2.text
        assert app_cc2.json()["status"] == "issued"
    get_rate_limiter().requests.clear()


def test_mfa_signin_audit_login_and_admin_page_403_handling(monkeypatch):
    """Verify MFA signin order, unauthenticated /api/v1/audit/login 200, and clean admin 403 HTML."""
    import uuid
    from pathlib import Path
    import pyotp
    import main
    import routers.auth_v1_api as auth_v1
    from models import User as DBUser
    from database import SyncSessionLocal
    from mfa_service import MFAService
    from rate_limiter_service import get_rate_limiter

    async def _noop_email(*args, **kwargs):
        return {"success": True}

    monkeypatch.setattr(auth_v1, "send_email", _noop_email, raising=False)
    get_rate_limiter().requests.clear()

    signin_html = (Path(__file__).resolve().parent / "static" / "signin.html").read_text(encoding="utf-8")
    mfa_html = (Path(__file__).resolve().parent / "static" / "mfa_verify.html").read_text(encoding="utf-8")
    assert signin_html.index("data.mfa_required === true") < signin_html.index("CRITICAL SECURITY CHECK #1")
    assert "mfa_next_url" in signin_html and "mfa_next_url" in mfa_html

    with TestClient(main.app) as client:
        # 1. /api/v1/audit/login allows unauthenticated telemetry (even with stale cookies) -> 200
        csrf_resp = client.get("/api/v1/auth/csrf-token")
        assert csrf_resp.status_code == 200
        client.cookies.set("csrf_token", csrf_resp.json()["csrf_token"])
        client.cookies.set("access_token", "expired.stale.jwt")
        al = client.post(
            "/api/v1/audit/login",
            json={"username": "admin@admin.com", "success": False, "mfa_required": True},
        )
        assert al.status_code == 200, al.text
        # /api/v1/auth/verify-email must not fail CSRF 403 when access_token + csrf_token cookies exist
        ve_csrf = client.post(
            "/api/v1/auth/verify-email",
            json={"email": "nobody@example.com", "code": "000000"},
        )
        assert ve_csrf.status_code != 403, ve_csrf.text
        assert "Invalid or missing CSRF token" not in ve_csrf.text
        client.cookies.clear()

        # Protected audit endpoints must remain strictly protected
        assert client.post("/api/v1/audit/dashboard-session", json={"actions": []}).status_code == 401
        assert client.get("/api/v1/audit/verify-chain").status_code == 401

        # 2. Browser GET /user/admin/users without auth redirects to /signin?...next=/user/admin/users
        unauth_nav = client.get("/user/admin/users", headers={"Accept": "text/html"}, follow_redirects=False)
        assert unauth_nav.status_code == 302
        assert "next=/user/admin/users" in unauth_nav.headers.get("location", "")

        # Standard user hitting /user/admin/users with Accept: text/html receives clean 403 HTML (API keeps JSON)
        cust_email = f"non_admin_403_{uuid.uuid4().hex[:6]}@example.com"
        reg_c = client.post("/api/v1/auth/register", json={
            "full_name": "Customer 403",
            "email": cust_email,
            "password": "StrongPassword!123",
            "confirm_password": "StrongPassword!123",
            "terms_accepted": True,
            "privacy_accepted": True,
        })
        assert reg_c.status_code == 201, reg_c.text

        adm_email = f"mfa_admin_{uuid.uuid4().hex[:6]}@example.com"
        reg_a = client.post("/api/v1/auth/register", json={
            "full_name": "MFA Admin",
            "email": adm_email,
            "password": "StrongPassword!123",
            "confirm_password": "StrongPassword!123",
            "terms_accepted": True,
            "privacy_accepted": True,
        })
        assert reg_a.status_code == 201, reg_a.text

        totp_raw = MFAService.generate_secret()
        totp_stored = MFAService.encrypt_secret(totp_raw) or totp_raw
        with SyncSessionLocal() as db:
            cu = db.query(DBUser).filter(DBUser.email == cust_email).first()
            cu.is_verified = True
            au = db.query(DBUser).filter(DBUser.email == adm_email).first()
            au.is_verified = True
            au.is_admin = True
            au.admin_role = "SUPER_ADMIN"
            au.mfa_enabled = True
            au.mfa_secret = totp_stored
            db.commit()

        u_tok = client.post("/api/v1/auth/login", data={"username": cust_email, "password": "StrongPassword!123"}).json()["access_token"]
        non_admin_nav = client.get(
            "/user/admin/users",
            headers={"Authorization": f"Bearer {u_tok}", "Accept": "text/html"},
        )
        assert non_admin_nav.status_code == 403
        assert "text/html" in non_admin_nav.headers.get("content-type", "")
        assert "Sign In with Admin Account" in non_admin_nav.text

        # Clear customer cookie before testing MFA admin login
        client.cookies.clear()

        # 3. Admin MFA challenge -> mfa-verify -> /user/admin/users & /api/admin/users
        step1 = client.post("/api/v1/auth/login", data={"username": adm_email, "password": "StrongPassword!123"})
        assert step1.status_code == 200, step1.text
        s1 = step1.json()
        assert s1.get("mfa_required") is True
        assert s1.get("mfa_token") and s1.get("email") == adm_email
        assert "access_token" not in s1

        code = pyotp.TOTP(totp_raw).now()
        client.cookies.set("csrf_token", csrf_resp.json()["csrf_token"])
        client.cookies.set("access_token", "expired.stale.jwt")
        step2 = client.post(
            "/api/v1/auth/mfa-verify",
            json={"mfa_token": s1["mfa_token"], "code": code},
        )
        assert step2.status_code == 200, step2.text
        s2 = step2.json()
        assert s2.get("success") is True and s2.get("access_token") and s2.get("is_admin") is True

        adm_hdr = {"Authorization": f"Bearer {s2['access_token']}"}
        assert client.get("/user/admin/users", headers=adm_hdr).status_code == 200
        assert client.get("/api/admin/users", headers=adm_hdr).status_code == 200

        # 4. Profile picture 404 fallback + DB persistence & transfer-pin/status readiness fields
        svg_fb = client.get("/static/uploads/profile_pics/user_2_98f402434557.webp")
        assert svg_fb.status_code == 200
        assert "image/svg+xml" in svg_fb.headers.get("content-type", "")

        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (24, 24), color=(37, 99, 235)).save(buf, format="PNG")
        up_res = client.post(
            "/api/user/upload-profile-picture",
            headers={"Authorization": f"Bearer {u_tok}"},
            files={"file": ("avatar.png", buf.getvalue(), "image/png")},
        )
        assert up_res.status_code == 200, up_res.text
        pic_url = up_res.json()["url"]
        disk_pic = Path(__file__).resolve().parent / pic_url.lstrip("/")
        if disk_pic.exists():
            disk_pic.unlink()
        db_fb = client.get(pic_url)
        assert db_fb.status_code == 200
        assert db_fb.headers.get("content-type", "").startswith("image/")

        tp_status = client.get("/api/v1/auth/transfer-pin/status", headers={"Authorization": f"Bearer {u_tok}"})
        assert tp_status.status_code == 200, tp_status.text
        tp_j = tp_status.json()
        assert "sca_step_up_threshold_usd" in tp_j and tp_j["kyc_approved"] is False

        # 5. Send money out across all UI transfer types (P2P, FedNow, ACH, Domestic Wire, Intl Wire, Scheduled)
        with SyncSessionLocal() as db:
            cu = db.query(DBUser).filter(DBUser.email == cust_email).first()
            cu.kyc_status = "approved"
            from models import Account as DBAccount
            from decimal import Decimal
            acc = db.query(DBAccount).filter(DBAccount.owner_id == cu.id).first()
            acc.balance = Decimal("5000.00")
            db.commit()

        u_hdr_trf = {"Authorization": f"Bearer {u_tok}"}
        for ttype, extra in (
            ("p2p_transfer", {"recipient_name": "Jane Doe", "recipient_account": "9988776655"}),
            ("fednow_instant", {"recipient_name": "Jane Doe", "recipient_account": "1122334455", "routing_number": "021000021"}),
            ("ach_transfer", {"recipient_name": "Jane Doe", "recipient_account": "1122334455", "routing_number": "021000021"}),
            ("domestic_wire", {"recipient_name": "Jane Doe", "recipient_account": "1122334455", "routing_number": "021000021"}),
            ("international_wire", {"recipient_name": "Hans Muller", "recipient_account": "DE89370400440532013000", "routing_number": "COBADEFFXXX", "country": "DE", "currency": "EUR", "memo": "M" * 300, "save_recipient": True}),
            ("scheduled_monthly_transfer", {"recipient_name": "Rent Landlord", "recipient_account": "4455667788"}),
        ):
            r_trf = client.post(
                "/api/user/transfers",
                headers=u_hdr_trf,
                json={"transfer_type": ttype, "amount": 50.0, **extra},
            )
            assert r_trf.status_code == 200, f"{ttype} failed: {r_trf.status_code} {r_trf.text}"
            assert r_trf.json().get("success") is True and r_trf.json().get("reference_number")

        # Auxiliary post-commit CurrencyTransfer failure / rollback must NOT raise MissingGreenlet 500
        import models as _models
        _orig_ct = _models.CurrencyTransfer
        def _broken_ct(*a, **kw):
            raise RuntimeError("Simulated Postgres auxiliary schema mismatch")
        monkeypatch.setattr(_models, "CurrencyTransfer", _broken_ct)
        r_resilient = client.post(
            "/api/user/transfers",
            headers=u_hdr_trf,
            json={"transfer_type": "international_wire", "amount": 25.0, "recipient_name": "Fallback Test", "recipient_account": "DE89370400440532013000", "currency": "EUR", "country": "DE", "save_recipient": True},
        )
        assert r_resilient.status_code == 200, r_resilient.text
        monkeypatch.setattr(_models, "CurrencyTransfer", _orig_ct)

        with SyncSessionLocal() as db:
            au = db.query(DBUser).filter(DBUser.email == adm_email).first()
            au.mfa_enabled = False
            au.mfa_secret = None
            db.commit()
    get_rate_limiter().requests.clear()
