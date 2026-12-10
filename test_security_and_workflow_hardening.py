import os
import sys
import json
import pytest

os.environ["USE_LOCAL_DB"] = "true"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:////tmp/finanza_hardening_test.db"
os.environ["ENVIRONMENT"] = "development"
os.environ["SECRET_KEY"] = "test_hardening_secret_key_at_least_32_chars_long"
os.environ["ADMIN_PASSWORD"] = "TestAdminPass123!"

sys.path.insert(0, os.path.dirname(__file__))

from apscheduler.schedulers.asyncio import AsyncIOScheduler
AsyncIOScheduler.start = lambda self, *a, **kw: None

from fastapi.testclient import TestClient
from sqlalchemy import select
import main
from config import Settings
from models import User, Account
from database import SessionLocal


def test_production_config_fails_fast_without_secrets():
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        Settings(ENVIRONMENT="production", SECRET_KEY="CHANGE_ME_SET_SECRET_KEY_ENV_VAR", ADMIN_PASSWORD="StrongPassword123!")
    with pytest.raises(RuntimeError, match="ADMIN_PASSWORD"):
        Settings(ENVIRONMENT="production", SECRET_KEY="a" * 40, ADMIN_PASSWORD="Finanza@Admin2026!")


def test_robots_and_manifest_hardened():
    robots = open("static/robots.txt").read()
    assert "localhost" not in robots
    assert "https://bankfinanza.fly.dev/sitemap" in robots
    assert "/api/v1/kyc/documents" not in robots

    manifest = json.load(open("static/manifest.json"))
    assert all("/admin" not in s.get("url", "") for s in manifest.get("shortcuts", []))


