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
from models import User, Account, Transaction
from database import SessionLocal


def test_production_config_fails_fast_without_secrets():
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        Settings(ENVIRONMENT="production", SECRET_KEY="CHANGE_ME_SET_SECRET_KEY_ENV_VAR", ADMIN_PASSWORD="StrongPassword123!")
    with pytest.raises(RuntimeError, match="ADMIN_PASSWORD"):
        Settings(ENVIRONMENT="production", SECRET_KEY="a" * 40, ADMIN_PASSWORD="Finanza@Admin2026!")


def test_robots_and_manifest_hardened():
    robots = open("static/robots.txt").read()
    assert "localhost" not in robots
    assert "https://ibankfinanza.fly.dev/sitemap" in robots
    assert "/api/v1/kyc/documents" not in robots

    manifest = json.load(open("static/manifest.json"))
    assert all("/admin" not in s.get("url", "") for s in manifest.get("shortcuts", []))


def test_hardening_end_to_end():
    import asyncio as _aio
    from database import engine as _db_engine, sync_engine as _sync_engine
    try:
        _aio.run(_db_engine.dispose())
    except Exception:
        pass
    try:
        _sync_engine.dispose()
    except Exception:
        pass
    if os.path.exists("/tmp/finanza_hardening_test.db"):
        os.remove("/tmp/finanza_hardening_test.db")
        import main
        main.db_tables_created = False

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
            "origin": f"https://{rp_id}",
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
            "origin": f"https://{rp_id}",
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
            "origin": f"https://{rp_id}",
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

        # Discoverable (username-less / empty email) biometric login MUST work when signature verifies (and increment sign_count)
        disc_opts_resp = client.post("/api/v1/auth/biometric/login/options", json={})
        assert disc_opts_resp.status_code == 200, disc_opts_resp.text
        disc_opts = disc_opts_resp.json()
        assert disc_opts.get("discoverable") is True and disc_opts.get("allowCredentials") == []
        disc_cd = json.dumps({
            "type": "webauthn.get",
            "challenge": disc_opts["challenge"],
            "origin": f"https://{rp_id}",
        }).encode("utf-8")
        disc_auth_data = rp_hash + bytes([0x05]) + struct.pack(">I", 3)
        disc_sig = priv.sign(disc_auth_data + hashlib.sha256(disc_cd).digest(), ec.ECDSA(hashes.SHA256()))
        disc_ok = client.post("/api/v1/auth/biometric/login/verify", json={
            "credential_id": cred_id,
            "clientDataJSON": wa.b64url_encode(disc_cd),
            "authenticatorData": wa.b64url_encode(disc_auth_data),
            "signature": wa.b64url_encode(disc_sig),
        })
        assert disc_ok.status_code == 200, disc_ok.text
        assert disc_ok.json().get("email") == "claire_sec@example.com" and disc_ok.json().get("access_token")

        # Step-up biometric verification
        su_opts = client.post("/api/v1/auth/step-up/options", headers=claire_hdrs, json={"action": "transfer"}).json()
        su_cd = json.dumps({
            "type": "webauthn.get",
            "challenge": su_opts["challenge"],
            "origin": f"https://{rp_id}",
        }).encode("utf-8")
        su_auth = rp_hash + bytes([0x05]) + struct.pack(">I", 4)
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


