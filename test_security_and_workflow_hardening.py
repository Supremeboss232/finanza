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