def test_hardening_end_to_end():
    if os.path.exists("/tmp/finanza_hardening_test.db"):
        os.remove("/tmp/finanza_hardening_test.db")

    with TestClient(main.app, raise_server_exceptions=False) as client:
        # 1. Security headers + HEAD support on /signin
        head_resp = client.head("/signin")
        assert head_resp.status_code == 200
        assert head_resp.headers.get("x-content-type-options") == "nosniff"
        assert head_resp.headers.get("x-frame-options") == "DENY"
        assert "strict-origin-when-cross-origin" in (head_resp.headers.get("referrer-policy") or "")
        assert head_resp.headers.get("content-security-policy")

        # 2. Unauthenticated requests to previously open routers must return 401
        for method, path in [
            ("GET", "/api/v1/accounts/1"),
            ("GET", "/api/v1/accounts/1/transactions"),
            ("POST", "/api/v1/bill-pay/payees"),
            ("GET", "/api/v1/fraud/dashboard"),
            ("GET", "/api/v1/fraud/rules"),
            ("GET", "/api/v1/treasury/dashboard"),
            ("GET", "/api/v1/treasury/portfolios"),
            ("GET", "/api/v1/settlement/dashboard"),
            ("GET", "/api/v1/settlement/pools"),
            ("GET", "/api/v1/settlement/fx-quote?from_currency=USD&to_currency=EUR&amount=100"),
            ("GET", "/api/v1/blockchain/status"),
            ("GET", "/api/v1/monitoring/metrics"),
            ("GET", "/api/v1/hmda/fair-lending/approval-rate-analysis"),
            ("GET", "/api/v1/mobile-deposit/1/status"),
            ("GET", "/api/v1/loans/1/interest"),
        ]:
            r = client.request(method, path)
            assert r.status_code == 401, f"Expected 401 for unauth {method} {path}, got {r.status_code}"

        # 3. Webhook fail-closed signature check
        for wpath in [
            "/webhooks/cards/events",
            "/webhooks/payments/ach",
            "/webhooks/compliance/ofac",
            "/webhooks/credit/bureau",
            "/webhooks/crypto/events",
            "/webhooks/fx/events",
            "/webhooks/payment/flutterwave",
            "/webhooks/custom/slot1",
        ]:
            r = client.post(wpath, json={"type": "test"})
            assert r.status_code in (401, 503), f"Webhook {wpath} bypassed auth: {r.status_code}"

        # 4. Public form submission works anonymously; admin listing remains 401
        f_pub = client.post("/api/v1/forms/", json={
            "form_type": "callback",
            "data": json.dumps({"name": "Visitor", "email": "v@example.com"}),
        })
        assert f_pub.status_code == 201, f"Public form failed: {f_pub.status_code} {f_pub.text}"
        assert client.get("/api/v1/forms/").status_code == 401

        # 5. Register two users + verify HttpOnly cookie + non-admin RBAC + transfer logic
        r_a = client.post("/api/v1/auth/register", json={
            "full_name": "Alice User",
            "email": "alice_sec@example.com",
            "password": "StrongPassword123!",
            "confirm_password": "StrongPassword123!",
            "terms_accepted": True,
            "privacy_accepted": True,
        })
        r_b = client.post("/api/v1/auth/register", json={
            "full_name": "Bob User",
            "email": "bob_sec@example.com",
            "password": "StrongPassword123!",
            "confirm_password": "StrongPassword123!",
            "terms_accepted": True,
            "privacy_accepted": True,
        })
        assert r_a.status_code == 201 and r_b.status_code == 201
        alice_id = r_a.json()["user_id"]
        bob_id = r_b.json()["user_id"]

        login_a = client.post("/api/v1/auth/login", data={
            "username": "alice_sec@example.com",
            "password": "StrongPassword123!",
        })
        assert login_a.status_code == 200
        cookies = login_a.headers.get_list("set-cookie")
        assert any("httponly" in c.lower() for c in cookies), f"Missing HttpOnly in {cookies}"
        alice_hdrs = {"Authorization": f"Bearer {login_a.json()['access_token']}"}

        # Standard user cannot hit admin endpoints (must get 403)
        for admin_path in [
            "/api/v1/fraud/dashboard",
            "/api/v1/treasury/dashboard",
            "/api/v1/settlement/dashboard",
            "/api/v1/monitoring/metrics",
            "/api/v1/forms/",
        ]:
            assert client.get(admin_path, headers=alice_hdrs).status_code == 403

        # Standard user CAN access /api/v1/settlement/fx-quote
        assert client.get("/api/v1/settlement/fx-quote?from_currency=USD&to_currency=EUR&amount=100", headers=alice_hdrs).status_code == 200

        # Standard user cannot access Account #1 (IDOR blocked -> 403)
        assert client.get("/api/v1/accounts/1", headers=alice_hdrs).status_code == 403

        # Unverified user blocked from transfers & deposits (403) until email OTP is verified
        tr_unverified = client.post("/api/transfers", json={"recipient_id": bob_id, "amount": 10.0}, headers=alice_hdrs)
        assert tr_unverified.status_code == 403
        dep_unverified = client.post("/api/v1/deposits/", json={"amount": 10.0, "deposit_type": "savings"}, headers=alice_hdrs)
        assert dep_unverified.status_code == 403

        # Verify Alice's email with the OTP generated during registration
        from otp_service import otp_service as _otp_svc
        raw_otp = _otp_svc._get("finanza:otp:alice_sec@example.com")
        assert raw_otp is not None
        alice_otp = raw_otp.split(":", 1)[0]
        ver_resp = client.post("/api/v1/auth/verify-email", json={"email": "alice_sec@example.com", "code": alice_otp})
        assert ver_resp.status_code == 200 and ver_resp.json()["success"] is True

        # Transfer validation: self-transfer rejected cleanly (400), no Account.user_id 500 crash!
        tr_self = client.post("/api/transfers", json={"recipient_id": alice_id, "amount": 10.0}, headers=alice_hdrs)
        assert tr_self.status_code == 400
        tr_low = client.post("/api/transfers", json={"recipient_id": bob_id, "amount": 10.0}, headers=alice_hdrs)
        assert tr_low.status_code == 400  # Insufficient balance / no 500 AttributeError!
        assert "user_id" not in tr_low.text

        # 6. WebSockets reject unauthenticated / non-admin connections (clear cookie jar first!)
        saved_cookies = dict(client.cookies)
        client.cookies.clear()
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/fund-updates"):
                pass
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/fraud-alerts") as ws:
                ws.send_json({"type": "auth", "token": "invalid.jwt.token"})
                ws.receive_json()
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/fraud-alerts") as ws:
                ws.send_json({"type": "auth", "token": login_a.json()["access_token"]})
                ws.receive_json()
        client.cookies.update(saved_cookies)

        # Authenticated user can connect to /ws/fund-updates, allowed own channel, denied others
        with client.websocket_connect(f"/ws/fund-updates?token={login_a.json()['access_token']}") as ws:
            ws.send_json({"type": "subscribe", "channels": ["approval"]})
            err = ws.receive_json()
            assert err["type"] == "error"
            ws.send_json({"type": "ping"})
            pong = ws.receive_json()
            assert pong["type"] == "pong"

        # 7. Verify Startup ID=1 invariant: sysreserve@finanza.com owns ID=1 & SYS-RESERVE-0001
        import asyncio
        async def _check_reserve():
            async with SessionLocal() as db:
                u1 = (await db.execute(select(User).where(User.id == 1))).scalar_one()
                assert u1.email == "sysreserve@finanza.com", f"Expected sysreserve at ID=1, got {u1.email}"
                acc = (await db.execute(select(Account).where(Account.account_number == "SYS-RESERVE-0001"))).scalar_one()
                assert acc.owner_id == u1.id
        asyncio.run(_check_reserve())