def test_live_audit_fixes_and_idor_hardening():
    import asyncio
    from sqlalchemy import select
    from models import Account, User, Card, Loan
    from security_validators import is_safe_outbound_url
    from ws_manager import WebSocketManager
    import main as main_mod
    from database import SessionLocal
    from otp_service import otp_service as _otp_svc
    from rate_limiter_service import get_rate_limiter

    # 1. URL safety checks for outbound integrations & webhooks
    assert is_safe_outbound_url("https://hooks.example.com/webhook")[0] is True
    for bad_url in [
        "http://127.0.0.1:8000/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://localhost/health",
        "ftp://example.com/file",
        "http://[::1]/",
    ]:
        assert is_safe_outbound_url(bad_url)[0] is False, f"Expected unsafe URL rejected: {bad_url}"

    # 2. Startup default role creation skipped in production
    async def _check_prod_seed():
        prev_env = main_mod.settings.ENVIRONMENT
        try:
            main_mod.settings.ENVIRONMENT = "production"
            res = await main_mod.create_default_admin_roles()
            assert res is None
        finally:
            main_mod.settings.ENVIRONMENT = prev_env
    asyncio.run(_check_prod_seed())

    # 3. Scoped WebSocket broadcast routing (user + admin only, not unrelated peers)
    class _FakeWS:
        def __init__(self):
            self.sent = []
        async def accept(self):
            pass
        async def send_text(self, text):
            self.sent.append(text)

    async def _check_ws_scope():
        mgr = WebSocketManager()
        ws_sender = _FakeWS()
        ws_other = _FakeWS()
        ws_admin = _FakeWS()
        await mgr.connect(ws_sender, user_id=101, is_admin=False)
        await mgr.connect(ws_other, user_id=202, is_admin=False)
        await mgr.connect(ws_admin, user_id=1, is_admin=True)
        await mgr.send_json({"event": "transfer:completed", "data": {"sender_id": 101, "amount": 50}})
        assert len(ws_sender.sent) == 1
        assert len(ws_admin.sent) == 1
        assert len(ws_other.sent) == 0, "Unrelated customer received someone else's transfer event!"
    asyncio.run(_check_ws_scope())

    import asyncio as _aio
    from database import engine as _db_engine, sync_engine as _sync_engine
    try:
        _aio.run(_db_engine.dispose())
    except Exception:
        pass
    try:
        _sync_engine.dispose()
    except Exception:
        pass
    if os.path.exists("/tmp/finanza_hardening_test.db"):
        os.remove("/tmp/finanza_hardening_test.db")
        main_mod.db_tables_created = False
    get_rate_limiter().requests.clear()

    with TestClient(main_mod.app, raise_server_exceptions=False) as client:
        # 4. Security headers, Permissions-Policy webcam allowance, CSP cleanup & RateLimit header
        r_html = client.get("/signin")
        assert r_html.status_code == 200
        pp = r_html.headers.get("permissions-policy", "")
        assert "camera=(self)" in pp
        csp = r_html.headers.get("content-security-policy", "")
        assert "unsafe-eval" not in csp
        r1 = client.get("/api/v1/system/status")
        r2 = client.get("/api/v1/system/status")
        rem1 = int(r1.headers.get("x-ratelimit-remaining", "-1"))
        rem2 = int(r2.headers.get("x-ratelimit-remaining", "-1"))
        assert rem1 > rem2 >= 0, f"Expected decrementing X-RateLimit-Remaining, got {rem1} -> {rem2}"

        # 5. System status reads maintenance_mode dynamically & heartbeat rejects unauthenticated
        assert client.get("/api/v1/auth/heartbeat").status_code == 401
        assert client.get("/api/v1/system/status").json()["maintenance"] is False

        # Register two standard verified & KYC-approved customers (Eve & Frank)
        def _register_and_verify(full_name, email):
            reg = client.post("/api/v1/auth/register", json={
                "full_name": full_name,
                "email": email,
                "password": "StrongPassword123!",
                "confirm_password": "StrongPassword123!",
                "terms_accepted": True,
                "privacy_accepted": True,
            })
            assert reg.status_code == 201, reg.text
            uid = reg.json()["user_id"]
            tok = reg.json()["access_token"]
            otp = _otp_svc._get(f"finanza:otp:{email}").split(":", 1)[0]
            assert client.post("/api/v1/auth/verify-email", json={"email": email, "code": otp}).status_code == 200
            return uid, {"Authorization": f"Bearer {tok}"}, tok

        import uuid as _uuid
        _sfx = _uuid.uuid4().hex[:8]
        eve_email = f"eve_audit_{_sfx}@example.com"
        eve_id, eve_hdrs, _ = _register_and_verify("Eve Verified", eve_email)
        frank_id, frank_hdrs, _ = _register_and_verify("Frank Verified", f"frank_audit_{_sfx}@example.com")

        # Legacy POST /api/v1/users/ disabled (410 Gone)
        assert client.post("/api/v1/users/", json={"email": "x@example.com"}).status_code == 410

        # Profile update requires current_password for email or password change
        assert client.put("/api/v1/users/profile", headers=eve_hdrs, json={"email": "eve_new@example.com"}).status_code == 401
        assert client.put("/api/v1/users/profile", headers=eve_hdrs, json={"password": "AnotherStrong123!"}).status_code == 401

        # Biometric login options does not leak unregistered vs registered status (uniform 404)
        b_miss = client.post("/api/v1/auth/biometric/login/options", json={"email": "nobody999@example.com"})
        b_hit_no_cred = client.post("/api/v1/auth/biometric/login/options", json={"email": eve_email})
        assert b_miss.status_code == 404 and b_hit_no_cred.status_code == 404
        assert b_miss.json()["detail"] == b_hit_no_cred.json()["detail"]

        # Authenticated heartbeat returns token_expiry & refresh rotates cookie
        hb = client.get("/api/v1/auth/heartbeat", headers=eve_hdrs)
        assert hb.status_code == 200 and "token_expiry" in hb.json()
        ref = client.post("/api/v1/auth/refresh", headers=eve_hdrs)
        assert ref.status_code == 200 and ref.json()["access_token"]

        # Login audit requires auth (clear cookies from registration first)
        client.cookies.clear()
        audit_body = {"action": "login_check", "email": eve_email, "ip_address": "127.0.0.1", "timestamp": "2026-12-11T00:00:00Z"}
        assert client.post("/api/v1/auth/login-audit", json=audit_body).status_code == 401
        assert client.post("/api/v1/auth/login-audit", headers=eve_hdrs, json=audit_body).status_code == 200

        # Admin /user/admin/user-info omits raw token from JSON
        adm_login = client.post("/api/v1/auth/login", data={
            "username": "admin@admin.com",
            "password": os.environ["ADMIN_PASSWORD"],
        })
        assert adm_login.status_code == 200
        adm_tok = adm_login.json()["access_token"]
        adm_hdrs = {"Authorization": f"Bearer {adm_tok}"}
        adm_info = client.get("/user/admin/user-info", headers=adm_hdrs)
        assert adm_info.status_code == 200
        assert "access_token" not in adm_info.json() and "token" not in adm_info.json()

        # Unauthenticated WebSocket rejected on /api/v1/fund/ws/updates and /ws/users
        client.cookies.clear()
        with pytest.raises(Exception):
            with client.websocket_connect("/api/v1/fund/ws/updates"):
                pass
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/users"):
                pass

        # Seed balances, KYC approved, 2FA enabled on Eve, cards, accounts, loan for ownership & transfer tests
        import pyotp
        eve_secret = pyotp.random_base32()
        async def _seed_entities():
            async with SessionLocal() as db:
                eve = (await db.execute(select(User).where(User.id == eve_id))).scalar_one()
                frank = (await db.execute(select(User).where(User.id == frank_id))).scalar_one()
                eve.kyc_status = "approved"
                frank.kyc_status = "approved"
                eve.mfa_enabled = True
                eve.mfa_secret = eve_secret
                eve_acc = Account(owner_id=eve_id, account_number="ACC-EVE-1001", account_type="checking", balance=10000.0, currency="USD", status="active")
                frank_acc = Account(owner_id=frank_id, account_number="ACC-FRANK-2001", account_type="checking", balance=500.0, currency="USD", status="active")
                db.add_all([eve_acc, frank_acc])
                await db.flush()
                eve_card = Card(user_id=eve_id, card_number="400000******1111", card_type="credit", status="active", balance=200.0, credit_limit=2000.0, expiry_date="12/29")
                frank_card = Card(user_id=frank_id, card_number="400000******2222", card_type="credit", status="active", balance=150.0, credit_limit=2000.0, expiry_date="12/29")
                frank_loan = Loan(user_id=frank_id, amount=5000.0, remaining_balance=5000.0, interest_rate=5.0, term_months=12, status="active", purpose="Test")
                db.add_all([eve_card, frank_card, frank_loan])
                await db.commit()
                return eve_acc.id, frank_acc.id, eve_card.id, frank_card.id, frank_loan.id

        eve_acc_id, frank_acc_id, eve_card_id, frank_card_id, frank_loan_id = asyncio.run(_seed_entities())

        # 6. /api/user/transfers validation, step-up MFA for >= 500, and Idempotency-Key deduplication
        assert client.post("/api/user/transfers", headers=eve_hdrs, json={"recipient_account": "ACC-FRANK-2001", "amount": -50}).status_code == 400
        assert client.post("/api/user/transfers", headers=eve_hdrs, json={"recipient_account": "ACC-FRANK-2001", "amount": "NaN"}).status_code == 400
        assert client.post("/api/user/transfers", headers=eve_hdrs, json={"recipient_account": "ACC-FRANK-2001", "amount": 3000}).status_code == 403

        # Verify step-up with TOTP code and replay Idempotency-Key safely
        su_res = client.post("/api/v1/auth/step-up/verify", headers=eve_hdrs, json={"code": pyotp.TOTP(eve_secret).now()})
        assert su_res.status_code == 200, su_res.text
        step_tok = su_res.json()["step_up_token"]
        idem = "idem-key-audit-001"
        tr_headers = {**eve_hdrs, "Idempotency-Key": idem, "X-Step-Up-Token": step_tok}
        tr_payload = {"recipient_account": "ACC-FRANK-2001", "amount": 2600.0, "transfer_type": "internal", "description": "Step-up verified"}
        tr_ok = client.post("/api/user/transfers", headers=tr_headers, json=tr_payload)
        assert tr_ok.status_code == 200, tr_ok.text
        ref1 = tr_ok.json()["reference_number"]

        # Same Idempotency-Key + same payload returns same reference without double-debiting
        tr_replay = client.post("/api/user/transfers", headers={**eve_hdrs, "Idempotency-Key": idem}, json=tr_payload)
        assert tr_replay.status_code == 200
        assert tr_replay.json()["reference_number"] == ref1

        # Same Idempotency-Key + different payload returns 409 Conflict
        tr_conflict = client.post("/api/user/transfers", headers={**eve_hdrs, "Idempotency-Key": idem}, json={**tr_payload, "amount": 100.0})
        assert tr_conflict.status_code == 409

        # Card balance negative amount rejected
        assert client.post(f"/api/user/cards/{eve_card_id}/balance", headers=eve_hdrs, params={"amount": -10, "transaction_type": "topup"}).status_code == 400

        # 7. Webhook ownership, secret masking, GET method removal, and SSRF protection
        wh_bad = client.post("/api/v1/webhooks/register", headers=eve_hdrs, json={"name": "SSRF", "url": "http://169.254.169.254/latest/meta-data/", "events": ["transfer.completed"]})
        assert wh_bad.status_code == 400
        wh_ok = client.post("/api/v1/webhooks/register", headers=eve_hdrs, json={"name": "Eve Hook", "url": "https://hooks.example.com/eve", "events": ["transfer.completed"]})
        assert wh_ok.status_code == 201, wh_ok.text
        wh_id = wh_ok.json()["id"]
        # Frank cannot view, update, test, rotate, or delete Eve's webhook
        assert client.get(f"/api/v1/webhooks/{wh_id}", headers=frank_hdrs).status_code == 403
        assert client.post(f"/api/v1/webhooks/{wh_id}/rotate-secret", headers=frank_hdrs).status_code == 403
        assert client.get(f"/api/v1/webhooks/delete/{wh_id}", headers=eve_hdrs).status_code in (404, 405)
        assert client.get(f"/api/v1/webhooks/{wh_id}/rotate-secret", headers=eve_hdrs).status_code in (404, 405)
        # Secret key is masked on GET
        wh_get = client.get(f"/api/v1/webhooks/{wh_id}", headers=eve_hdrs)
        assert wh_get.status_code == 200 and "..." in wh_get.json()["secret_key"] and len(wh_get.json()["secret_key"]) < 20

        # 8. Ownership checks across bill-pay, cards, payments, loans, currencies, blockchain, mobile deposit
        payee = client.post("/api/v1/bill-pay/payees", headers=frank_hdrs, json={"payee_name": "Electric Co", "account_number": "998877", "payee_type": "utility"})
        assert payee.status_code == 200, payee.text
        frank_payee_id = payee.json()["id"]
        assert client.delete(f"/api/v1/bill-pay/payees/{frank_payee_id}", headers=eve_hdrs).status_code == 403
        assert client.post("/api/v1/bill-pay/payments", headers=eve_hdrs, json={"account_id": frank_acc_id, "payee_id": frank_payee_id, "amount": 25}).status_code == 403

        assert client.post("/api/v1/cards/authorize", headers=eve_hdrs, params={"card_id": frank_card_id, "amount": 50, "merchant": "Test"}).status_code == 403
        assert client.post(f"/api/v1/cards/pay-balance/{frank_card_id}", headers=eve_hdrs, params={"amount": 10}).status_code == 403
        assert client.post("/api/v1/cards/settle", headers=eve_hdrs, params={"card_id": eve_card_id, "auth_code": "AUTH1", "amount": 10, "merchant": "Test"}).status_code == 403

        assert client.post("/api/v1/loans/payment/" + str(frank_loan_id), headers=eve_hdrs, params={"amount": 50}).status_code == 403
        assert client.get("/api/v1/loans/details/" + str(frank_loan_id), headers=eve_hdrs).status_code == 403

        assert client.post("/api/v1/currencies/enable", headers=eve_hdrs, json={"account_id": frank_acc_id, "base_currency": "USD", "secondary_currencies": "EUR,GBP"}).status_code == 403
        cur_ok = client.post("/api/v1/currencies/enable", headers=eve_hdrs, json={"account_id": eve_acc_id, "base_currency": "USD", "secondary_currencies": "EUR,GBP"})
        assert cur_ok.status_code == 200, cur_ok.text
        assert client.post("/api/v1/fx/transfer", headers=eve_hdrs, json={"from_account_id": frank_acc_id, "to_account_id": eve_acc_id, "from_currency": "USD", "to_currency": "EUR", "amount": 10}).status_code == 403

        assert client.post("/api/v1/blockchain/wallet/create", headers=eve_hdrs, params={"user_id": frank_id}).status_code == 403
        assert client.get(f"/api/v1/blockchain/balance/CRYPTO_{frank_id}_ETH", headers=eve_hdrs).status_code == 403
        assert client.get(f"/api/v1/blockchain/balance/CRYPTO_{eve_id}_ETH", headers=eve_hdrs).status_code == 200

        # Mobile deposit preview requires admin auth & approve rejects GET
        assert client.get("/api/v1/mobile-deposit/images/1/preview").status_code == 401
        assert client.get("/api/v1/mobile-deposit/images/1/preview", headers=eve_hdrs).status_code == 403
        assert client.get("/api/v1/mobile-deposit/deposits/1/approve", headers=adm_hdrs).status_code in (404, 405)
        # 9. Regression guards: card initial_bal=0, sub-account negative deposit rejected,
        #    invalid/foreign from_account_id + same-account transfer rejected,
        #    and $10k+ held internal transfer credits recipient when Compliance approves via POST (GET rejected)
        debit_card_res = client.post("/api/user/cards", headers=eve_hdrs, json={"card_type": "debit"})
        assert debit_card_res.status_code == 200, debit_card_res.text
        debit_card_id = debit_card_res.json().get("id") or debit_card_res.json().get("card", {}).get("id")
        if debit_card_id:
            assert client.post(
                f"/api/user/cards/{debit_card_id}/balance",
                headers=eve_hdrs,
                params={"amount": 100, "transaction_type": "withdrawal"},
            ).status_code == 400

        assert client.post(
            "/api/user/accounts",
            headers=eve_hdrs,
            json={"account_type": "savings", "currency": "USD", "initial_deposit": -250},
        ).status_code == 400
        assert client.post(
            "/api/user/accounts",
            headers=eve_hdrs,
            json={"account_type": "savings", "currency": "USD", "initial_deposit": "NaN"},
        ).status_code == 400

        assert client.post(
            "/api/user/transfers",
            headers=eve_hdrs,
            json={"from_account_id": "bad-id", "recipient_account": "ACC-FRANK-2001", "amount": 25},
        ).status_code == 400
        assert client.post(
            "/api/user/transfers",
            headers=eve_hdrs,
            json={"from_account_id": frank_acc_id, "recipient_account": "ACC-FRANK-2001", "amount": 25},
        ).status_code == 403
        assert client.post(
            "/api/user/transfers",
            headers=eve_hdrs,
            json={"from_account_id": eve_acc_id, "recipient_account": "ACC-EVE-1001", "amount": 25},
        ).status_code == 400

        # Fund Eve so she can send a $10,000+ compliance-held internal transfer to Frank
        async def _topup_eve_for_compliance():
            async with SessionLocal() as db:
                e_acc = await db.get(Account, eve_acc_id)
                f_acc = await db.get(Account, frank_acc_id)
                e_acc.balance = 20000.0
                await db.commit()
                return float(f_acc.balance or 0)

        frank_before = asyncio.run(_topup_eve_for_compliance())
        su_res2 = client.post("/api/v1/auth/step-up/verify", headers=eve_hdrs, json={"code": pyotp.TOTP(eve_secret).now()})
        assert su_res2.status_code == 200, su_res2.text
        held_tr = client.post(
            "/api/user/transfers",
            headers={**eve_hdrs, "Idempotency-Key": "idem-held-10k", "X-Step-Up-Token": su_res2.json()["step_up_token"]},
            json={"from_account_id": eve_acc_id, "recipient_account": "ACC-FRANK-2001", "amount": 11000.0, "transfer_type": "internal"},
        )
        assert held_tr.status_code == 200, held_tr.text
        assert held_tr.json()["status"] == "pending_compliance"
        held_tx_id = held_tr.json()["transaction_id"]

        async def _find_flagged_id():
            from models import FlaggedTransaction
            async with SessionLocal() as db:
                ft = (await db.execute(select(FlaggedTransaction).where(FlaggedTransaction.transaction_id == held_tx_id))).scalar_one()
                return ft.id, float((await db.get(Account, frank_acc_id)).balance or 0)

        ft_id, frank_while_held = asyncio.run(_find_flagged_id())
        assert frank_while_held == frank_before

        # GET must not approve compliance resolution
        assert client.get(f"/api/v1/compliance/transaction/{ft_id}/approve", headers=adm_hdrs).status_code in (404, 405)

        # POST approval credits Frank's balance once (idempotent on repeat)
        appr = client.post(
            f"/api/v1/compliance/transaction/{ft_id}/approve",
            headers=adm_hdrs,
            json={"approver_decision": "approved", "approver_notes": "Verified"},
        )
        assert appr.status_code == 200, appr.text
        appr2 = client.post(
            f"/api/v1/compliance/transaction/{ft_id}/approve",
            headers=adm_hdrs,
            json={"approver_decision": "approved", "approver_notes": "Duplicate click"},
        )
        assert appr2.status_code == 200

        async def _frank_after_approval():
            async with SessionLocal() as db:
                return float((await db.get(Account, frank_acc_id)).balance or 0)

        assert asyncio.run(_frank_after_approval()) == frank_before + 11000.0


        # 9. External deposits retain direction, settlement requires admin auth & credits balance/ledger,
        #    reconcile-unsettled is idempotent, deposit withdraw works with empty body, profile aliases persist,
        #    and policy pricing ignores tampered client premium.
        assert client.post("/api/v1/settlement/batch-force-clear?ids=1").status_code in (401, 403)

        fund_res = client.post(
            "/api/user/accounts/fund",
            headers=eve_hdrs,
            json={"amount": 1000.0, "method": "mobile_check", "check_number": "00598", "notes": "Payroll"},
        )
        assert fund_res.status_code == 200, fund_res.text
        fund_data = fund_res.json()
        assert fund_data.get("mobile_deposit_id") is not None
        fnd_txn_id = fund_data["transaction_id"]

        # Transaction serializer exposes direction="credit" for external_deposit
        txns_list = client.get("/api/user/transactions", headers=eve_hdrs).json()
        matched_tx = [t for t in txns_list if t["id"] == fnd_txn_id]
        assert matched_tx and matched_tx[0].get("direction") == "credit"

        # Simulate legacy bug where status was flipped to completed without Ledger credit or balance update
        async def _simulate_stuck_completed():
            async with SessionLocal() as db:
                t = await db.get(Transaction, fnd_txn_id)
                t.status = "completed"
                await db.commit()
                return float((await db.get(Account, eve_acc_id)).balance or 0)

        eve_before_reconcile = asyncio.run(_simulate_stuck_completed())
        rec1 = client.post("/api/v1/transactions/reconcile-unsettled", headers=adm_hdrs)
        assert rec1.status_code == 200, rec1.text
        assert rec1.json()["reconciled_count"] >= 1

        # Re-running reconcile must be idempotent (0 additional credits)
        rec2 = client.post("/api/v1/transactions/reconcile-unsettled", headers=adm_hdrs)
        assert rec2.status_code == 200 and rec2.json()["reconciled_count"] == 0

        async def _eve_after_reconcile():
            async with SessionLocal() as db:
                t = await db.get(Transaction, fnd_txn_id)
                return float((await db.get(Account, eve_acc_id)).balance or 0), t.description

        eve_after_bal, cleaned_desc = asyncio.run(_eve_after_reconcile())
        assert eve_after_bal == eve_before_reconcile + 1000.0
        assert "(Cleared)" in (cleaned_desc or "")

        # Profile aliases save & reload cleanly
        prof_put = client.put(
            "/api/user/profile",
            headers=eve_hdrs,
            json={"phone": "+15550199", "nationality": "US", "zip_code": "10001", "occupation": "Engineer", "income_range": "$150k-$250k"},
        )
        assert prof_put.status_code == 200, prof_put.text
        assert prof_put.json().get("phone") == "+15550199"
        assert prof_put.json().get("zip_code") == "10001"
        assert prof_put.json().get("occupation") == "Engineer"

        # Deposit withdraw succeeds with empty body when deposit is active, rejects pending_payment
        dep_create = client.post(
            "/api/user/deposits",
            headers=eve_hdrs,
            json={"amount": 200.0, "term_months": 12, "deposit_type": "savings", "funding_source": "account_balance"},
        )
        assert dep_create.status_code == 200, dep_create.text
        dep_id = dep_create.json()["id"]
        dep_wd = client.post(f"/api/user/deposits/{dep_id}/withdraw", headers=eve_hdrs)
        assert dep_wd.status_code == 200, dep_wd.text

        # Insurance policy enforces official server plan pricing even if client tampers premium
        pol_res = client.post(
            "/api/user/policies",
            headers=eve_hdrs,
            json={"policy_type": "Executive Life & Family Shield", "premium": 0.01, "coverage_amount": 99999999},
        )
        assert pol_res.status_code == 200, pol_res.text
        assert pol_res.json().get("premium", 150.0) == 150.0