def test_production_mode_disables_docs_and_sandbox():
    import subprocess
    code = (
        "import os; "
        "os.environ['USE_LOCAL_DB']='true'; "
        "os.environ['DATABASE_URL']='sqlite+aiosqlite:////tmp/finanza_hardening_prod_test.db'; "
        "os.environ['ENVIRONMENT']='production'; "
        "os.environ['SECRET_KEY']='prod_test_secret_key_over_32_characters_long_12345'; "
        "os.environ['ADMIN_PASSWORD']='ProdStrongAdmin2026!'; "
        "from fastapi.testclient import TestClient; "
        "import main; "
        "assert main.app.docs_url is None; "
        "assert main.app.openapi_url is None; "
        "c = TestClient(main.app); "
        "assert c.get('/docs').status_code == 404; "
        "assert c.get('/openapi.json').status_code == 404; "
        "assert c.get('/sandbox/payments/status').status_code == 404"
    )
    res = subprocess.run([sys.executable, "-c", code], cwd=os.path.dirname(__file__) or ".", capture_output=True, text=True)
    assert res.returncode == 0, f"Prod test failed: {res.stdout}\n{res.stderr}"



def test_signup_biometrics_kyc_and_dual_control():
    import hashlib
    import io
    import struct
    from PIL import Image
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    import pyotp
    import webauthn_service as wa

    if os.path.exists("/tmp/finanza_hardening_extra.db"):
        os.remove("/tmp/finanza_hardening_extra.db")

    # Ensure clean rate limiter / otp state for this test
    from rate_limiter_service import get_rate_limiter
    get_rate_limiter().requests.clear()

    with TestClient(main.app, raise_server_exceptions=False) as client:
        # 1. Disposable email & weak password blocked on signup
        r_disp = client.post("/api/v1/auth/register", json={
            "full_name": "Temp User",
            "email": "temp@mailinator.com",
            "password": "StrongPassword123!",
            "terms_accepted": True,
        })
        assert r_disp.status_code == 400

        r_weak = client.post("/api/v1/auth/register", json={
            "full_name": "Bob Builder",
            "email": "bobbuilder@example.com",
            "password": "BobBuilder123!",  # contains name
            "terms_accepted": True,
        })
        assert r_weak.status_code == 422

        # 2. Register legitimate user (role="admin" must be ignored)
        reg = client.post("/api/v1/auth/register", json={
            "full_name": "Claire Customer",
            "email": "claire_sec@example.com",
            "password": "StrongPassword123!",
            "confirm_password": "StrongPassword123!",
            "terms_accepted": True,
            "privacy_accepted": True,
            "role": "admin",
        })
        assert reg.status_code == 201
        reg_data = reg.json()
        assert reg_data["admin_role"] == "STANDARD"
        claire_id = reg_data["user_id"]
        claire_hdrs = {"Authorization": f"Bearer {reg_data['access_token']}"}

        # check-email must NOT enumerate registered emails
        ce1 = client.get("/api/v1/auth/check-email?email=claire_sec@example.com")
        ce2 = client.get("/api/v1/auth/check-email?email=nobody_here_12345@example.com")
        assert ce1.json()["available"] is True and ce2.json()["available"] is True

        # Verify email OTP & check resend cooldown
        from otp_service import otp_service as _otp_svc
        otp_code = _otp_svc._get("finanza:otp:claire_sec@example.com").split(":", 1)[0]
        assert client.post("/api/v1/auth/verify-email", json={"email": "claire_sec@example.com", "code": otp_code}).status_code == 200

        # Second user for isolation checks
        reg2 = client.post("/api/v1/auth/register", json={
            "full_name": "Dan Customer",
            "email": "dan_sec@example.com",
            "password": "StrongPassword123!",
            "terms_accepted": True,
        })
        assert reg2.status_code == 201
        dan_hdrs = {"Authorization": f"Bearer {reg2.json()['access_token']}"}

        # 3. Cryptographic WebAuthn Biometrics: enroll real EC P-256 keypair
        priv = ec.generate_private_key(ec.SECP256R1())
        spki_der = priv.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        cred_id = wa.b64url_encode(b"cred-claire-device-1")

        opts_r = client.post("/api/v1/auth/biometric/register/options", headers=claire_hdrs)
        assert opts_r.status_code == 200
        reg_opts = opts_r.json()
        rp_id = reg_opts["rp"]["id"]
        rp_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()

        reg_cd = json.dumps({
            "type": "webauthn.create",
            "challenge": reg_opts["challenge"],
            "origin": f"http://{rp_id}",
        }).encode("utf-8")
        reg_auth_data = rp_hash + bytes([0x05]) + struct.pack(">I", 1)
        ver_reg = client.post("/api/v1/auth/biometric/register/verify", headers=claire_hdrs, json={
            "credential_id": cred_id,
            "clientDataJSON": wa.b64url_encode(reg_cd),
            "authenticatorData": wa.b64url_encode(reg_auth_data),
            "publicKey": wa.b64url_encode(spki_der),
            "publicKeyAlgorithm": -7,
            "device_name": "Claire Pixel",
        })
        assert ver_reg.status_code == 200, ver_reg.text
        assert ver_reg.json()["devices"][0]["has_public_key"] is True

        # Forged signature on biometric login MUST be rejected (401)!
        login_opts = client.post("/api/v1/auth/biometric/login/options", json={"email": "claire_sec@example.com"}).json()
        login_cd = json.dumps({
            "type": "webauthn.get",
            "challenge": login_opts["challenge"],
            "origin": f"http://{rp_id}",
        }).encode("utf-8")
        login_auth_data = rp_hash + bytes([0x05]) + struct.pack(">I", 2)
        forged_login = client.post("/api/v1/auth/biometric/login/verify", json={
            "credential_id": cred_id,
            "clientDataJSON": wa.b64url_encode(login_cd),
            "authenticatorData": wa.b64url_encode(login_auth_data),
            "signature": wa.b64url_encode(b"0" * 64),
        })
        assert forged_login.status_code == 401

        # Valid ECDSA signature MUST succeed!
        login_opts2 = client.post("/api/v1/auth/biometric/login/options", json={"email": "claire_sec@example.com"}).json()
        login_cd2 = json.dumps({
            "type": "webauthn.get",
            "challenge": login_opts2["challenge"],
            "origin": f"http://{rp_id}",
        }).encode("utf-8")
        login_auth_data2 = rp_hash + bytes([0x05]) + struct.pack(">I", 2)
        real_sig = priv.sign(login_auth_data2 + hashlib.sha256(login_cd2).digest(), ec.ECDSA(hashes.SHA256()))
        ok_login = client.post("/api/v1/auth/biometric/login/verify", json={
            "credential_id": cred_id,
            "clientDataJSON": wa.b64url_encode(login_cd2),
            "authenticatorData": wa.b64url_encode(login_auth_data2),
            "signature": wa.b64url_encode(real_sig),
        })
        assert ok_login.status_code == 200, ok_login.text
        assert ok_login.json()["access_token"]

        # Step-up biometric verification
        su_opts = client.post("/api/v1/auth/step-up/options", headers=claire_hdrs, json={"action": "transfer"}).json()
        su_cd = json.dumps({
            "type": "webauthn.get",
            "challenge": su_opts["challenge"],
            "origin": f"http://{rp_id}",
        }).encode("utf-8")
        su_auth = rp_hash + bytes([0x05]) + struct.pack(">I", 3)
        su_sig = priv.sign(su_auth + hashlib.sha256(su_cd).digest(), ec.ECDSA(hashes.SHA256()))
        su_ver = client.post("/api/v1/auth/step-up/verify", headers=claire_hdrs, json={
            "action": "transfer",
            "credential_id": cred_id,
            "clientDataJSON": wa.b64url_encode(su_cd),
            "authenticatorData": wa.b64url_encode(su_auth),
            "signature": wa.b64url_encode(su_sig),
        })
        assert su_ver.status_code == 200 and su_ver.json()["step_up_token"]

        # 4. Security router 2FA & change-password hardening (and biometric credentials preserved!)
        assert client.post("/api/security/2fa/verify", headers=claire_hdrs, json={"code": "999999"}).status_code == 401
        setup_2fa = client.get("/api/security/2fa/setup", headers=claire_hdrs).json()
        totp_code = pyotp.TOTP(setup_2fa["secret"]).now()
        en_2fa = client.post("/api/security/2fa/enable", headers=claire_hdrs, json={"secret": setup_2fa["secret"], "code": totp_code})
        assert en_2fa.status_code == 200
        # Enabling 2FA must NOT wipe out WebAuthn credentials
        devs = client.get("/api/v1/auth/biometric/devices", headers=claire_hdrs).json()["devices"]
        assert len(devs) == 1

        # Wrong old_password rejected
        cp_bad = client.post("/api/security/change-password", headers=claire_hdrs, json={
            "old_password": "WrongPassword1!",
            "new_password": "NewStrongPassword99!",
            "confirm_password": "NewStrongPassword99!",
        })
        assert cp_bad.status_code == 401

        # 5. Private KYC upload + magic-byte check + selfie liveness + owner-only access
        bad_kyc = client.post(
            "/api/user/kyc/submit",
            headers=claire_hdrs,
            data={"full_name": "Claire Customer", "document_type": "passport", "document_number": "P99887766", "date_of_birth": "1995-05-05", "address": "1 Main St"},
            files={"document_front": ("evil.jpg", b"<script>alert(1)</script>", "image/jpeg")},
        )
        assert bad_kyc.status_code == 400

        liveness_res = client.get("/api/v1/kyc/liveness/challenge", headers=claire_hdrs).json()
        img_buf = io.BytesIO()
        Image.new("RGB", (240, 240), "navy").save(img_buf, format="JPEG")
        selfie_buf = io.BytesIO()
        Image.new("RGB", (240, 240), "teal").save(selfie_buf, format="JPEG")

        good_kyc = client.post(
            "/api/user/kyc/submit",
            headers=claire_hdrs,
            data={
                "full_name": "Claire Customer",
                "document_type": "passport",
                "document_number": "P99887766",
                "date_of_birth": "1995-05-05",
                "address": "1 Main St",
                "liveness_token": liveness_res["liveness_token"],
            },
            files={
                "document_front": ("id_front.jpg", img_buf.getvalue(), "image/jpeg"),
                "selfie": ("selfie.jpg", selfie_buf.getvalue(), "image/jpeg"),
            },
        )
        assert good_kyc.status_code == 200, good_kyc.text
        kyc_data = good_kyc.json()
        assert kyc_data["document_front_url"].startswith(f"/api/v1/kyc/files/{claire_id}/")
        assert kyc_data["selfie_url"].startswith(f"/api/v1/kyc/files/{claire_id}/")
        assert kyc_data["liveness_verified"] is True
        assert kyc_data["document_number"] == "*****7766"

        # Dan cannot access Claire's private KYC file (403); Claire can (200)
        assert client.get(kyc_data["selfie_url"], headers=dan_hdrs).status_code == 403
        assert client.get(kyc_data["selfie_url"], headers=claire_hdrs).status_code == 200

        # 6. Dual-control gate for >= $10,000 admin balance adjustments
        admin_login = client.post("/api/v1/auth/login", data={
            "username": "admin@admin.com",
            "password": os.environ["ADMIN_PASSWORD"],
        })
        assert admin_login.status_code == 200
        adm_hdrs = {"Authorization": f"Bearer {admin_login.json()['access_token']}"}
        adj_resp = client.post("/api/admin/intervention/balance/adjust", headers=adm_hdrs, json={
            "user_id": claire_id,
            "amount": 15000.0,
            "reason_code": "DISPUTE_SETTLEMENT",
            "description": "High value adjustment test",
        })
        assert adj_resp.status_code == 202
        assert adj_resp.json()["approval_required"] is True
