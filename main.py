import uvicorn

from fastapi import FastAPI

from fastapi.staticfiles import StaticFiles

from fastapi.middleware.cors import CORSMiddleware

from fastapi.responses import FileResponse, RedirectResponse

from fastapi import Request, Depends, status, WebSocket, WebSocketDisconnect, Body, Query

from sqlalchemy import text, select, func

from sqlalchemy.ext.asyncio import AsyncSession

from datetime import timezone, timedelta

from fastapi import HTTPException

import logging

from datetime import datetime

from typing import List, Optional, Dict, Any

import atexit

import time

import asyncio

from pathlib import Path



# Token Cleanup Service & Scheduler

from token_cleanup_service import TokenCleanupService

from apscheduler.schedulers.asyncio import AsyncIOScheduler



# Rate Limiting & MFA

from rate_limiter_service import get_rate_limiter, get_rate_limit_config

from mfa_service import MFAService



from auth import get_current_user_from_cookie

from database import SessionLocal, Base, engine

from auth import auth_router # Use the root auth.py for API endpoints

from routers.private import private_router

from routers.public import public_router

from routers.users import users_router

try:

    from routers.admin import admin_router

except ImportError:

    admin_router = None

from routers.user_pages import router as user_router

from routers.api_users import router as api_users_router

from routers.kyc import kyc_router

from routers.cards import cards_router

from routers.deposits import deposits_router

from routers.loans import loans_router

from routers.investments import investments_router

from routers.payments import router as payments_router

from routers.realtime import realtime_router

from routers.account import router as account_router

from routers.financial_planning import router as financial_planning_router

from routers.insurance import router as insurance_router

from routers.notifications import router as notifications_router

from routers.settings import router as settings_router

from routers.support import router as support_router

from routers.projects import router as projects_router

from routers.transfers import router as transfers_router

from routers.security import router as security_router

from routers.fund_ledger import fund_router

from routers.fund_v1_api import fund_v1_router

from routers.auth_v1_api import auth_v1_router, system_status_router

from routers.audit_v1_api import audit_v1_router

from routers.admin_users import admin_users_router

from routers.admin_transactions_api import admin_transactions_router

from routers.admin_intervention import router as intervention_router

from routers.admin_api_v1 import admin_v1_router

from routers.reporting_api_v1 import reporting_v1_router

from routers.emails import router as emails_router

from routers.sns_notifications import router as sns_router

from routers.dashboard_stubs_api import router as dashboard_stubs_router

from routers.bank_connect_api import router as bank_connect_router

from routers.admin_management import router as admin_management_router

from routers.admin_full_api import router as admin_full_api_router

from routers.admin_advanced_operations import router as admin_advanced_router

from routers.uploads import uploads_router

from routers.international import international_router

from routers.mobile_deposits import deposits_router as mobile_deposits_router_new

from config import settings

import auth_utils
from auth_utils import get_password_hash
from fastapi.responses import JSONResponse

from deps import get_current_user, get_current_admin_user, SessionDep

from rbac import require_permission

from schemas import UserCreate, FundUserRequest, Deposit as PydanticDeposit, Transaction, TransactionCreate, PasswordResetRequest, UserProfileUpdateRequest, AccountStatusToggleRequest, AdminAccessToggleRequest, TransactionCreateRequest

from models import User, Deposit as DBDeposit

from admin_service import admin_service

import crud

import models



log = logging.getLogger(__name__)



# SSH Tunnel Management

ssh_tunnel = None

db_tables_created = False  # Track if database tables have been initialized

scheduler = None  # Global scheduler instance for token cleanup



def cleanup_scheduler():

    """Cleanup scheduler on exit"""

    global scheduler

    if scheduler and scheduler.running:

        try:

            scheduler.shutdown()

            log.info("Scheduler shutdown complete")

        except Exception as e:

            log.error(f"Error shutting down scheduler: {e}")



def initialize_ssh_tunnel():

    """SSH tunneling is deprecated in this deployment. Supabase is used as primary DB.



    This function intentionally does nothing and exists only for backward

    compatibility with older startup flows that expected an initializer.

    """

    return False



def cleanup_ssh_tunnel():

    """No-op cleanup for SSH tunnel; kept for compatibility."""

    return None



# API Configuration - Generated dynamically based on environment

def generate_api_config(environment: str = None, api_url: str = None) -> dict:

    """

    Generate API configuration based on environment.



    Args:

        environment: "development", "staging", or "production"

        api_url: Optional override for API URL



    Returns:

        Configuration dict for frontend clients

    """

    env = environment or settings.ENVIRONMENT or "development"



    # Determine baseURL based on environment

    if env == "production":

        base_url = api_url or settings.API_URL or "https://api.example.com"

    elif env == "staging":

        base_url = api_url or settings.API_URL or "https://staging-api.example.com"

    else:  # development

        base_url = "http://localhost:8000"



    return {

        "baseURL": base_url,

        "timeout": 30000,

        "headers": {

            "Content-Type": "application/json"

        },

        "retries": 2,

        "backoffDelay": 1000,

        "environment": env

    }



# Generate initial API config

API_CONFIG = generate_api_config()



async def create_db_and_tables():

    """Creates all database tables defined in models.py."""

    global db_tables_created



    if db_tables_created:

        return  # Already created, skip



    try:

        print("  Connecting to database for table creation...")

        async with engine.begin() as conn:

            print("  Running metadata.create_all()...")

            await conn.run_sync(Base.metadata.create_all)

        db_tables_created = True

        print("  Tables created successfully")

    except Exception as e:

        print(f"  Error creating tables: {type(e).__name__}: {e}")

        raise



async def auto_migrate_columns():

    """

    Idempotently adds any missing columns to existing tables across PostgreSQL and SQLite.

    Handles the case where a table was created from an old stub model

    and metadata.create_all() will not add new columns to existing tables.

    Safe to call on every startup.

    """

    MIGRATIONS = {

        "users": [

            ("full_name",           "VARCHAR(255)"),

            ("account_number",      "VARCHAR(100)"),

            ("account_type",        "VARCHAR(50) DEFAULT 'Checking'"),

            ("is_active",           "BOOLEAN DEFAULT TRUE"),

            ("is_verified",         "BOOLEAN DEFAULT FALSE"),

            ("is_admin",            "BOOLEAN DEFAULT FALSE"),

            ("admin_role",          "VARCHAR(50) DEFAULT 'STANDARD'"),

            ("kyc_status",          "VARCHAR(50) DEFAULT 'not_started'"),

            ("address",             "VARCHAR(255)"),

            ("region",              "VARCHAR(100)"),

            ("routing_number",      "VARCHAR(100)"),

            ("mfa_secret",          "VARCHAR(255)"),

            ("mfa_enabled",         "BOOLEAN DEFAULT FALSE"),

            ("mfa_backup_codes",    "TEXT"),

            ("mfa_enabled_at",      "TIMESTAMP WITH TIME ZONE"),

            ("is_suspended",        "BOOLEAN DEFAULT FALSE"),

            ("is_frozen",           "BOOLEAN DEFAULT FALSE"),

            ("custom_permissions",  "TEXT"),

            ("created_at",          "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"),

            ("updated_at",          "TIMESTAMP WITH TIME ZONE"),

        ],

        "accounts": [

            ("account_number",      "VARCHAR(100)"),

            ("account_type",        "VARCHAR(50) DEFAULT 'savings'"),

            ("balance",             "NUMERIC(15, 2) DEFAULT 0.0"),

            ("currency",            "VARCHAR(10) DEFAULT 'USD'"),

            ("owner_id",            "INTEGER"),

            ("region_id",           "INTEGER"),

            ("status",              "VARCHAR(50) DEFAULT 'active'"),

            ("kyc_level",           "VARCHAR(50) DEFAULT 'basic'"),

            ("is_admin_account",    "BOOLEAN DEFAULT FALSE"),

            ("is_system_account",   "BOOLEAN DEFAULT FALSE"),

            ("created_at",          "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"),

            ("updated_at",          "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"),

        ],

        "transactions": [

            ("user_id",             "INTEGER"),

            ("account_id",          "INTEGER"),

            ("recipient_user_id",   "INTEGER"),

            ("amount",              "NUMERIC(15, 2) DEFAULT 0.0"),

            ("transaction_type",    "VARCHAR(50) DEFAULT 'transfer'"),

            ("direction",           "VARCHAR(20)"),

            ("status",              "VARCHAR(50) DEFAULT 'pending'"),

            ("description",         "VARCHAR(255)"),

            ("reference_number",    "VARCHAR(100)"),

            ("kyc_status_at_time",  "VARCHAR(50)"),

            ("created_at",          "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"),

            ("updated_at",          "TIMESTAMP WITH TIME ZONE"),

        ],

        "kyc_info": [

            ("email",               "VARCHAR(255)"),

            ("document_type",       "VARCHAR(100)"),

            ("document_number",     "VARCHAR(100)"),

            ("status",              "VARCHAR(50) DEFAULT 'pending'"),

            ("submitted_at",        "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"),

            ("approved_at",         "TIMESTAMP WITH TIME ZONE"),

            ("id_front_uploaded",   "BOOLEAN DEFAULT FALSE"),

            ("id_back_uploaded",    "BOOLEAN DEFAULT FALSE"),

            ("proof_of_address_uploaded", "BOOLEAN DEFAULT FALSE"),

        ],

        "webhooks": [

            ("user_id",         "INTEGER NOT NULL DEFAULT 0"),

            ("name",            "VARCHAR(255) NOT NULL DEFAULT ''"),

            ("url",             "VARCHAR(2048) NOT NULL DEFAULT ''"),

            ("events",          "TEXT NOT NULL DEFAULT '[]'"),

            ("active",          "BOOLEAN NOT NULL DEFAULT TRUE"),

            ("secret_key",      "VARCHAR(255)"),

            ("retry_count",     "INTEGER DEFAULT 3"),

            ("timeout_seconds", "INTEGER DEFAULT 30"),

            ("created_at",      "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"),

            ("updated_at",      "TIMESTAMP WITH TIME ZONE"),

        ],

        "webhook_deliveries": [

            ("webhook_id",    "INTEGER NOT NULL DEFAULT 0"),

            ("event_type",    "VARCHAR(255) NOT NULL DEFAULT ''"),

            ("payload",       "TEXT"),

            ("status",        "VARCHAR(50) DEFAULT 'pending'"),

            ("http_status",   "INTEGER"),

            ("error_message", "TEXT"),

            ("attempt_count", "INTEGER DEFAULT 0"),

            ("last_attempt",  "TIMESTAMP WITH TIME ZONE"),

            ("next_retry",    "TIMESTAMP WITH TIME ZONE"),

            ("created_at",    "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"),

            ("updated_at",    "TIMESTAMP WITH TIME ZONE"),

        ],

        "support_tickets": [

            ("category",         "VARCHAR(64) DEFAULT 'general'"),

            ("transaction_ref",  "VARCHAR(100)"),

            ("contact_name",     "VARCHAR(150)"),

            ("contact_email",    "VARCHAR(255)"),

            ("contact_phone",    "VARCHAR(50)"),

            ("source",           "VARCHAR(32) DEFAULT 'portal'"),

            ("guest_token_hash", "VARCHAR(128)"),

            ("admin_response",   "TEXT"),

            ("assigned_to",      "INTEGER"),

            ("updated_at",       "TIMESTAMP WITH TIME ZONE"),

        ],

        "multi_currency_accounts": [

            ("account_id",           "INTEGER"),

            ("base_currency",        "VARCHAR(10) DEFAULT 'USD'"),

            ("secondary_currencies", "TEXT"),

            ("is_active",            "BOOLEAN DEFAULT TRUE"),

            ("created_by",           "INTEGER"),

            ("created_at",           "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"),

            ("updated_at",           "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"),

        ],

        "currency_sub_accounts": [

            ("account_id",           "INTEGER"),

            ("currency",             "VARCHAR(10) DEFAULT 'USD'"),

            ("balance",              "NUMERIC(15, 2) DEFAULT 0.0"),

            ("created_at",           "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"),

            ("updated_at",           "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"),

        ],

        "audit_logs": [

            ("admin_id",             "INTEGER"),

            ("user_id",              "INTEGER"),

            ("account_id",           "INTEGER"),

            ("action_type",          "VARCHAR(100)"),

            ("reason",               "TEXT"),

            ("details",              "TEXT"),

            ("status",               "VARCHAR(50) DEFAULT 'success'"),

            ("status_message",       "TEXT"),

            ("created_at",           "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"),

        ],

        "ledger": [

            ("user_id",              "INTEGER"),

            ("entry_type",           "VARCHAR(50)"),

            ("amount",               "NUMERIC(12, 2) DEFAULT 0.0"),

            ("transaction_id",       "INTEGER"),

            ("related_entry_id",     "INTEGER"),

            ("source_user_id",       "INTEGER"),

            ("destination_user_id",  "INTEGER"),

            ("description",          "TEXT"),

            ("reference_number",     "VARCHAR(100)"),

            ("status",               "VARCHAR(50) DEFAULT 'posted'"),

            ("posted_at",            "TIMESTAMP WITH TIME ZONE"),

            ("reversed_at",          "TIMESTAMP WITH TIME ZONE"),

        ],

        "currency_transfers": [

            ("from_account_id",      "INTEGER"),

            ("to_account_id",        "INTEGER"),

            ("from_currency",        "VARCHAR(10)"),

            ("to_currency",          "VARCHAR(10)"),

            ("from_amount",          "NUMERIC(15, 2) DEFAULT 0.0"),

            ("to_amount",            "NUMERIC(15, 2) DEFAULT 0.0"),

            ("exchange_rate",        "NUMERIC(18, 8) DEFAULT 1.0"),

            ("fx_fee",               "NUMERIC(15, 2) DEFAULT 0.0"),

            ("fee_type",             "VARCHAR(50)"),

            ("from_transaction_id",  "INTEGER"),

            ("to_transaction_id",    "INTEGER"),

            ("transfer_date",        "TIMESTAMP"),

        ],

        "notifications": [

            ("user_id",              "INTEGER"),

            ("title",                "VARCHAR(255)"),

            ("message",              "TEXT"),

            ("notification_type",    "VARCHAR(50)"),

            ("is_read",              "BOOLEAN DEFAULT FALSE"),

            ("created_at",           "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"),

        ],

        "cards": [

            ("user_id",              "INTEGER"),

            ("card_number",          "VARCHAR(64)"),

            ("card_type",            "VARCHAR(50) DEFAULT 'debit'"),

            ("card_holder_name",     "VARCHAR(255)"),

            ("expiry_date",          "VARCHAR(20)"),

            ("balance",              "NUMERIC(15, 2) DEFAULT 0.0"),

            ("credit_limit",         "NUMERIC(15, 2) DEFAULT 0.0"),

            ("transaction_limit",    "NUMERIC(15, 2) DEFAULT 0.0"),

            ("status",               "VARCHAR(50) DEFAULT 'active'"),

            ("created_at",           "TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP"),

        ],

    }

    try:

        is_postgres = "postgresql" in str(engine.url)

        async with engine.begin() as conn:

            for table, columns in MIGRATIONS.items():

                if is_postgres:

                    for col, col_def in columns:

                        try:

                            # Use a SAVEPOINT per statement so one failed ALTER never aborts subsequent Postgres migrations

                            async with conn.begin_nested():

                                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {col_def}"))

                            print(f"  [MIGRATE] Ensured {table}.{col}")

                        except Exception as e:

                            print(f"  [MIGRATE] Skip {table}.{col}: {e}")

                else:

                    try:

                        result = await conn.execute(text(f"PRAGMA table_info({table})"))

                        existing = {row[1] for row in result.fetchall()}

                    except Exception:

                        continue

                    for col, col_def in columns:

                        if col not in existing:

                            try:

                                sqlite_def = col_def.replace("TIMESTAMP WITH TIME ZONE", "DATETIME").replace("DEFAULT TRUE", "DEFAULT 1").replace("DEFAULT FALSE", "DEFAULT 0")

                                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {sqlite_def}"))

                                print(f"  [MIGRATE] Added {table}.{col}")

                            except Exception as e:

                                print(f"  [MIGRATE] Skip {table}.{col}: {e}")

            # Universal metadata column sync across ALL existing SQLAlchemy tables
            # Ensures no pre-existing Postgres/SQLite table crashes on newly added columns.
            try:
                from sqlalchemy import Boolean as SABool, Integer as SAInt, Numeric as SANum, Float as SAFloat, DateTime as SADT, Text as SAText, String as SAStr
                for tbl_name, tbl in Base.metadata.tables.items():
                    if tbl_name in MIGRATIONS:
                        continue
                    try:
                        if is_postgres:
                            col_res = await conn.execute(
                                text("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :t"),
                                {"t": tbl_name},
                            )
                        else:
                            col_res = await conn.execute(text(f"PRAGMA table_info({tbl_name})"))
                        existing_cols = {row[0] if is_postgres else row[1] for row in col_res.fetchall()}
                        if not existing_cols:
                            continue
                        for col in tbl.columns:
                            if col.name in existing_cols or col.primary_key:
                                continue
                            if isinstance(col.type, SABool):
                                col_sql = "BOOLEAN DEFAULT FALSE" if is_postgres else "BOOLEAN DEFAULT 0"
                            elif isinstance(col.type, SAInt):
                                col_sql = "INTEGER"
                            elif isinstance(col.type, SANum):
                                col_sql = "NUMERIC(15, 2) DEFAULT 0.0"
                            elif isinstance(col.type, SAFloat):
                                col_sql = "DOUBLE PRECISION DEFAULT 0.0" if is_postgres else "FLOAT DEFAULT 0.0"
                            elif isinstance(col.type, SADT):
                                col_sql = "TIMESTAMP WITH TIME ZONE" if is_postgres else "DATETIME"
                            elif isinstance(col.type, SAText):
                                col_sql = "TEXT"
                            elif isinstance(col.type, SAStr):
                                ln = getattr(col.type, "length", None) or 255
                                col_sql = f"VARCHAR({ln})"
                            else:
                                col_sql = "TEXT"
                            try:
                                if is_postgres:
                                    async with conn.begin_nested():
                                        await conn.execute(text(f'ALTER TABLE "{tbl_name}" ADD COLUMN IF NOT EXISTS "{col.name}" {col_sql}'))
                                else:
                                    await conn.execute(text(f'ALTER TABLE "{tbl_name}" ADD COLUMN "{col.name}" {col_sql}'))
                                print(f"  [MIGRATE] Synced {tbl_name}.{col.name}")
                            except Exception:
                                pass
                    except Exception:
                        pass
            except Exception as sync_err:
                print(f"  [MIGRATE] Metadata sync non-fatal: {sync_err}")

    except Exception as e:

        print(f"  [MIGRATE] Non-fatal: {e}")





async def test_db_connection():

    """Tests the database connection."""

    try:

        async with SessionLocal() as db:

            await db.execute(text("SELECT 1"))

            print("Database connection successful!")

            return True

    except Exception as e:

        print(f"Database connection failed: {e}")

        return False



async def create_admin_user():

    """

    Ensures the default SUPER_ADMIN user exists with proper role and linked account.



    [WARN] CORE RULES:

    1. Default admin must have admin_role set to "SUPER_ADMIN"

    2. Admin user must have BOTH User ID and Account ID bound together

    3. Default admin must have is_admin=True

    """

    from sqlalchemy import select

    from models import Account

    import time



    async with SessionLocal() as db:

        result = await db.execute(select(User).filter(User.email == settings.ADMIN_EMAIL))

        admin_user = result.scalars().first()



        if not admin_user:

            # Create a new SUPER_ADMIN user with argon2 hashed password

            hashed_password = get_password_hash(settings.ADMIN_PASSWORD)

            new_admin = User(

                full_name="Super Admin",

                email=settings.ADMIN_EMAIL,

                hashed_password=hashed_password,

                is_admin=True,

                admin_role="SUPER_ADMIN",  # [OK] SET SUPER_ADMIN ROLE

                is_active=True,

                kyc_status='approved'  # Admin is pre-approved

            )

            db.add(new_admin)

            await db.flush()  # Get the admin ID



            # Create admin's primary account (REQUIRED - no admin without account)

            admin_account_number = f"ADMIN{new_admin.id}_{int(time.time() * 1000000) % 1000000}"

            from datetime import datetime

            admin_account = Account(

                owner_id=new_admin.id,

                account_number=admin_account_number,

                account_type='admin',

                balance=0.0,

                currency='USD',

                created_at=datetime.utcnow(),

                updated_at=datetime.utcnow(),

                is_admin_account=True  # Mark as admin account

            )

            db.add(admin_account)

            new_admin.account_number = admin_account_number



            await db.commit()

            print(f"[OK] SUPER_ADMIN user created: {settings.ADMIN_EMAIL}")

            print(f"   Role: SUPER_ADMIN (All access)")



        else:

            # Ensure admin has proper role and account

            if admin_user.admin_role != "SUPER_ADMIN":

                admin_user.admin_role = "SUPER_ADMIN"  # [OK] UPGRADE TO SUPER_ADMIN IF NOT



            if not admin_user.is_admin:

                admin_user.is_admin = True



            # Check if admin has account - if not, create one

            account_check = await db.execute(

                select(Account).filter(Account.owner_id == admin_user.id)

            )

            if not account_check.scalars().first():

                import time

                from datetime import datetime

                admin_account_number = f"ADMIN{admin_user.id}_{int(time.time() * 1000000) % 1000000}"

                admin_account = Account(

                    owner_id=admin_user.id,

                    account_number=admin_account_number,

                    account_type='admin',

                    balance=0.0,

                    currency='USD',

                    created_at=datetime.utcnow(),

                    updated_at=datetime.utcnow(),

                    is_admin_account=True

                )

                db.add(admin_account)

                admin_user.account_number = admin_account_number



            await db.commit()

            print(f"[OK] SUPER_ADMIN verified: {settings.ADMIN_EMAIL}")





async def create_default_admin_roles():
    """
    Creates optional non-production role accounts when DEV_ADMIN_ROLE_PASSWORD is explicitly configured.
    Strictly disabled in production so no default demo admin credentials ever exist live.
    """
    import os
    if (settings.ENVIRONMENT or "development").lower() == "production":
        print("[OK] Default demo admin role seeding is disabled in production")
        return

    role_base_password = os.environ.get("DEV_ADMIN_ROLE_PASSWORD", "").strip()
    if not role_base_password:
        print("[OK] Skipping default role seeding (DEV_ADMIN_ROLE_PASSWORD not set)")
        return

    from sqlalchemy import select
    from models import Account
    import time
    from datetime import datetime

    DEFAULT_ROLES = {
        "ADMIN": {
            "email": "admin@finanza.com",
            "password": os.environ.get("DEV_ADMIN_PASSWORD", role_base_password),
            "name": "Admin Officer",
            "permissions": "18 permissions (users, transactions, KYC, deposits, etc.)",
        },
        "TREASURY": {
            "email": "treasury@finanza.com",
            "password": os.environ.get("DEV_TREASURY_PASSWORD", role_base_password),
            "name": "Treasury Officer",
            "permissions": "Payment settlement, deposits, ledger adjustments",
        },
        "COMPLIANCE": {
            "email": "compliance@finanza.com",
            "password": os.environ.get("DEV_COMPLIANCE_PASSWORD", role_base_password),
            "name": "Compliance Officer",
            "permissions": "KYC review, audit view",
        },
        "SUPPORT": {
            "email": "support@finanza.com",
            "password": os.environ.get("DEV_SUPPORT_PASSWORD", role_base_password),
            "name": "Support Agent",
            "permissions": "User view, support tickets",
        },
    }

    async with SessionLocal() as db:
        for role, config in DEFAULT_ROLES.items():
            result = await db.execute(select(User).filter(User.email == config["email"]))
            user = result.scalars().first()
            if not user:
                hashed_password = get_password_hash(config["password"])
                new_user = User(
                    full_name=config["name"],
                    email=config["email"],
                    hashed_password=hashed_password,
                    is_admin=True,
                    admin_role=role,
                    is_active=True,
                    is_verified=True,
                    kyc_status="approved",
                )
                db.add(new_user)
                await db.flush()
                account_number = f"{role.upper()}{new_user.id}_{int(time.time() * 1000000) % 1000000}"
                admin_account = Account(
                    owner_id=new_user.id,
                    account_number=account_number,
                    account_type="admin",
                    balance=0.0,
                    currency="USD",
                    created_at=datetime.utcnow(),
                    updated_at=datetime.utcnow(),
                    is_admin_account=True,
                )
                db.add(admin_account)
                new_user.account_number = account_number
                await db.commit()
                print(f"[OK] {role} account created: {config['email']}")
            else:
                if user.admin_role != role:
                    user.admin_role = role
                    await db.commit()



async def create_system_reserve_account():

    """

    Creates a system reserve account for treasury/funding operations.



    [WARN] SYSTEM ACCOUNT - Core Financial Component



    System User Details:

    - ID: 1 (reserved)

    - Name: System Reserve / Treasury

    - Email: sysreserve@finanza.com

    - Password: <configured via env or generated>

    - Role: admin / system

    - Status: Active

    - KYC: approved



    System Reserve Account Details:

    - Account Number: SYS-RESERVE-0001

    - Account Type: treasury

    - Owner: System User (User ID = 1)

    - Balance: $10,000,000 (seed amount for testing/live ops)

    - Currency: USD

    - Status: Active

    - KYC Level: full

    - Is Admin Account: True



    Purpose: Single source for all admin credit operations

    """

    from sqlalchemy import select

    from models import Account, Ledger

    from decimal import Decimal



    async with SessionLocal() as db:

        try:

            # Step 1: Create or verify system user (ID = 1)

            result = await db.execute(select(User).filter((User.email == settings.SYSTEM_RESERVE_EMAIL) | (User.id == 1)))

            system_user = result.scalars().first()



            if not system_user:

                # Create the system user with exact specifications

                system_user = User(

                    id=1,  # Explicitly set ID to 1 (reserved)

                    full_name="System Reserve / Treasury",

                    email=settings.SYSTEM_RESERVE_EMAIL,

                    hashed_password=get_password_hash(settings.SYSTEM_RESERVE_PASSWORD or __import__("secrets").token_urlsafe(32)),

                    is_active=True,

                    is_admin=True,

                    is_verified=True,

                    kyc_status='approved'  # System is pre-approved

                )

                db.add(system_user)

                await db.flush()

                print("[OK] System User (ID=1) created successfully")

                print(f"   -> Name: {system_user.full_name}")

                print(f"   -> Email: {system_user.email}")

                print(f"   -> Role: admin/system")

            else:

                print("[OK] System User (ID=1) already exists")



            # Step 2: Create or verify system reserve account

            result = await db.execute(

                select(Account).filter(Account.account_number == "SYS-RESERVE-0001")

            )

            reserve_account = result.scalars().first()



            SEED_BALANCE = 10_000_000.0  # $10M seed for testing/demo



            if not reserve_account:

                # Create the system reserve account with exact specifications

                from datetime import datetime

                reserve_account = Account(

                    owner_id=system_user.id,  # Owned by system user

                    account_number="SYS-RESERVE-0001",

                    account_type="treasury",  # Exact type from spec

                    balance=SEED_BALANCE,  # $10M seed amount

                    currency="USD",

                    status="active",

                    kyc_level="full",  # Full KYC as per spec

                    is_admin_account=True,

                    created_at=datetime.utcnow(),

                    updated_at=datetime.utcnow()

                )

                db.add(reserve_account)

                await db.flush()



                # Step 3: Create initial transaction and ledger entry for seed balance

                # This represents the initial funding of the reserve account

                from models import Transaction



                seed_transaction = Transaction(

                    user_id=system_user.id,  # System user

                    account_id=reserve_account.id,

                    amount=SEED_BALANCE,

                    transaction_type="system_seed",

                    direction="credit",

                    status="completed",

                    description="System Reserve Account initialization seed"

                )

                db.add(seed_transaction)

                await db.flush()  # Get transaction.id



                seed_ledger = Ledger(

                    user_id=system_user.id,  # System user

                    entry_type="credit",  # Money coming into the system

                    amount=Decimal(str(SEED_BALANCE)),

                    transaction_id=seed_transaction.id,  # Link to seed transaction

                    description="System Reserve Account initialization seed",

                    status="posted"

                )

                db.add(seed_ledger)



                await db.commit()

                print("[OK] System Reserve Account (SYS-RESERVE-0001) created successfully")

                print(f"   -> Account Number: SYS-RESERVE-0001")

                print(f"   -> Owner: System User (ID=1)")

                print(f"   -> Account Type: treasury")

                print(f"   -> Balance: ${SEED_BALANCE:,.2f}")

                print(f"   -> KYC Level: full")

                print(f"   -> Status: Active and ready for use")

            else:

                print("[OK] System Reserve Account (SYS-RESERVE-0001) already exists")

                print(f"   -> Current Balance: ${reserve_account.balance:,.2f}")



        except Exception as e:

            print(f"[WARN]  Error creating system reserve account: {e}")

            await db.rollback()

            raise





# ============================================================================

# WEBSOCKET CONNECTION MANAGER FOR FRAUD ALERTS

# ============================================================================

class ConnectionManager:

    """

    Manages WebSocket connections for real-time fraud alerts.



    Tracks connected clients and broadcasts fraud alerts to all connected admins.

    Automatically removes disconnected clients.

    """



    def __init__(self):

        self.active_connections: List[WebSocket] = []



    async def connect(self, websocket: WebSocket):

        """Accept and register a new WebSocket connection"""

        await websocket.accept()

        self.active_connections.append(websocket)

        print(f"[OK] WebSocket client connected. Total connections: {len(self.active_connections)}")



    def disconnect(self, websocket: WebSocket):

        """Remove a disconnected WebSocket connection"""

        self.active_connections.remove(websocket)

        print(f"[FAIL] WebSocket client disconnected. Total connections: {len(self.active_connections)}")



    async def broadcast(self, alert: dict):

        """

        Broadcast a fraud alert to all connected clients.



        Args:

            alert (dict): Alert message with keys:

                - type: 'fraud_alert' (required)

                - transaction_id: Transaction ID (required)

                - threat_type: Type of threat detected (required)

                - risk_score: Risk score 0-100 (required)

                - description: Optional alert description

        """

        disconnected = []



        for connection in self.active_connections:

            try:

                await connection.send_json(alert)

            except Exception as e:

                # Connection failed, mark for removal

                print(f"[WARN]  Failed to broadcast alert to client: {e}")

                disconnected.append(connection)



        # Remove failed connections

        for connection in disconnected:

            self.disconnect(connection)





# Global connection manager instance

fraud_alert_manager = ConnectionManager()





_is_production = (settings.ENVIRONMENT or "development").lower() == "production"
app = FastAPI(
    title="Finanza Bank API",
    docs_url=None if _is_production else "/docs",
    redoc_url=None if _is_production else "/redoc",
    openapi_url=None if _is_production else "/openapi.json",
)



def get_allowed_origins() -> list:

    """

    Get allowed CORS origins based on environment.



    Development: Always allows localhost

    Staging/Production: Uses API_URL and FRONTEND_URL from settings

    """

    origins = [

        "http://localhost:8000",    # Local development - FastAPI

        "http://127.0.0.1:8000",    # Local development - FastAPI

        "http://localhost:3000",    # Local development - frontend

        "http://127.0.0.1:3000",    # Local development - frontend alternative

    ]



    env = settings.ENVIRONMENT or "development"



    # Add EC2/staging origins

    if env in ["staging", "production"] and settings.API_URL:

        origins.append(settings.API_URL)



    if env in ["staging", "production"] and settings.FRONTEND_URL:

        origins.append(settings.FRONTEND_URL)



    return list(set(origins))  # Remove duplicates



from fastapi.middleware.gzip import GZipMiddleware

app.add_middleware(
    GZipMiddleware,
    minimum_size=500,
)

app.add_middleware(

    CORSMiddleware,

    allow_origins=get_allowed_origins(),

    allow_credentials=True,

    allow_methods=["*"],

    allow_headers=["*"],

)

@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    """Attach standard HTTP security headers, cache static assets, and record live telemetry."""
    import time as _t
    _req_t0 = _t.perf_counter()
    if request.method == "HEAD":
        request.scope["method"] = "GET"
        response = await call_next(request)
        response.body = b""
        if hasattr(response, "body_iterator"):
            async def _empty_iter():
                if False:
                    yield b""
            response.body_iterator = _empty_iter()
    else:
        response = await call_next(request)

    try:
        from routers.monitoring_api import record_request_sample
        record_request_sample((_t.perf_counter() - _req_t0) * 1000.0, response.status_code)
    except Exception:
        pass

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=(self)")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com https://code.jquery.com; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com https://cdnjs.cloudflare.com https://cdn.jsdelivr.net data:; "
        "img-src 'self' data: blob: https:; "
        "connect-src 'self' https: wss: ws:; "
        "frame-src 'self' https://www.youtube.com https://youtu.be; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none';"
    )
    if (settings.ENVIRONMENT or "development").lower() == "production":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

    # Cache immutable static assets so browsers don't re-fetch them on every navigation
    _path = request.url.path or ""
    if request.method == "GET" and response.status_code == 200 and _path.startswith(("/static/", "/admin_static/", "/css/", "/js/", "/img/", "/lib/")):
        response.headers.setdefault("Cache-Control", "public, max-age=86400")
    return response


@app.middleware("http")
async def csrf_protection_middleware(request: Request, call_next):
    """
    Enforce Origin / Sec-Fetch-Site and Double-Submit CSRF validation for
    cookie-authenticated state-changing requests (when Bearer token is absent).
    """
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        path = request.url.path or ""
        auth_hdr = request.headers.get("authorization", "")
        has_bearer = auth_hdr.lower().startswith("bearer ") and bool(auth_hdr[7:].strip())
        has_session_cookie = bool(request.cookies.get("access_token") or request.cookies.get("token"))

        csrf_exempt = (
            path in ("/health", "/logout", "/user/logout")
            or path.startswith(("/webhooks/", "/auth/", "/api/v1/forms/"))
            or path in (
                "/api/v1/support/public",
                "/api/v1/settlement/webhook",
                "/api/v1/settlement/ach",
                "/api/v1/auth/login",
                "/api/v1/auth/mfa-verify",
                "/api/v1/auth/register",
                "/api/v1/auth/signup",
                "/api/v1/auth/forgot-password",
                "/api/v1/auth/reset-password",
                "/api/v1/auth/verify-email",
                "/api/v1/auth/resend-verification-code",
                "/api/v1/auth/biometric/login/options",
                "/api/v1/auth/biometric/login/verify",
                "/api/v1/auth/logout",
                "/api/v1/audit/login",
                "/api/v1/audit/page-access",
            )
        )

        if has_session_cookie and not has_bearer and not csrf_exempt:
            sec_fetch_site = (request.headers.get("sec-fetch-site") or "").lower()
            origin = (request.headers.get("origin") or "").rstrip("/")
            req_origin = f"{request.url.scheme}://{request.url.netloc}".rstrip("/")
            allowed = {o.rstrip("/") for o in get_allowed_origins()} | {req_origin}
            if sec_fetch_site == "cross-site" or (origin and origin not in allowed):
                from fastapi.responses import JSONResponse
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Cross-site request blocked (CSRF protection)"},
                    headers={"X-CSRF-Token-Invalid": "true"},
                )

            csrf_cookie = request.cookies.get("csrf_token")
            if csrf_cookie:
                import secrets as _secrets
                csrf_header = request.headers.get("x-csrf-token") or ""
                if not csrf_header or not _secrets.compare_digest(csrf_cookie, csrf_header):
                    from fastapi.responses import JSONResponse
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Invalid or missing CSRF token"},
                        headers={"X-CSRF-Token-Invalid": "true"},
                    )

    return await call_next(request)



@app.middleware("http")
async def maintenance_mode_middleware(request: Request, call_next):
    """Enforce Admin Settings maintenance_mode for non-admin user traffic."""
    path = request.url.path or ""
    exempt_prefixes = (
        "/user/admin", "/api/admin", "/api/v1/admin", "/api/v1/config",
        "/auth", "/api/v1/auth", "/signin", "/logout", "/user/logout",
        "/health", "/static", "/css", "/js", "/img", "/lib", "/admin_static",
        "/favicon.ico", "/manifest.json", "/sw.js",
    )
    if not any(path.startswith(p) for p in exempt_prefixes):
        try:
            from admin_settings_service import AdminSettingsService
            if AdminSettingsService._settings_cache.get("maintenance_mode", False):
                msg = AdminSettingsService._settings_cache.get(
                    "maintenance_message",
                    "Finanza is currently undergoing scheduled maintenance. Please check back shortly.",
                )
                if path.startswith("/api/"):
                    return JSONResponse(
                        status_code=503,
                        content={"success": False, "detail": msg, "maintenance_mode": True},
                    )
                from fastapi.responses import HTMLResponse
                return HTMLResponse(
                    status_code=503,
                    content=f"<!DOCTYPE html><html><head><title>Scheduled Maintenance - Finanza</title></head>"
                            f"<body style='font-family:sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;background:#f5f7fa;margin:0;'>"
                            f"<div style='background:#fff;padding:2.5rem;border-radius:10px;box-shadow:0 4px 16px rgba(0,0,0,0.08);max-width:480px;text-align:center;'>"
                            f"<h2 style='color:#4f46e5;margin-top:0;'>Scheduled Maintenance</h2>"
                            f"<p style='color:#374151;'>{msg}</p>"
                            f"</div></body></html>",
                )
        except Exception:
            pass
    return await call_next(request)


@app.middleware("http")

async def rate_limit_middleware(request: Request, call_next):

    """

    Rate limiting middleware for API endpoints.

    Applies per-user and per-IP rate limits based on endpoint.

    """

    try:

        # Get rate limiter

        rate_limiter = get_rate_limiter()



        # Rate-limit /api/ and /auth/ endpoints
        endpoint = request.url.path
        if not (endpoint.startswith("/api/") or endpoint.startswith("/auth/")):
            return await call_next(request)

        from security_validators import extract_client_ip
        from auth_utils import decode_access_token_full
        from config import settings

        client_ip = extract_client_ip(request)
        is_sensitive_auth = any(
            seg in endpoint
            for seg in (
                "/login", "/register", "/verify-email", "/resend-verification-code",
                "/forgot-password", "/reset-password", "/check-email",
                "/biometric/login", "/mfa-verify", "/auth/token", "/auth/register",
            )
        )

        identifier = client_ip
        identifier_type = "ip"
        if not is_sensitive_auth:
            auth_header = request.headers.get("Authorization", "")
            if auth_header.startswith("Bearer "):
                raw_tok = auth_header[7:].strip()
                decoded = decode_access_token_full(raw_tok)
                if decoded and decoded.get("sub"):
                    identifier = decoded["sub"]
                    identifier_type = "user"

        if "/admin" in endpoint:
            per_minute = settings.RATE_LIMIT_ADMIN_ENDPOINTS_PER_MIN
            per_hour = settings.RATE_LIMIT_ADMIN_ENDPOINTS_PER_HOUR
        elif is_sensitive_auth:
            per_minute = settings.RATE_LIMIT_AUTH_PER_MIN
            per_hour = settings.RATE_LIMIT_AUTH_PER_HOUR
        else:
            per_minute = settings.RATE_LIMIT_API_ENDPOINTS_PER_MIN
            per_hour = settings.RATE_LIMIT_API_ENDPOINTS_PER_HOUR



        # Check rate limit

        is_allowed, info = await rate_limiter.is_allowed(

            identifier,

            identifier_type=identifier_type,

            endpoint=endpoint,

            requests_per_minute=per_minute,

            requests_per_hour=per_hour

        )



        if not is_allowed:
            retry_after = str((info or {}).get("retry_after_seconds", 60))
            return JSONResponse(
                status_code=429,
                headers={
                    "Retry-After": retry_after,
                    "X-RateLimit-Limit": str(per_minute),
                    "X-RateLimit-Remaining": "0",
                },
                content={
                    "success": False,
                    "error": "Rate limit exceeded",
                    "details": info,
                },
            )

    except Exception as e:

        # Don't block requests if rate limiting check itself fails

        log.warning(f"Rate limiting error: {e}")

        per_minute = None

        info = None

    response = await call_next(request)

    if per_minute is not None and isinstance(info, dict):
        remaining = info.get("requests_remaining", max(0, per_minute - info.get("requests_used", 0)))
        response.headers["X-RateLimit-Limit"] = str(per_minute)
        response.headers["X-RateLimit-Remaining"] = str(max(0, int(remaining)))

    return response



@app.middleware("http")

async def ensure_db_tables(request: Request, call_next):

    """Ensure database tables are created on first request."""

    global db_tables_created



    # Only create tables on actual API requests (not static files)

    if not db_tables_created and request.url.path.startswith(("/api", "/auth", "/user")):

        try:

            await create_db_and_tables()

            await auto_migrate_columns()

        except Exception as e:

            print(f"Error initializing database tables: {e}")

            # Continue anyway, endpoint will handle database errors



    response = await call_next(request)

    return response





@app.middleware("http")

async def user_jail_middleware(request: Request, call_next):

    """

    This middleware enforces that authenticated users can only access routes

    under /user/ or exempt paths.

    """

    # Paths that do not require this check

    # Add explicit signin/signup/forgot-password/reset-password paths (and .html variants) so public auth pages aren't redirected

    exempt_paths = [

        "/api", "/auth", "/css", "/js", "/lib", "/img", "/static", "/admin_static",

        "/docs", "/openapi.json", "/signin", "/signup", "/forgot-password", "/reset-password",

        "/signin.html", "/signup.html", "/logout", "/verify-email", "/mfa-verify",

        "/terms", "/privacy", "/contact", "/webhooks", "/cards", "/health", "/manifest.json", "/sw.js"

    ]

    is_exempt = any(request.url.path.startswith(p) for p in exempt_paths)



    try:

        if not is_exempt and not request.url.path.startswith("/user"):

            user = await get_current_user_from_cookie(request)

            if user:

                # Redirect authenticated users on public landing pages to their dashboard

                dashboard_url = "/user/admin/dashboard" if (user.email == settings.ADMIN_EMAIL or user.is_admin) else "/user/dashboard"

                return RedirectResponse(url=dashboard_url)

    except Exception as e:

        # Log middleware errors but don't crash

        print(f"Middleware error: {e}")



    response = await call_next(request)

    return response





async def startup_event():

    try:

        # Initialize SSH tunnel if configured

        print("[*] Initializing application...")

        initialize_ssh_tunnel()



        # Create database tables during startup

        print("[*] Connecting to database for table creation...")

        await create_db_and_tables()



        # Apply incremental column migrations for tables that existed before model updates

        print("[*] Applying column migrations...")

        await auto_migrate_columns()





        # Test database connection

        print("[*] Testing database connection...")

        await test_db_connection()



        # ISSUE #3 FIX: Create admin user and system reserve account

        print("[*] Creating System Reserve Account...")
        await create_system_reserve_account()

        print("[*] Setting up admin and system accounts...")
        await create_admin_user()

        print("[*] Creating default admin role accounts...")
        await create_default_admin_roles()



        print("[*] Verifying startup balances...")

        try:

            from app.startup_helpers import startup_verification

            async with SessionLocal() as db:

                verification = await startup_verification(db)

                if verification.get("reconciliation", {}).get("invalid", 0):

                    log.warning("Startup reconciliation found %s inconsistent account(s)", verification["reconciliation"].get("invalid", 0))

                else:

                    log.info("Startup reconciliation passed")

        except Exception as startup_error:

            log.warning(f"Startup verification failed: {startup_error}")



        # Initialize token cleanup scheduler

        print("[*] Initializing token cleanup scheduler...")

        global scheduler

        try:

            scheduler = AsyncIOScheduler()

            TokenCleanupService.register_cleanup_scheduler(scheduler, interval_minutes=60)



            # ==================== REAL-TIME SERVICES INITIALIZATION ====================



            # Initialize Price Feed Service for forex and crypto updates

            print("[*] Initializing price feed service...")

            from services.price_feed_service import get_price_feed_service



            price_feed = await get_price_feed_service(settings.REDIS_URL)



            # Register forex rate synchronization (every 45 minutes)

            if settings.FIXER_IO_API_KEY:

                print("[*] Registering Forex feed task (every 45 minutes)...")

                scheduler.add_job(

                    price_feed.sync_forex_rates,

                    'interval',

                    minutes=45,

                    args=[settings.FIXER_IO_API_KEY],

                    id='forex_sync_task',

                    replace_existing=True

                )

                print("[OK] Forex sync scheduled")



                # Also refresh ExchangeRateService DB cache every 4 hours

                from currency_exchange_service import ExchangeRateService



                async def _refresh_exchange_rates():

                    """Wrapper that opens its own DB session for the scheduler."""

                    try:

                        async with SessionLocal() as db:

                            result = await ExchangeRateService.refresh_all_rates(db)

                            log.info(

                                "[scheduler] ExchangeRateService.refresh_all_rates() "

                                "refreshed %d pair(s): %s",

                                len(result), list(result.keys()),

                            )

                    except Exception as _exc:

                        log.error(

                            "[scheduler] refresh_all_rates failed: %s", _exc

                        )



                scheduler.add_job(

                    _refresh_exchange_rates,

                    'interval',

                    hours=4,

                    id='exchange_rate_refresh_task',

                    replace_existing=True,

                )

                print("[OK] ExchangeRateService refresh scheduled (every 4 hours)")

            else:

                print("[WARN] FIXER_IO_API_KEY not configured - forex rates will not sync")



            # Register cryptocurrency WebSocket feed (continuous background task)

            print("[*] Registering Crypto WebSocket feed (continuous)...")

            scheduler.add_job(

                price_feed.connect_crypto_feed,

                'interval',

                seconds=60,  # Refresh live crypto prices every 60 seconds

                id='crypto_websocket_task',

                replace_existing=True

            )

            print("[OK] Crypto feed registered")



            # Register automated scheduled bill payments & recurring transfers worker (every 5 minutes)

            from routers.bill_pay_api import execute_due_scheduled_payments



            async def _run_scheduled_payments_worker():

                try:

                    async with SessionLocal() as db:

                        res = await execute_due_scheduled_payments(db)

                        if res.get("processed_count", 0) > 0 or res.get("failed_count", 0) > 0:

                            log.info("[scheduler] Processed due scheduled payments: %s", res)

                except Exception as _sched_err:

                    log.error("[scheduler] Scheduled payments worker error: %s", _sched_err)



            scheduler.add_job(

                _run_scheduled_payments_worker,

                'interval',

                minutes=5,

                id='scheduled_bill_payments_worker',

                replace_existing=True

            )

            print("[OK] Scheduled Bill Payments & Recurring Transfers worker registered (every 5m)")



            # Start scheduler (only in standalone ASGI servers, NOT inside WSGI worker threads)

            import os

            is_wsgi_env = bool(

                os.environ.get("PYTHONANYWHERE_DOMAIN") or

                os.environ.get("PYTHONANYWHERE_SITE") or

                os.environ.get("DISABLE_BACKGROUND_SCHEDULER") == "true"

            )

            if not is_wsgi_env:

                scheduler.start()

                atexit.register(cleanup_scheduler)

                print("[OK] Scheduler started with all background tasks")

            else:

                print("[OK] Background scheduler bypassed in WSGI environment to prevent request deadlocks")

        except Exception as scheduler_error:

            log.warning(f"[WARN] Background services failed to start: {scheduler_error}")

            log.warning("       Token cleanup and realtime services may not be available")



        print("[OK] Application ready")



    except Exception as e:

        print(f"[WARN] Startup issue: {e}")

        print("[WARN] Application will continue in limited mode")



async def shutdown_event():

    """Cleanup on application shutdown"""

    try:

        # Stop price feed service (closes Redis connection)

        from services.price_feed_service import price_feed_service

        if price_feed_service:

            await price_feed_service.disconnect()



        cleanup_scheduler()

        cleanup_ssh_tunnel()

        print("[OK] Application shutdown complete")

    except Exception as e:

        log.error(f"Error during shutdown: {e}")



from contextlib import asynccontextmanager



@asynccontextmanager

async def lifespan(app: FastAPI):

    await startup_event()

    yield

    await shutdown_event()



app.router.lifespan_context = lifespan


from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import JSONResponse
from urllib.parse import quote as _url_quote


@app.exception_handler(StarletteHTTPException)
@app.exception_handler(HTTPException)
async def custom_http_exception_handler(request: Request, exc: HTTPException):
    """
    Ensure app users never see raw JSON {"detail": "Could not validate credentials"}.
    Any browser/page navigation request (or /user/*, /admin/* route) that fails with 401
    or invalid credentials automatically clears stale auth cookies and redirects to /signin.
    """
    path = request.url.path or ""
    accept = (request.headers.get("accept") or "").lower()
    sec_fetch_mode = (request.headers.get("sec-fetch-mode") or "").lower()
    detail_str = str(getattr(exc, "detail", ""))

    is_factor_401 = exc.status_code == 401 and (
        path.startswith(("/api/v1/auth/step-up", "/api/v1/auth/transfer-pin", "/api/v1/auth/biometric", "/api/v1/auth/mfa"))
        or (
            any(k in detail_str.lower() for k in ("transfer pin", "authenticator code", "step-up", "biometric", "backup code", "current password"))
            and not any(k in detail_str.lower() for k in ("could not validate credentials", "not authenticated", "inactive user"))
        )
    )

    is_auth_error = (
        (exc.status_code == 401 and not is_factor_401)
        or "Could not validate credentials" in detail_str
        or "Not authenticated" in detail_str
        or "Inactive user" in detail_str
    )

    is_api_call = (
        path.startswith("/api/")
        or path.startswith("/auth/")
        or path.startswith("/webhooks/")
        or path == "/user/admin/user-info"
    )

    is_page_navigation = (
        not is_api_call
        and (
            request.method == "GET"
            or "text/html" in accept
            or sec_fetch_mode == "navigate"
            or path.startswith("/user")
            or path.startswith("/admin")
            or path.startswith("/private")
        )
    )

    if is_auth_error and is_page_navigation:
        signin_url = "/signin?session_expired=true&logged_out=1"
        if path.startswith("/user/"):
            signin_url += f"&next={_url_quote(path)}"
        resp = RedirectResponse(url=signin_url, status_code=302)
        resp.delete_cookie("access_token", path="/")
        resp.delete_cookie("token", path="/")
        return resp

    headers = dict(getattr(exc, "headers", None) or {})
    if is_auth_error:
        headers["X-Auth-Redirect"] = "/signin?session_expired=true&logged_out=1"

    # Provide a clean HTML error page with sign-in / dashboard actions when a browser directly
    # navigates to a protected admin/user page and receives 403 Forbidden (instead of raw JSON).
    if exc.status_code == 403 and is_page_navigation and ("text/html" in accept or sec_fetch_mode == "navigate"):
        from fastapi.responses import HTMLResponse
        import html as _html
        safe_detail = _html.escape(detail_str or "Access denied for this account or role.")
        next_param = f"&next={_url_quote(path)}" if path.startswith("/user/") else ""
        signin_link = f"/signin?logged_out=1{next_param}"
        html_body = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Access Restricted | Finanza Bank</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #f3f6f9; color: #1e293b; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 24px; }}
    .card {{ background: #fff; border-radius: 14px; box-shadow: 0 12px 32px rgba(15,23,42,.08); max-width: 480px; width: 100%; padding: 32px; text-align: center; }}
    .badge {{ display: inline-block; padding: 6px 12px; border-radius: 999px; background: #fef2f2; color: #b91c1c; font-weight: 600; font-size: 13px; margin-bottom: 12px; }}
    h1 {{ font-size: 22px; margin: 0 0 10px; }}
    p {{ color: #475569; font-size: 15px; line-height: 1.5; margin: 0 0 24px; }}
    .actions {{ display: flex; gap: 12px; justify-content: center; flex-wrap: wrap; }}
    a {{ text-decoration: none; padding: 10px 18px; border-radius: 8px; font-weight: 600; font-size: 14px; }}
    .primary {{ background: #2563eb; color: #fff; }}
    .secondary {{ background: #e2e8f0; color: #1e293b; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">403 &bull; Access Restricted</div>
    <h1>Administrator Permission Required</h1>
    <p>{safe_detail}</p>
    <div class="actions">
      <a class="primary" href="{signin_link}">Sign In with Admin Account</a>
      <a class="secondary" href="/user/dashboard">Go to Dashboard</a>
    </div>
  </div>
</body>
</html>"""
        return HTMLResponse(content=html_body, status_code=403, headers=headers)

    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=headers,
    )


# --- Static Files & Routers ---



# User-facing static assets (CSS, JS, Lib, Img)

app.mount("/css", StaticFiles(directory="static/css"), name="css")

app.mount("/js", StaticFiles(directory="static/js"), name="js")

app.mount("/lib", StaticFiles(directory="static/lib"), name="lib")

app.mount("/img", StaticFiles(directory="static/img"), name="img")

# Admin static assets (for aws-config.js and other admin-specific files)

app.mount("/admin_static", StaticFiles(directory="admin_static"), name="admin_static")

# Also mount the full `static` directory at `/static` to support templates
# that reference `/static/...` paths, with DB + SVG fallback for ephemeral profile pics.

_DEFAULT_PROFILE_AVATAR_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">'
    '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0%" stop-color="#3b82f6"/><stop offset="100%" stop-color="#6366f1"/>'
    '</linearGradient></defs>'
    '<rect width="128" height="128" rx="64" fill="url(#g)"/>'
    '<circle cx="64" cy="48" r="22" fill="#ffffff" fill-opacity="0.92"/>'
    '<path d="M24 112c6-22 22-34 40-34s34 12 40 34" fill="#ffffff" fill-opacity="0.92"/>'
    '</svg>'
).encode("utf-8")


class ResilientStaticFiles(StaticFiles):
    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            rel_path = self.get_path(scope).replace("\\", "/").lstrip("/")
            if rel_path.startswith("uploads/profile_pics/"):
                filename = Path(rel_path).name
                disk_file = Path(self.directory) / "uploads" / "profile_pics" / filename
                if filename and not disk_file.is_file():
                    from fastapi.responses import Response
                    import base64 as _b64
                    import json as _json
                    from models import UserSettings as _US
                    try:
                        async with SessionLocal() as _db:
                            res = await _db.execute(
                                select(_US).where(_US.preferences.contains(filename)).limit(1)
                            )
                            row = res.scalar_one_or_none()
                            if row and row.preferences:
                                prefs = _json.loads(row.preferences)
                                b64_val = prefs.get("profile_picture_data") if isinstance(prefs, dict) else None
                                mime = (prefs.get("profile_picture_mime") or "image/webp") if isinstance(prefs, dict) else "image/webp"
                                if b64_val:
                                    raw = _b64.b64decode(b64_val.split(",", 1)[-1])
                                    resp = Response(
                                        content=raw,
                                        status_code=200,
                                        media_type=mime,
                                        headers={"Cache-Control": "public, max-age=3600"},
                                    )
                                    await resp(scope, receive, send)
                                    return
                    except Exception:
                        pass
                    resp = Response(
                        content=_DEFAULT_PROFILE_AVATAR_SVG,
                        status_code=200,
                        media_type="image/svg+xml",
                        headers={"Cache-Control": "public, max-age=300"},
                    )
                    await resp(scope, receive, send)
                    return
        await super().__call__(scope, receive, send)


app.mount("/static", ResilientStaticFiles(directory="static"), name="static")



# Include API routers

app.include_router(auth_router, prefix="/auth")

app.include_router(auth_v1_router)  # Auth v1 API (already has /api/v1/auth prefix)

app.include_router(system_status_router)  # System status API (already has /api/v1/system prefix)

app.include_router(audit_v1_router)  # Audit v1 API (already has /api/v1/audit prefix)

app.include_router(private_router) # Handles authenticated UI routes under /user/* and /user/admin/*

app.include_router(users_router)

if admin_router:

    app.include_router(admin_router)

app.include_router(api_users_router)  # /api/user/* endpoints

# Mount product routers under /api/v1 to serve JSON for user pages

app.include_router(kyc_router)

app.include_router(cards_router)

app.include_router(deposits_router)

app.include_router(loans_router)

app.include_router(investments_router)

app.include_router(payments_router)

# Account router (uploads, profile updates)

app.include_router(account_router)

# Feature routers

app.include_router(financial_planning_router)

app.include_router(insurance_router)

app.include_router(notifications_router)

app.include_router(settings_router)

app.include_router(support_router)

app.include_router(projects_router)

app.include_router(transfers_router)  # Transfers and bill pay

app.include_router(security_router)  # Security endpoints

# Fund management router

app.include_router(fund_router)

# Fund operations API v1 (with rate limiting and WebSocket support)

app.include_router(fund_v1_router)

# Admin user data retrieval router

app.include_router(admin_users_router)

# Admin transactions metrics, disputes, returns

app.include_router(admin_transactions_router)

# Admin intervention tools (balance adjustment, holds, sessions, KYC docs)

app.include_router(intervention_router)

# Admin settings and configuration API v1

app.include_router(admin_v1_router)

# Admin reporting and business intelligence API v1

app.include_router(reporting_v1_router)

# Email service router

app.include_router(emails_router)

# SNS notification router

app.include_router(sns_router)

# NOTE: dashboard_stubs_router is mounted at the end of main.py (after all primary routers) so fallback stubs never shadow real endpoints.

# Bank network connection API (inter-bank onboarding)

app.include_router(bank_connect_router)

# Admin management endpoints (holds, frozen accounts, credit scores, devices)

app.include_router(admin_management_router)

# Comprehensive admin API (analytics, fraud, KYC, ledger export)

app.include_router(admin_full_api_router)

# Advanced admin operations (MFA, bulk ops, admin management, audit logging)

app.include_router(admin_advanced_router)

# Realtime WebSocket router

app.include_router(realtime_router)

# Real-Time Webhook Receiver - Landing spot for all real-time data

try:

    from routers.realtime_webhooks_receiver import router as realtime_webhooks_router

    app.include_router(realtime_webhooks_router)

    log.info("[OK] Real-Time Webhook Receiver registered - Ready to receive payments, KYC, email events")

except Exception as e:

    log.warning(f"Real-Time Webhook Receiver not available: {e}")



# PHASE 1: NEW PAYMENT, CREDIT, COMPLIANCE ROUTERS - COMPLIANCE DISABLED (Priority 3 used instead)

try:

    # NOTE: imported as payments_api_router to avoid conflict with root-level payments_router (line 835)

    from routers.payments_api import router as payments_api_router

    from routers.credit_api import router as credit_router

    from routers.sandbox_payments import router as sandbox_payments_router

    from routers.loan_origination_api import router as loan_origination_router

    from routers.investment_portfolio_api import router as investment_portfolio_router

    from routers.card_processing_api import router as card_processing_router

    app.include_router(payments_api_router)  # ACH/Wire/RTP/FedNow payment rails

    app.include_router(credit_router)

    if (settings.ENVIRONMENT or "development").lower() != "production":
        app.include_router(sandbox_payments_router)

    app.include_router(loan_origination_router)

    app.include_router(investment_portfolio_router)

    app.include_router(card_processing_router)

    log.info("Phase 1 Payment and Credit routers registered (Compliance uses Priority 3)")

except Exception as e:

    log.warning(f"Phase 1 routers not available: {e}")



# PHASE 2B: ACCOUNT MANAGEMENT, LENDING, RETURNS, HMDA ROUTERS

try:

    from routers.accounts_api import router as accounts_router

    from routers.lending_api import router as lending_router

    from routers.returns_api import router as returns_router

    from routers.hmda_api import router as hmda_router



    app.include_router(accounts_router)  # Prefix defined in router as /api/v1/accounts

    app.include_router(lending_router)  # Prefix defined in router as /api/v1/loans

    app.include_router(returns_router)  # Prefix defined in router as /api/v1/returns

    app.include_router(hmda_router)  # Prefix defined in router as /api/v1/hmda

    log.info("Phase 2B Account Management, Lending, Returns, and HMDA routers registered")

except ImportError as e:

    log.warning(f"Phase 2B routers not available: {e}")



# PRIORITY 3 API: NEW SCHEDULED TRANSFERS, WEBHOOKS, MOBILE DEPOSITS, COMPLIANCE

try:

    from routers.scheduled_transfers_api_new import router as scheduled_transfers_priority3_router

    from routers.webhooks_priority3_api import router as webhooks_priority3_router


    from routers.compliance_priority3_api import router as compliance_priority3_router



    log.info(f"About to register scheduled transfers router with {len(scheduled_transfers_priority3_router.routes)} routes")

    app.include_router(scheduled_transfers_priority3_router)

    log.info(f"About to register webhooks router with {len(webhooks_priority3_router.routes)} routes")

    app.include_router(webhooks_priority3_router)



    log.info(f"About to register compliance router with {len(compliance_priority3_router.routes)} routes")

    app.include_router(compliance_priority3_router)

    log.info("[OK] Priority 3 APIs registered: Scheduled Transfers, Webhooks, Mobile Deposits, Compliance")

except Exception as e:

    log.warning(f"Priority 3 APIs not available: {e}")

    import traceback

    log.warning(traceback.format_exc())



# PHASE 3A: SCHEDULED TRANSFERS, BILL PAY, MOBILE DEPOSIT ROUTERS (Legacy) - DISABLED (Priority 3 versions used instead)

try:

    # Legacy routers disabled - Priority 3 versions (scheduled_transfers_api_new, mobile_deposit_admin_api) are used instead

    pass

    log.info("Phase 3A legacy routers disabled (Priority 3 versions active)")

except Exception as e:

    log.warning(f"Phase 3A routers not available: {e}")



# PHASE 3B: GEOGRAPHIC EXPANSION & MULTI-CURRENCY ROUTERS

try:

    from routers.geo_routes_api import router as geo_router

    from routers.currency_routes_api import router as currency_router



    app.include_router(geo_router)  # Prefix defined in router as /api/v1

    app.include_router(currency_router)  # Prefix defined in router as /api/v1

    log.info("Phase 3B Geographic Expansion and Currency Exchange routers registered")

except (ImportError, ModuleNotFoundError) as e:

    log.warning(f"Phase 3B routers not available: {e}")

except Exception as e:

    log.warning(f"Phase 3B routers not available (optional dependency): {e}")



# PHASE 3C: PERFORMANCE OPTIMIZATION & REAL-TIME ROUTERS

try:

    from routers.monitoring_api import router as monitoring_router

    from routers.realtime_api import router as realtime_update_router

    from routers.optimization_api import router as optimization_router



    app.include_router(monitoring_router)  # Prefix defined in router as /api/v1/monitoring

    app.include_router(realtime_update_router)  # Prefix defined in router as /api/v1/realtime

    app.include_router(optimization_router)  # Prefix defined in router as /api/v1/optimization

    log.info("Phase 3C Performance Optimization and Real-Time routers registered")

except ImportError as e:

    log.warning(f"Phase 3C routers not available: {e}")



# PHASE 4: ENTERPRISE FEATURES - FRAUD DETECTION, BLOCKCHAIN, REPORTING, TREASURY, SETTLEMENT

# PHASE 4A: Core Enterprise Features (Fraud, Blockchain, Reporting, Treasury, Settlement)

try:

    from routers.fraud_detection_api import router as fraud_detection_router

    from routers.blockchain_api import router as blockchain_router

    from routers.reporting_api import router as reporting_router

    from routers.treasury_api import router as treasury_router

    from routers.settlement_api import router as settlement_router



    app.include_router(fraud_detection_router)  # Prefix defined in router as /api/v1/fraud

    app.include_router(blockchain_router)  # Prefix defined in router as /api/v1/blockchain

    app.include_router(reporting_router)  # Prefix defined in router as /api/v1/reports

    app.include_router(treasury_router)  # Prefix defined in router as /api/v1/treasury

    app.include_router(settlement_router)  # Prefix defined in router as /api/v1/settlement

    log.info("[OK] Phase 4A routers registered (Fraud Detection, Blockchain, Reporting, Treasury, Settlement)")

except (ImportError, ModuleNotFoundError, AttributeError) as e:

    log.warning(f"[WARN]  Phase 4A routers not available: {e}")

except Exception as e:

    log.warning(f"[WARN]  Phase 4A routers not available (optional): {e}")



# PHASE 4B: Optional Enterprise Features (Bill Pay, Mobile Deposit)

try:

    from routers.bill_pay_api import router as bill_pay_router

    from routers.mobile_deposit_admin import router as mobile_deposit_router



    app.include_router(bill_pay_router)  # Prefix defined in router as /api/v1/bill-pay

    app.include_router(mobile_deposit_router)  # Prefix defined in router as /api/v1/mobile-deposit

    log.info("[OK] Phase 4B routers registered (Bill Pay, Mobile Deposit)")

except (ImportError, ModuleNotFoundError, AttributeError) as e:

    log.warning(f"[WARN]  Phase 4B routers not available (optional): {e}")

except Exception as e:

    log.warning(f"[WARN]  Phase 4B routers not available (optional): {e}")



# WAVE 3: FILE UPLOADS, INTERNATIONAL TRANSFERS, ENHANCED MOBILE DEPOSITS

try:

    app.include_router(uploads_router)  # /api/uploads/* endpoints

    app.include_router(international_router)  # /api/international/* endpoints

    app.include_router(mobile_deposits_router_new)  # /api/deposits/* endpoints (enhanced)

    log.info("[OK] Wave 3 routers registered (File Uploads, International Transfers, Mobile Deposits)")

except Exception as e:

    log.warning(f"[WARN]  Wave 3 routers not available: {e}")



# SUPPLEMENTAL ROUTERS: Alerts, Recipients

try:

    from routers.alerts import router as alerts_router

    from routers.recipients import router as recipients_router

    app.include_router(alerts_router)   # /api/v1/alerts

    app.include_router(recipients_router)  # /api/v1/recipients

    log.info("[OK] Supplemental routers registered (Alerts, Recipients)")

except Exception as e:

    log.warning(f"Supplemental routers not available: {e}")



# SUPPLEMENTAL ROUTERS: Admin Settings, Business Analysis, Forms, Mobile Deposit API

try:

    from routers.admin_settings_api import admin_settings_router, config_router

    app.include_router(admin_settings_router)  # /api/v1/admin/settings

    app.include_router(config_router)           # /api/v1/config (public config endpoint)

    log.info("[OK] Admin Settings API registered")

except Exception as e:

    log.warning(f"Admin Settings API not available: {e}")



try:

    from routers.business_analysis import router as business_analysis_router

    app.include_router(business_analysis_router)  # /api/user/analysis

    log.info("[OK] Business Analysis router registered")

except Exception as e:

    log.warning(f"Business Analysis router not available: {e}")



try:

    from routers.forms import forms_router

    app.include_router(forms_router)  # /api/v1/forms

    log.info("[OK] Forms router registered")

except Exception as e:

    log.warning(f"Forms router not available: {e}")



try:

    from routers.mobile_deposit_api import router as mobile_deposit_api_router

    app.include_router(mobile_deposit_api_router)  # /api/v1/mobile-deposit (user-facing)

    log.info("[OK] Mobile Deposit API (user-facing) registered")

except Exception as e:

    log.warning(f"Mobile Deposit API not available: {e}")



# Vendor Integration Hub API (admin credential management, connectivity tests)

try:

    from routers.vendor_integrations_api import router as vendor_integrations_router

    app.include_router(vendor_integrations_router)  # /api/v1/admin/integrations

    log.info("[OK] Vendor Integrations API registered - Admin Integration Hub ready")

except Exception as e:

    log.warning(f"Vendor Integrations API not available: {e}")



# NOTE: user_router is NOT registered here to avoid route conflicts with private_router.

# All /user/* routes are served by private_router which includes proper admin/user checks.

# user_pages.py is kept for reference but not registered.



# ── Health Check Endpoint (public, no auth required) ──────────────────────────

# Used by Docker HEALTHCHECK, nginx upstream checks, and load balancers

@app.get("/health", tags=["System"])

@app.post("/health", tags=["System"])

async def health_check():

    """Public health check endpoint. Returns DB connectivity and app status quickly."""

    try:

        async def _ping_db():
            async with SessionLocal() as db:
                await db.execute(text("SELECT 1"))

        await asyncio.wait_for(_ping_db(), timeout=3.0)

        return {

            "status": "healthy",

            "database": "connected",

            "environment": settings.ENVIRONMENT or "development",

            "timestamp": datetime.utcnow().isoformat() + "Z"

        }

    except Exception as e:

        return {

            "status": "degraded",

            "database": "unavailable",

            "error": str(e),

            "timestamp": datetime.utcnow().isoformat() + "Z"

        }


@app.get("/manifest.json", include_in_schema=False)
async def serve_pwa_manifest():
    """Serve Web App Manifest from root for full-scope PWA installation."""
    return FileResponse("static/manifest.json", media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
async def serve_pwa_service_worker():
    """Serve Service Worker from root with Service-Worker-Allowed: / header."""
    return FileResponse(
        "static/sw.js",
        media_type="application/javascript",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "no-cache, no-store, must-revalidate"
        }
    )


# --- Admin Data Endpoints (Python-only, no JSON) ---

@app.get("/api/admin/data/users")

async def fetch_admin_users(

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    _perm=Depends(require_permission("users:view")),

    skip: int = 0,

    limit: int = 100

):

    """Fetch all users for admin dashboard"""

    try:

        users = await admin_service.get_all_users(db, skip=skip, limit=limit)

        return {"success": True, "data": users}

    except Exception as e:

        log.error(f"Error fetching users: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.post("/kyc/submit")

async def legacy_kyc_submit_alias(

    request: Request,

    db: SessionDep,

    current_user: User = Depends(get_current_user),

):

    """Legacy root KYC submit alias delegating to unified KYC submission handler."""

    from routers.api_users import handle_unified_kyc_submission

    return await handle_unified_kyc_submission(request=request, db_session=db, current_user=current_user)





@app.get("/api/admin/kyc")

async def get_admin_kyc(

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    _perm=Depends(require_permission("kyc:review")),

    skip: int = 0,

    limit: int = 100

):

    """Get KYC submissions for admin dashboard with complete document information"""

    try:

        # Reconcile KYC status across User, KYCInfo, and KYCSubmission

        await admin_service.reconcile_kyc_records(db)

        info_rows = (await db.execute(select(models.KYCInfo))).scalars().all()

        existing_sub_uids = set((await db.execute(select(models.KYCSubmission.user_id))).scalars().all())

        backfilled = False

        for kinfo in info_rows:

            u_obj = await db.get(models.User, kinfo.user_id)

            u_kyc = (u_obj.kyc_status if u_obj and u_obj.kyc_status else "not_started").lower()

            if kinfo.user_id not in existing_sub_uids and (kinfo.kyc_submitted or kinfo.id_front_path or u_kyc in ("pending", "approved", "rejected")):

                if u_kyc == "not_started" and not kinfo.kyc_submitted and not kinfo.id_front_path:

                    continue

                db.add(models.KYCSubmission(

                    user_id=kinfo.user_id,

                    document_type=kinfo.document_type or "national_id",

                    document_file_path=kinfo.id_front_path or "/img/logo.png",

                    status=(u_kyc if u_kyc in ("pending", "approved", "rejected") else "pending"),

                    submitted_at=kinfo.submitted_at or datetime.utcnow(),

                ))

                existing_sub_uids.add(kinfo.user_id)

                backfilled = True



        pending_users = (await db.execute(select(models.User).where(models.User.kyc_status == "pending"))).scalars().all()

        for pu in pending_users:

            if pu.id not in existing_sub_uids:

                db.add(models.KYCSubmission(

                    user_id=pu.id,

                    document_type="passport",

                    document_file_path="/img/logo.png",

                    status="pending",

                    submitted_at=pu.created_at or datetime.utcnow(),

                ))

                existing_sub_uids.add(pu.id)

                backfilled = True



        if backfilled:

            await db.commit()



        result = await db.execute(

            select(models.KYCSubmission)

            .offset(skip)

            .limit(limit)

            .order_by(models.KYCSubmission.submitted_at.desc())

        )

        kyc_submissions = result.scalars().all()



        # Build complete response with user information

        kyc_list = []

        for kyc in kyc_submissions:

            # Get user details

            user_result = await db.execute(select(models.User).filter(models.User.id == kyc.user_id))

            user = user_result.scalar_one_or_none()



            kyc_info_res = await db.execute(select(models.KYCInfo).filter(models.KYCInfo.user_id == kyc.user_id))

            kyc_info = kyc_info_res.scalar_one_or_none()

            doc_num = kyc_info.document_number if kyc_info and kyc_info.document_number else f"DOC-{kyc.id:06d}"

            kyc_list.append({

                "id": kyc.id,

                "user_id": kyc.user_id,

                "user_email": user.email if user else "Unknown",

                "user_name": user.full_name if user else "Unknown",

                "user": {

                    "id": user.id if user else kyc.user_id,

                    "full_name": user.full_name if user else "Unknown",

                    "email": user.email if user else "Unknown",

                    "phone": getattr(user, "phone", None) or "N/A",

                    "address": getattr(user, "address", None) or getattr(user, "country", None) or "N/A",

                    "date_of_birth": str(kyc_info.date_of_birth.date()) if (kyc_info and kyc_info.date_of_birth) else "N/A"

                },

                "document_type": kyc.document_type,

                "document_number": doc_num,

                "document_file_path": kyc.document_file_path,

                "document_front_url": kyc.document_file_path or "",

                "document_back_url": (kyc_info.id_back_path if kyc_info else "") or "",

                "risk_score": 15,

                "status": kyc.status,

                "submitted_at": kyc.submitted_at,

                "reviewed_at": kyc.reviewed_at

            })



        return {

            "success": True,

            "data": kyc_list,

            "total": len(kyc_list)

        }

    except Exception as e:

        log.error(f"Error fetching KYC: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.get("/api/admin/deposits")

async def get_admin_deposits(

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    _perm=Depends(require_permission("deposits:view")),

    skip: int = 0,

    limit: int = 100

):

    """Get deposits for admin dashboard"""

    try:

        result = await db.execute(

            select(models.Deposit)

            .offset(skip)

            .limit(limit)

        )

        deposits = result.scalars().all()

        return {

            "success": True,

            "data": [

                {

                    "id": deposit.id,

                    "user_id": deposit.user_id,

                    "amount": float(deposit.amount),

                    "status": deposit.status,

                    "created_at": deposit.created_at

                }

                for deposit in deposits

            ]

        }

    except Exception as e:

        log.error(f"Error fetching deposits: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.post("/api/admin/transactions")

async def create_admin_transaction(

    request: TransactionCreateRequest,

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    _perm=Depends(require_permission("transactions:create"))

):

    """Create a transaction for a user (admin only)"""

    try:

        # Find user by email

        result = await db.execute(select(models.User).filter(models.User.email == request.user_email))

        user = result.scalar_one_or_none()



        if not user:

            return JSONResponse(status_code=404, content={"success": False, "error": "User not found"})
        # Get or create user account

        # PRINCIPLE: Money must never land without an account

        account_result = await db.execute(

            select(models.Account).filter(models.Account.owner_id == user.id)

        )

        account = account_result.scalars().first()



        if not account:

            # Create account if user doesn't have one

            account = models.Account(

                account_number=f"ACC-{user.id}-{int(__import__('time').time())}",

                balance=0.0,  # Start with 0 - will be calculated from transactions

                currency="USD",

                owner_id=user.id

            )

            db.add(account)

            await db.flush()



        # Create transaction - THIS IS THE SOURCE OF TRUTH FOR BALANCE

        transaction_data = TransactionCreate(

            transaction_type=request.transaction_type,

            amount=request.amount,

            description=request.description,

            status="completed",

            user_id=user.id,  # REQUIRED

            account_id=account.id  # REQUIRED

        )



        db_transaction = await crud.create_user_transaction(db, transaction_data, user.id, account.id)



        # IMPORTANT: Do NOT manually update account.balance

        # Balance is ALWAYS calculated from transactions via BalanceService



        await db.commit()

        await db.refresh(db_transaction)

        return {"success": True, "data": Transaction.model_validate(db_transaction)}

    except Exception as e:

        await db.rollback()

        log.error(f"Error creating transaction: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.get("/api/admin/data/transactions")

async def fetch_admin_transactions(

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    _perm=Depends(require_permission("transactions:view")),

    skip: int = 0,

    limit: int = 100,

    status: str = None

):

    """Fetch transactions for admin dashboard with optional status filtering"""

    try:

        status_filter = 'pending_or_blocked' if status == 'held' else status

        transactions = await admin_service.get_all_transactions(

            db,

            skip=skip,

            limit=limit,

            status_filter=status_filter

        )

        return {"success": True, "data": transactions}

    except Exception as e:

        log.error(f"Error fetching transactions: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.get("/api/admin/data/deposits")

async def fetch_admin_deposits_data(

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    _perm=Depends(require_permission("deposits:view")),

    skip: int = 0,

    limit: int = 100

):

    """Fetch deposits for admin dashboard (data endpoint)"""

    try:

        result = await db.execute(

            select(models.Deposit)

            .offset(skip)

            .limit(limit)

        )

        deposits = result.scalars().all()

        return {

            "success": True,

            "data": [

                {

                    "id": deposit.id,

                    "user_id": deposit.user_id,

                    "amount": float(deposit.amount),

                    "status": deposit.status,

                    "created_at": deposit.created_at

                }

                for deposit in deposits

            ]

        }

    except Exception as e:

        log.error(f"Error fetching deposits: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.get("/api/admin/data/investments")

async def fetch_admin_investments(

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    _perm=Depends(require_permission("investments:view")),

    skip: int = 0,

    limit: int = 100

):

    """Fetch all investments for admin dashboard"""

    try:

        result = await db.execute(

            select(models.Investment)

            .offset(skip)

            .limit(limit)

        )

        investments = result.scalars().all()

        return {"success": True, "data": investments}

    except Exception as e:

        log.error(f"Error fetching investments: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.get("/api/admin/data/cards")

async def fetch_admin_cards(

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    _perm=Depends(require_permission("cards:view")),

    skip: int = 0,

    limit: int = 100

):

    """Fetch all cards for admin dashboard"""

    try:

        result = await db.execute(

            select(models.Card)

            .offset(skip)

            .limit(limit)

        )

        cards = result.scalars().all()

        return {"success": True, "data": cards}

    except Exception as e:

        log.error(f"Error fetching cards: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.get("/api/admin/users/{user_id}/data")

async def fetch_user_all_data(

    user_id: int,

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user)

):

    """Fetch all financial data for a specific user (admin view)"""

    try:

        # Get user

        user_result = await db.execute(select(models.User).filter(models.User.id == user_id))

        user = user_result.scalar_one_or_none()



        if not user:

            return JSONResponse(status_code=404, content={"success": False, "error": "User not found"})
        # Get all user financial data

        deposits_result = await db.execute(

            select(models.Deposit).filter(models.Deposit.user_id == user_id)

        )

        loans_result = await db.execute(

            select(models.Loan).filter(models.Loan.user_id == user_id)

        )

        investments_result = await db.execute(

            select(models.Investment).filter(models.Investment.user_id == user_id)

        )

        cards_result = await db.execute(

            select(models.Card).filter(models.Card.user_id == user_id)

        )

        transactions_result = await db.execute(

            select(models.Transaction).filter(models.Transaction.user_id == user_id)

        )



        return {

            "success": True,

            "data": {

                "user": user,

                "deposits": deposits_result.scalars().all(),

                "loans": loans_result.scalars().all(),

                "investments": investments_result.scalars().all(),

                "cards": cards_result.scalars().all(),

                "transactions": transactions_result.scalars().all()

            }

        }

    except Exception as e:

        log.error(f"Error fetching user data: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.post("/api/admin/deposits/{deposit_id}/update")

async def admin_update_deposit(

    deposit_id: int,

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    _perm=Depends(require_permission("deposits:approve")),

    status: str = None,

    interest_rate: float = None,

    current_balance: float = None

):

    """Admin update deposit details"""

    try:

        result = await db.execute(select(models.Deposit).filter(models.Deposit.id == deposit_id))

        deposit = result.scalar_one_or_none()



        if not deposit:

            return JSONResponse(status_code=404, content={"success": False, "error": "Deposit not found"})
        if status:

            deposit.status = status

        if interest_rate is not None:

            deposit.interest_rate = interest_rate

        if current_balance is not None:

            deposit.current_balance = current_balance



        db.add(deposit)

        await db.commit()

        await db.refresh(deposit)



        return {"success": True, "data": deposit}

    except Exception as e:

        await db.rollback()

        log.error(f"Error updating deposit: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.post("/api/admin/investments/{investment_id}/update")

async def admin_update_investment(

    investment_id: int,

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    _perm=Depends(require_permission("investments:manage")),

    status: str = None,

    current_value: float = None,

    interest_earned: float = None,

    annual_return_rate: float = None

):

    """Admin update investment details"""

    try:

        result = await db.execute(select(models.Investment).filter(models.Investment.id == investment_id))

        investment = result.scalar_one_or_none()



        if not investment:

            return JSONResponse(status_code=404, content={"success": False, "error": "Investment not found"})
        if status:

            investment.status = status

        if current_value is not None:

            investment.current_value = current_value

        if interest_earned is not None:

            investment.interest_earned = interest_earned

        if annual_return_rate is not None:

            investment.annual_return_rate = annual_return_rate



        db.add(investment)

        await db.commit()

        await db.refresh(investment)



        return {"success": True, "data": investment}

    except Exception as e:

        await db.rollback()

        log.error(f"Error updating investment: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.get("/api/admin/data/kyc")

async def fetch_admin_kyc(

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    _perm=Depends(require_permission("kyc:review")),

    skip: int = 0,

    limit: int = 100

):

    """Fetch KYC submissions for admin dashboard"""

    try:

        result = await db.execute(

            select(models.KYCSubmission)

            .offset(skip)

            .limit(limit)

        )

        kyc_submissions = result.scalars().all()

        return {

            "success": True,

            "data": [

                {

                    "id": kyc.id,

                    "user_id": kyc.user_id,

                    "document_type": kyc.document_type,

                    "status": kyc.status,

                    "submitted_at": kyc.submitted_at,

                    "reviewed_at": kyc.reviewed_at

                }

                for kyc in kyc_submissions

            ]

        }

    except Exception as e:

        log.error(f"Error fetching KYC submissions: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.get("/api/admin/data/metrics")

async def fetch_admin_metrics(

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    _perm=Depends(require_permission("reporting:view"))

):

    """Fetch dashboard metrics"""

    try:

        metrics = await admin_service.get_dashboard_metrics(db)

        return {"success": True, "data": metrics}

    except Exception as e:

        log.error(f"Error fetching metrics: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.get("/api/admin/data/reports")

async def fetch_admin_reports(

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    _perm=Depends(require_permission("reporting:view"))

):

    """Fetch admin reports"""

    try:

        reports = await admin_service.get_admin_reports(db)

        return {"success": True, "data": reports}

    except Exception as e:

        log.error(f"Error generating reports: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.get("/api/admin/data/health")

async def fetch_system_health(

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    _perm=Depends(require_permission("audit:view"))

):

    """Get system health status"""

    try:

        health = await admin_service.get_system_health(db)

        return {"success": True, "data": health}

    except Exception as e:

        log.error(f"Error checking system health: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
# --- Comprehensive User Profile Management ---

@app.get("/api/admin/users/{user_id}/profile")

async def get_user_profile(

    user_id: int,

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user)

):

    """Get complete user profile for admin editing"""

    try:

        result = await db.execute(select(models.User).filter(models.User.id == user_id))

        user = result.scalar_one_or_none()



        if not user:

            return JSONResponse(status_code=404, content={"success": False, "error": "User not found"})
        return {

            "success": True,

            "data": {

                "id": user.id,

                "full_name": user.full_name,

                "email": user.email,

                "phone": getattr(user, "phone", None),

                "address": user.address,

                "region": user.region,

                "country": getattr(user, "country", None),

                "account_number": user.account_number,

                "account_type": user.account_type,

                "is_active": user.is_active,

                "is_admin": user.is_admin,

                "kyc_status": user.kyc_status,

                "kyc_verified": getattr(user, "kyc_verified", user.kyc_status == "approved"),

                "created_at": user.created_at,

                "updated_at": user.updated_at

            }

        }

    except Exception as e:

        log.error(f"Error fetching user profile: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})





@app.post("/api/admin/users/{user_id}/profile/update")

async def update_user_profile(

    user_id: int,

    request: UserProfileUpdateRequest,

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user)

):

    """Update user profile information"""

    try:

        result = await db.execute(select(models.User).filter(models.User.id == user_id))

        user = result.scalar_one_or_none()



        if not user:

            return JSONResponse(status_code=404, content={"success": False, "error": "User not found"})



        # Update fields that were provided

        if request.full_name is not None:

            user.full_name = request.full_name

        if request.email is not None:

            # Check if email is already in use

            email_check = await db.execute(

                select(models.User).filter(

                    models.User.email == request.email,

                    models.User.id != user_id

                )

            )

            if email_check.scalar_one_or_none():

                return JSONResponse(status_code=400, content={"success": False, "error": "Email already in use"})

            user.email = request.email

        if request.phone is not None and hasattr(user, "phone"):

            user.phone = request.phone

        if request.address is not None:

            user.address = request.address

        if request.region is not None:

            user.region = request.region

        if request.country is not None and hasattr(user, "country"):

            user.country = request.country

        if request.account_type is not None:

            user.account_type = request.account_type

        if request.account_number is not None:

            user.account_number = request.account_number

        if request.is_active is not None:

            user.is_active = request.is_active

        if request.is_admin is not None:

            user.is_admin = request.is_admin



        user.updated_at = datetime.utcnow()

        db.add(user)

        await db.commit()

        await db.refresh(user)



        return {

            "success": True,

            "data": {

                "id": user.id,

                "full_name": user.full_name,

                "email": user.email,

                "phone": user.phone,

                "address": user.address,

                "region": user.region,

                "country": user.country,

                "account_number": user.account_number,

                "account_type": user.account_type,

                "is_active": user.is_active,

                "is_admin": user.is_admin,

                "updated_at": user.updated_at

            }

        }

    except Exception as e:

        await db.rollback()

        log.error(f"Error updating user profile: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.post("/api/admin/users/{user_id}/password/reset")

async def admin_reset_user_password(

    user_id: int,

    request: PasswordResetRequest,

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user)

):

    """Admin reset user password"""

    try:

        if not request.new_password or len(request.new_password.strip()) == 0:

            return JSONResponse(status_code=400, content={"success": False, "error": "New password is required"})
        result = await db.execute(select(models.User).filter(models.User.id == user_id))

        user = result.scalar_one_or_none()



        if not user:

            return JSONResponse(status_code=404, content={"success": False, "error": "User not found"})
        # Hash and update password

        user.hashed_password = get_password_hash(request.new_password)

        user.updated_at = datetime.utcnow()



        db.add(user)

        await db.commit()

        await db.refresh(user)



        return {

            "success": True,

            "message": f"Password reset successfully for user {user.email}",

            "data": {

                "id": user.id,

                "email": user.email,

                "updated_at": user.updated_at

            }

        }

    except Exception as e:

        await db.rollback()

        log.error(f"Error resetting user password: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.post("/api/admin/users/{user_id}/account-status/toggle")

async def toggle_user_account_status(

    user_id: int,

    request: AccountStatusToggleRequest,

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user)

):

    """Toggle user account active/inactive status"""

    try:

        result = await db.execute(select(models.User).filter(models.User.id == user_id))

        user = result.scalar_one_or_none()



        if not user:

            return JSONResponse(status_code=404, content={"success": False, "error": "User not found"})
        # If is_active not provided, toggle current status

        if request.is_active is None:

            user.is_active = not user.is_active

        else:

            user.is_active = request.is_active



        user.updated_at = datetime.utcnow()

        db.add(user)

        await db.commit()

        await db.refresh(user)



        status_text = "activated" if user.is_active else "deactivated"

        return {

            "success": True,

            "message": f"User account {status_text} successfully",

            "data": {

                "id": user.id,

                "email": user.email,

                "is_active": user.is_active,

                "updated_at": user.updated_at

            }

        }

    except Exception as e:

        await db.rollback()

        log.error(f"Error toggling user status: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.post("/api/admin/users/{user_id}/admin-access/toggle")

async def toggle_user_admin_access(

    user_id: int,

    request: AdminAccessToggleRequest,

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user)

):

    """Grant or revoke admin access for a user"""

    try:

        result = await db.execute(select(models.User).filter(models.User.id == user_id))

        user = result.scalar_one_or_none()



        if not user:

            return JSONResponse(status_code=404, content={"success": False, "error": "User not found"})
        # Prevent removing admin access from the current admin

        if user.id == current_admin.id and request.is_admin == False:

            return JSONResponse(status_code=400, content={"success": False, "error": "Cannot revoke your own admin access"})
        # If is_admin not provided, toggle current status

        if request.is_admin is None:

            user.is_admin = not user.is_admin

        else:

            user.is_admin = request.is_admin



        user.updated_at = datetime.utcnow()

        db.add(user)

        await db.commit()

        await db.refresh(user)



        access_text = "granted" if user.is_admin else "revoked"

        return {

            "success": True,

            "message": f"Admin access {access_text} for {user.email}",

            "data": {

                "id": user.id,

                "email": user.email,

                "is_admin": user.is_admin,

                "updated_at": user.updated_at

            }

        }

    except Exception as e:

        await db.rollback()

        log.error(f"Error toggling admin access: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})





@app.get("/api/v1/admin/bulk/{op_type}/preview")
async def preview_bulk_admin_operation(
    op_type: str,
    db: SessionDep,
    current_admin: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("users:bulk_actions")),
    kyc_threshold_hours: int = Query(0),
    inactive_days: int = Query(90),
    hold_hours: int = Query(0),
):
    """Preview affected record counts for bulk operations."""
    from sqlalchemy import func
    count = 0
    if op_type == "bulk_kyc_approve":
        count = await db.scalar(select(func.count(models.KYCSubmission.id)).where(models.KYCSubmission.status == "pending")) or 0
        if count == 0:
            count = await db.scalar(select(func.count(models.User.id)).where(models.User.kyc_status == "pending")) or 0
    elif op_type == "bulk_suspend_inactive":
        count = await db.scalar(select(func.count(models.User.id)).where(models.User.is_admin == False, models.User.is_suspended == False, models.User.kyc_status != "approved")) or 0
    elif op_type == "release_held_transactions":
        flagged_sub = select(models.FlaggedTransaction.transaction_id).where(models.FlaggedTransaction.status == "pending")
        count = await db.scalar(
            select(func.count(models.Transaction.id)).where(
                models.Transaction.status.in_(["pending", "blocked"]),
                ~models.Transaction.transaction_type.in_(["external_deposit", "mobile_deposit"]),
                ~models.Transaction.id.in_(flagged_sub),
            )
        ) or 0
    elif op_type == "reconcile_unsettled_deposits":
        from services.settlement_helper import count_unsettled_external_deposits
        count = await count_unsettled_external_deposits(db)
    elif op_type == "purge_failed_transactions":
        count = await db.scalar(select(func.count(models.Transaction.id)).where(models.Transaction.status.in_(["failed", "cancelled"]))) or 0
    return {"success": True, "operation": op_type, "affected_count": count, "processed": count}


@app.post("/api/v1/admin/bulk/{op_type}")
async def execute_bulk_admin_operation(
    op_type: str,
    request: Request,
    db: SessionDep,
    current_admin: User = Depends(get_current_admin_user),
    _perm=Depends(require_permission("users:bulk_actions")),
    payload: Optional[dict] = Body(default=None),
):
    """Execute batch administrative operations with RBAC, step-up check, and immutable archival."""
    if getattr(current_admin, "mfa_enabled", False):
        import webauthn_service as _wa
        step_tok = request.headers.get("X-Step-Up-Token", "").strip()
        if not step_tok or not _wa.consume_step_up_token(step_tok, current_admin.id):
            raise HTTPException(status_code=403, detail="Step-up verification required for bulk admin actions.")

    affected = 0
    if op_type == "bulk_kyc_approve":
        res = await db.execute(select(models.KYCSubmission).where(models.KYCSubmission.status == "pending"))
        subs = res.scalars().all()
        for s in subs:
            s.status = "approved"
            s.reviewed_at = datetime.now(timezone.utc)
            db.add(s)
            u = await db.get(models.User, s.user_id)
            if u:
                u.kyc_status = "approved"
                u.is_verified = True
                db.add(u)
            affected += 1
        if affected == 0:
            u_res = await db.execute(select(models.User).where(models.User.kyc_status == "pending"))
            for u in u_res.scalars().all():
                u.kyc_status = "approved"
                u.is_verified = True
                db.add(u)
                affected += 1
    elif op_type == "bulk_suspend_inactive":
        u_res = await db.execute(select(models.User).where(models.User.is_admin == False, models.User.is_suspended == False, models.User.kyc_status != "approved"))
        for u in u_res.scalars().all():
            u.is_suspended = True
            db.add(u)
            affected += 1
    elif op_type == "release_held_transactions":
        # Only release non-AML pending items and NEVER auto-clear unverified external gateway/check deposits
        from services.settlement_helper import settle_transaction_atomic
        flagged_ids_res = await db.execute(select(models.FlaggedTransaction.transaction_id).where(models.FlaggedTransaction.status == "pending"))
        flagged_ids = {row[0] for row in flagged_ids_res.all() if row[0] is not None}
        res = await db.execute(
            select(models.Transaction).where(
                models.Transaction.status == "pending",
                ~models.Transaction.transaction_type.in_(["external_deposit", "mobile_deposit"]),
            )
        )
        for t in res.scalars().all():
            if t.id in flagged_ids:
                continue
            outcome = await settle_transaction_atomic(db, t.id, decision="approve", admin_id=current_admin.id)
            if outcome.get("updated"):
                affected += 1
    elif op_type == "reconcile_unsettled_deposits":
        from services.settlement_helper import reconcile_unsettled_external_deposits
        target_uid = payload.get("user_id") if isinstance(payload, dict) else None
        rec = await reconcile_unsettled_external_deposits(
            db,
            admin_id=current_admin.id,
            user_id=int(target_uid) if target_uid is not None else None,
        )
        affected = int(rec.get("reconciled_count", 0))
    elif op_type == "purge_failed_transactions":
        # Archive failed/cancelled records without destroying financial ledger rows
        res = await db.execute(select(models.Transaction).where(models.Transaction.status.in_(["failed", "cancelled"])))
        for t in res.scalars().all():
            t.status = "archived"
            db.add(t)
            affected += 1
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported bulk operation: {op_type}")

    db.add(models.AuditLog(
        admin_id=current_admin.id,
        user_id=current_admin.id,
        action_type=f"BULK_{op_type.upper()}",
        details=f"Executed bulk operation '{op_type}' ({affected} records processed)"
    ))
    await db.commit()
    return {
        "success": True,
        "operation": op_type,
        "affected_count": affected,
        "processed": affected,
        "failed": 0,
        "message": f"Bulk operation '{op_type}' completed ({affected} records processed)"
    }





# --- Admin Loan Management Endpoints ---

def _calculate_monthly_payment(principal: float, annual_rate_pct: float, term_months: int) -> float:

    """Standard amortization PMT calculation."""

    p = float(principal or 0.0)

    n = max(int(term_months or 12), 1)

    r = (float(annual_rate_pct or 0.0) / 100.0) / 12.0

    if p <= 0:

        return 0.0

    if r <= 0:

        return round(p / n, 2)

    pmt = p * (r * ((1 + r) ** n)) / (((1 + r) ** n) - 1)

    return round(pmt, 2)





async def _ensure_loan_schedule(db: AsyncSession, loan: models.Loan) -> None:

    """Generate monthly LoanPaymentSchedule rows if none exist for the loan."""

    existing = await db.execute(

        select(func.count(models.LoanPaymentSchedule.id)).filter(models.LoanPaymentSchedule.loan_id == loan.id)

    )

    if (existing.scalar() or 0) > 0:

        return



    principal = float(loan.amount or 0.0)

    term_m = max(int(loan.term_months or 12), 1)

    rate_pct = float(loan.interest_rate or 5.5)

    monthly_rate = (rate_pct / 100.0) / 12.0

    pmt = float(loan.monthly_payment or 0.0) or _calculate_monthly_payment(principal, rate_pct, term_m)

    balance = principal

    base_date = loan.approved_at or datetime.now(timezone.utc)



    for m in range(1, term_m + 1):

        due_date = base_date + timedelta(days=30 * m)

        interest_part = round(balance * monthly_rate, 2) if monthly_rate > 0 else 0.0

        principal_part = round(pmt - interest_part, 2)

        if m == term_m or principal_part > balance:

            principal_part = round(balance, 2)

            sched_amt = round(principal_part + interest_part, 2)

        else:

            sched_amt = pmt

        balance = max(0.0, round(balance - principal_part, 2))

        db.add(models.LoanPaymentSchedule(

            loan_id=loan.id,

            scheduled_date=due_date,

            scheduled_amount=sched_amt,

            principal_amount=max(0.0, principal_part),

            interest_amount=max(0.0, interest_part),

            payment_status="pending",

            paid_amount=0.0,

        ))





async def _serialize_loan_with_user(db: AsyncSession, loan: models.Loan) -> dict:

    user_res = await db.execute(select(models.User).filter(models.User.id == loan.user_id))

    u = user_res.scalar_one_or_none()

    term_m = int(loan.term_months or 12)

    amt = float(loan.amount or 0.0)

    rate = float(loan.interest_rate or 5.5)

    pmt = float(loan.monthly_payment or 0.0) or _calculate_monthly_payment(amt, rate, term_m)

    rem = float(loan.remaining_balance) if loan.remaining_balance is not None else amt

    return {

        "id": loan.id,

        "user_id": loan.user_id,

        "owner_id": loan.user_id,

        "borrower_name": (u.full_name or u.email) if u else f"Borrower #{loan.user_id}",

        "borrower_email": u.email if u else "",

        "loan_type": loan.loan_type or "personal",

        "amount": amt,

        "remaining_balance": rem,

        "balance": rem,

        "monthly_payment": pmt,

        "paid_amount": float(loan.paid_amount or 0.0),

        "interest_rate": rate,

        "term_months": term_m,

        "duration_months": term_m,

        "purpose": loan.purpose or "Personal / General",

        "status": loan.status or "pending",

        "approved_at": loan.approved_at.isoformat() if loan.approved_at else None,

        "created_at": loan.created_at.isoformat() if loan.created_at else None,

    }





@app.get("/api/admin/data/loans/pending")

async def fetch_admin_pending_loans(db: SessionDep, current_admin: User = Depends(get_current_admin_user), skip: int = 0, limit: int = 100):

    """Fetch pending and approved (awaiting activation) loan applications for admin review"""

    try:

        result = await db.execute(

            select(models.Loan)

            .filter(models.Loan.status.in_(["pending", "approved"]))

            .order_by(models.Loan.created_at.desc())

            .offset(skip)

            .limit(limit)

        )

        loans = result.scalars().all()

        serialized = [await _serialize_loan_with_user(db, l) for l in loans]

        return {"success": True, "data": serialized, "total": len(serialized)}

    except Exception as e:

        log.error(f"Error fetching pending loans: {e}")

        raise HTTPException(status_code=500, detail=str(e))





@app.post("/api/admin/loans/{loan_id}/approve")

async def approve_loan_application(

    loan_id: int,

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    payload: Optional[dict] = Body(default=None),

    interest_rate: float = 0.0,

    monthly_payment: float = 0.0

):

    """Approve a pending loan application, generate amortization schedule, and set terms"""

    try:

        result = await db.execute(select(models.Loan).filter(models.Loan.id == loan_id).with_for_update())

        loan = result.scalar_one_or_none()



        if not loan:

            raise HTTPException(status_code=404, detail="Loan not found")



        if loan.status not in ("pending", "under_review"):

            raise HTTPException(status_code=400, detail=f"Loan status is {loan.status}, cannot approve")



        prev_status = loan.status

        if payload and isinstance(payload, dict):

            interest_rate = float(payload.get("interest_rate", interest_rate) or interest_rate or loan.interest_rate or 5.5)

            monthly_payment = float(payload.get("monthly_payment", monthly_payment) or monthly_payment or 0.0)



        term_m = max(int(loan.term_months or 12), 1)

        final_rate = float(interest_rate or loan.interest_rate or 5.5)

        final_pmt = float(monthly_payment) if monthly_payment > 0 else _calculate_monthly_payment(float(loan.amount or 0), final_rate, term_m)



        loan.status = "approved"

        loan.interest_rate = final_rate

        loan.term_months = term_m

        loan.monthly_payment = final_pmt

        if loan.remaining_balance is None or float(loan.remaining_balance or 0) <= 0:

            loan.remaining_balance = loan.amount

        loan.approved_at = datetime.now(timezone.utc)



        db.add(loan)

        await _ensure_loan_schedule(db, loan)



        db.add(models.LoanHistory(

            loan_id=loan.id,

            change_type="approved",

            amount=loan.amount,

            previous_status=prev_status,

            new_status="approved",

            notes=f"Approved by admin {current_admin.email} at {final_rate}% APR (${final_pmt:,.2f}/mo)",

        ))

        if loan.user_id:

            db.add(models.Notification(

                user_id=loan.user_id,

                title="Loan Application Approved",

                message=f"Your loan #{loan.id} for ${float(loan.amount or 0):,.2f} has been approved at {final_rate}% APR (${final_pmt:,.2f}/mo).",

                notification_type="loan",

                is_read=False,

            ))



        await db.commit()

        await db.refresh(loan)



        return {"success": True, "data": await _serialize_loan_with_user(db, loan)}

    except HTTPException:

        raise

    except Exception as e:

        await db.rollback()

        log.error(f"Error approving loan: {e}")

        raise HTTPException(status_code=500, detail=str(e))





@app.post("/api/admin/loans/{loan_id}/reject")

async def reject_loan_application(

    loan_id: int,

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user),

    payload: Optional[dict] = Body(default=None),

    reason: str = ""

):

    """Reject a pending loan application"""

    try:

        result = await db.execute(select(models.Loan).filter(models.Loan.id == loan_id))

        loan = result.scalar_one_or_none()



        if not loan:

            raise HTTPException(status_code=404, detail="Loan not found")



        if loan.status not in ("pending", "under_review", "approved"):

            raise HTTPException(status_code=400, detail=f"Loan status is {loan.status}, cannot reject")



        prev_status = loan.status

        if payload and isinstance(payload, dict):

            reason = payload.get("reason") or payload.get("rejection_reason") or reason



        loan.status = "rejected"

        loan.purpose = f"{loan.purpose or 'Loan application'} - Rejected: {reason}" if reason else loan.purpose



        db.add(loan)

        db.add(models.LoanHistory(

            loan_id=loan.id,

            change_type="rejected",

            amount=loan.amount,

            previous_status=prev_status,

            new_status="rejected",

            notes=f"Rejected by admin {current_admin.email}: {reason or 'Declined during underwriting'}",

        ))

        if loan.user_id:

            db.add(models.Notification(

                user_id=loan.user_id,

                title="Loan Application Decision",

                message=f"Your loan application #{loan.id} was not approved. Reason: {reason or 'Underwriting policy criteria'}.",

                notification_type="loan",

                is_read=False,

            ))



        await db.commit()

        await db.refresh(loan)



        return {"success": True, "data": await _serialize_loan_with_user(db, loan)}

    except HTTPException:

        raise

    except Exception as e:

        await db.rollback()

        log.error(f"Error rejecting loan: {e}")

        raise HTTPException(status_code=500, detail=str(e))





@app.post("/api/admin/loans/{loan_id}/activate")

async def activate_approved_loan(

    loan_id: int,

    db: SessionDep,

    current_admin: User = Depends(get_current_admin_user)

):

    """Activate an approved loan and disburse principal to the borrower's primary account"""

    try:

        result = await db.execute(select(models.Loan).filter(models.Loan.id == loan_id))

        loan = result.scalar_one_or_none()



        if not loan:

            raise HTTPException(status_code=404, detail="Loan not found")



        if loan.status not in ("approved", "pending"):

            raise HTTPException(status_code=400, detail=f"Loan must be approved or pending first, current status: {loan.status}")



        prev_status = loan.status

        loan.status = "active"

        if not loan.approved_at:

            loan.approved_at = datetime.now(timezone.utc)

        if loan.remaining_balance is None or float(loan.remaining_balance or 0) <= 0:

            loan.remaining_balance = loan.amount

        if not loan.monthly_payment or float(loan.monthly_payment or 0) <= 0:

            loan.monthly_payment = _calculate_monthly_payment(

                float(loan.amount or 0),

                float(loan.interest_rate or 5.5),

                int(loan.term_months or 12),

            )



        db.add(loan)

        await _ensure_loan_schedule(db, loan)



        disbursed_account_number = None
        existing_disb = await db.execute(
            select(models.Transaction.id).where(
                models.Transaction.user_id == loan.user_id,
                models.Transaction.transaction_type == "loan_disbursement",
                models.Transaction.reference_number.like(f"LOAN-DISB-{loan.id}-%"),
            )
        )
        already_disbursed = existing_disb.scalar_one_or_none() is not None

        if loan.user_id and float(loan.amount or 0) > 0 and not already_disbursed:

            from decimal import Decimal

            acct_res = await db.execute(

                select(models.Account)

                .filter(models.Account.owner_id == loan.user_id)

                .order_by(models.Account.id.asc())

                .with_for_update()

            )

            acct = acct_res.scalars().first()

            if acct:

                disb_amt = Decimal(str(round(float(loan.amount or 0), 2)))

                acct.balance = Decimal(str(round(float(acct.balance or 0) + float(disb_amt), 2)))

                disbursed_account_number = acct.account_number

                db.add(acct)

                tx = models.Transaction(

                    user_id=loan.user_id,

                    account_id=acct.id,

                    amount=disb_amt,

                    transaction_type="loan_disbursement",

                    direction="credit",

                    status="completed",

                    description=f"Loan #{loan.id} disbursement ({loan.loan_type or 'personal'})",

                    reference_number=f"LOAN-DISB-{loan.id}-{int(datetime.now(timezone.utc).timestamp())}",

                )

                db.add(tx)

                await db.flush()

                db.add(models.Ledger(

                    user_id=loan.user_id,

                    entry_type="credit",

                    amount=disb_amt,

                    transaction_id=tx.id,

                    source_user_id=1,

                    destination_user_id=loan.user_id,

                    description=f"Loan #{loan.id} disbursement ({loan.loan_type or 'personal'})",

                    reference_number=tx.reference_number,

                    status="posted",

                    posted_at=datetime.utcnow(),

                ))

            db.add(models.Notification(

                user_id=loan.user_id,

                title="Loan Activated & Funds Disbursed",

                message=f"Your loan #{loan.id} for ${float(loan.amount or 0):,.2f} is now active"

                        + (f" and disbursed to account {disbursed_account_number}." if disbursed_account_number else "."),

                notification_type="loan",

                is_read=False,

            ))



        db.add(models.LoanHistory(

            loan_id=loan.id,

            change_type="activated",

            amount=loan.amount,

            previous_status=prev_status,

            new_status="active",

            notes=f"Activated & disbursed by admin {current_admin.email}",

        ))



        await db.commit()

        await db.refresh(loan)



        return {

            "success": True,

            "disbursed_to_account": disbursed_account_number,

            "data": await _serialize_loan_with_user(db, loan),

        }

    except HTTPException:

        raise

    except Exception as e:

        await db.rollback()

        log.error(f"Error activating loan: {e}")

        raise HTTPException(status_code=500, detail=str(e))



# --- Public Facing HTML Routes ---

@app.get("/api/config")

async def get_api_config():

    """

    Serves the API configuration to clients.

    Dynamically sets baseURL based on environment and settings.



    Returns:

        Configuration object with:

        - baseURL: API endpoint URL

        - timeout: Request timeout in ms

        - environment: Current environment (development/staging/production)

        - headers: Default HTTP headers

    """

    return generate_api_config(settings.ENVIRONMENT, settings.API_URL)



@app.get("/dashboard")

async def legacy_dashboard_redirect(request: Request, db_session: SessionDep):

    """Redirect /dashboard to authenticated dashboard or /signin (never serve raw Jinja static/dashboard.html)."""

    try:

        token = request.cookies.get("access_token") or request.cookies.get("token")

        if token:

            email = auth_utils.decode_access_token(token)

            if email:

                result = await db_session.execute(select(User).filter(User.email == email))

                user = result.scalar_one_or_none()

                if user:

                    return RedirectResponse(

                        url="/user/admin/dashboard" if user.is_admin else "/user/dashboard",

                        status_code=status.HTTP_302_FOUND

                    )

    except Exception:

        pass

    return RedirectResponse(url="/signin", status_code=status.HTTP_302_FOUND)





@app.get("/dashboard/signup")

async def legacy_dashboard_signup_redirect():

    """Redirect legacy /dashboard/signup links on public pages to /signup."""

    return RedirectResponse(url="/signup", status_code=status.HTTP_302_FOUND)





@app.get("/signin")

async def signin_page(request: Request, db_session: SessionDep):

    """Signin page - respects ?logged_out=1 so logging out never bounces back to dashboard."""

    if request.query_params.get("logged_out") == "1":

        resp = FileResponse("static/signin.html")

        resp.delete_cookie(key="access_token", path="/")

        resp.delete_cookie(key="token", path="/")

        return resp



    try:

        token = request.cookies.get("access_token")

        if token:

            email = auth_utils.decode_access_token(token)

            if email:

                result = await db_session.execute(select(User).filter(User.email == email))

                user = result.scalar_one_or_none()

                if user:

                    if user.is_admin:

                        return RedirectResponse(url="/user/admin/dashboard", status_code=status.HTTP_302_FOUND)

                    else:

                        return RedirectResponse(url="/user/dashboard", status_code=status.HTTP_302_FOUND)

    except Exception:

        pass



    return FileResponse("static/signin.html")



@app.get("/signup")

async def signup_page(request: Request, db_session: SessionDep):

    """Signup page - redirects logged-in users back to dashboard."""

    try:

        token = request.cookies.get("access_token")

        if token:

            email = auth_utils.decode_access_token(token)

            if email:

                result = await db_session.execute(select(User).filter(User.email == email))

                user = result.scalar_one_or_none()

                if user:

                    if user.is_admin:

                        return RedirectResponse(url="/user/admin/dashboard", status_code=status.HTTP_302_FOUND)

                    else:

                        return RedirectResponse(url="/user/dashboard", status_code=status.HTTP_302_FOUND)

    except Exception:

        pass



    return FileResponse("static/signup.html")



@app.get("/forgot-password")

async def forgot_password_page(request: Request, db_session: SessionDep):

    """Forgot password page."""

    return FileResponse("static/forgot_password.html")



@app.get("/reset-password")

async def reset_password_page(request: Request, db_session: SessionDep):

    """Password reset page."""

    return FileResponse("static/reset_password.html")



@app.get("/logout")

@app.post("/logout")

@app.get("/auth/logout")

@app.post("/auth/logout")

async def logout_page(request: Request):

    """Logs out the user by clearing all auth cookies and redirecting to /signin?logged_out=1."""

    response = RedirectResponse(url="/signin?logged_out=1", status_code=status.HTTP_303_SEE_OTHER)

    response.delete_cookie(key="access_token", path="/")

    response.delete_cookie(key="token", path="/")

    return response





# --- Held Funds & Balance Endpoints ---



@app.get("/api/user/held-funds")

async def get_user_held_funds(

    current_user: User = Depends(get_current_user),

    db: SessionDep = None

):

    """

    Get held funds summary for current user.



    Held funds = pending + blocked transactions (not yet settled)

    Available balance = completed transactions only (RULE 3)



    Returns: {

        'available_balance': float (completed transactions only),

        'held_funds': float (pending + blocked),

        'total_funds': float (available + held),

        'pending_count': int (pending transactions),

        'blocked_count': int (blocked transactions)

    }



    User sees this to understand why balance may be lower than expected.

    Blocked transactions often occur due to missing KYC or account issues.

    """

    try:

        from balance_service_ledger import BalanceServiceLedger



        summary = await BalanceServiceLedger.get_user_fund_summary(db, current_user.id)



        return {

            "success": True,

            "data": summary

        }

    except Exception as e:

        log.error(f"Error fetching held funds: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.get("/api/admin/held-funds")

async def get_admin_held_funds(

    user_id: int = None,

    db: SessionDep = None,

    current_admin: User = Depends(get_current_admin_user)

):

    """

    Get held funds for all users or specific user (admin only).



    Admin endpoint to monitor:

    - How much money is pending/blocked across the platform

    - How many transactions are held

    - Per-user breakdown if user_id provided



    Query params:

    - user_id: Optional. If provided, get held funds for specific user only.



    Returns: {

        'data': [

            {

                'user_id': int,

                'user_email': str,

                'available_balance': float,

                'held_funds': float,

                'total_funds': float,

                'pending_count': int,

                'blocked_count': int

            }

        ]

    }

    """

    try:

        from balance_service_ledger import BalanceServiceLedger

        from sqlalchemy import select



        if user_id:

            # Get for specific user

            user = await db.get(User, user_id)

            if not user:

                return JSONResponse(status_code=404, content={"success": False, "error": f"User {user_id} not found"})
            summary = await BalanceServiceLedger.get_user_fund_summary(db, user_id)

            return {

                "success": True,

                "data": [

                    {

                        "user_id": user.id,

                        "user_email": user.email,

                        **summary

                    }

                ]

            }

        else:

            # Get for all users

            result = await db.execute(select(User))

            users = result.scalars().all()



            data = []

            for user in users:

                summary = await BalanceServiceLedger.get_user_fund_summary(db, user.id)

                data.append({

                    "user_id": user.id,

                    "user_email": user.email,

                    **summary

                })



            return {

                "success": True,

                "data": data

            }

    except Exception as e:

        log.error(f"Error fetching admin held funds: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
@app.get("/api/admin/fund-summary")

async def get_admin_fund_summary(

    db: SessionDep = None,

    current_admin: User = Depends(get_current_admin_user)

):

    """

    Get platform-wide fund summary (admin dashboard).



    Shows:

    - Total available balance (all completed transactions)

    - Total held funds (all pending + blocked)

    - Total funds in system

    - Number of users with held funds

    - Number of blocked transactions awaiting resolution



    Returns: {

        'total_available': float,

        'total_held': float,

        'total_in_system': float,

        'users_with_held_funds': int,

        'blocked_transaction_count': int,

        'pending_transaction_count': int

    }

    """

    try:

        from sqlalchemy import select, func, and_

        from balance_service_ledger import BalanceServiceLedger



        # Get all users

        result = await db.execute(select(User))

        users = result.scalars().all()



        total_available = 0.0

        total_held = 0.0

        users_with_held = set()



        for user in users:

            balance = await BalanceServiceLedger.get_user_balance(db, user.id)

            held = await BalanceServiceLedger.get_user_held_funds(db, user.id)

            total_available += balance

            total_held += held

            if held > 0:

                users_with_held.add(user.id)



        # Count blocked and pending transactions

        blocked_result = await db.execute(

            select(func.count(models.Transaction.id)).where(

                models.Transaction.status == "blocked"

            )

        )

        blocked_count = blocked_result.scalar() or 0



        pending_result = await db.execute(

            select(func.count(models.Transaction.id)).where(

                models.Transaction.status == "pending"

            )

        )

        pending_count = pending_result.scalar() or 0



        return {

            "success": True,

            "data": {

                "total_available": total_available,

                "total_held": total_held,

                "total_in_system": total_available + total_held,

                "users_with_held_funds": len(users_with_held),

                "blocked_transaction_count": int(blocked_count),

                "pending_transaction_count": int(pending_count)

            }

        }

    except Exception as e:

        log.error(f"Error fetching fund summary: {e}")

        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
# ============================================================================

# WEBSOCKET ENDPOINT FOR REAL-TIME FRAUD ALERTS

# ============================================================================

async def _authenticate_websocket(websocket: WebSocket, require_admin: bool = False):
    """Validate JWT from query, header, or cookie and verify active user/admin status."""
    from deps import is_token_blacklisted, is_user_session_revoked
    raw_token = (
        websocket.query_params.get("token")
        or websocket.cookies.get("access_token")
        or websocket.cookies.get("token")
        or ""
    )
    if not raw_token:
        auth_hdr = websocket.headers.get("authorization", "")
        if auth_hdr.lower().startswith("bearer "):
            raw_token = auth_hdr[7:].strip()
    if not raw_token:
        return None
    payload = auth_utils.decode_access_token_full(raw_token)
    if not payload or not payload.get("sub") or payload.get("scope") == "mfa_pending":
        return None
    async with SessionLocal() as db:
        if await is_token_blacklisted(raw_token, db):
            return None
        user = await crud.get_user_by_email(db, email=payload["sub"])
        if not user or not getattr(user, "is_active", True) or getattr(user, "is_suspended", False):
            return None
        if await is_user_session_revoked(user.id, raw_token, db):
            return None
        if require_admin and not (user.email == settings.ADMIN_EMAIL or getattr(user, "is_admin", False)):
            return None
        return user


@app.websocket("/ws/fraud-alerts")
async def websocket_fraud_alerts(websocket: WebSocket):
    """Admin-only WebSocket endpoint for real-time fraud alert streaming."""
    user = await _authenticate_websocket(websocket, require_admin=True)
    if not user:
        # Allow one initial auth frame if no cookie/query token was sent on handshake
        await websocket.accept()
        try:
            data = await asyncio.wait_for(websocket.receive_json(), timeout=5.0)
        except Exception:
            await websocket.close(code=1008)
            return
        token = data.get("token") if isinstance(data, dict) and data.get("type") == "auth" else None
        payload = auth_utils.decode_access_token_full(token) if token else None
        if not payload or not payload.get("sub") or payload.get("scope") == "mfa_pending":
            await websocket.close(code=1008)
            return
        async with SessionLocal() as db:
            from deps import is_token_blacklisted, is_user_session_revoked
            if await is_token_blacklisted(token, db):
                await websocket.close(code=1008)
                return
            user = await crud.get_user_by_email(db, email=payload["sub"])
            if not user or not getattr(user, "is_active", True) or getattr(user, "is_suspended", False):
                await websocket.close(code=1008)
                return
            if await is_user_session_revoked(user.id, token, db):
                await websocket.close(code=1008)
                return
            if not (user.email == settings.ADMIN_EMAIL or getattr(user, "is_admin", False)):
                await websocket.close(code=1008)
                return
        fraud_alert_manager.active_connections.append(websocket)
        await websocket.send_json({"type": "auth_success", "message": "Connected to fraud alert stream"})
    else:
        await fraud_alert_manager.connect(websocket)

    try:
        while True:
            await websocket.receive_json()
    except WebSocketDisconnect:
        if websocket in fraud_alert_manager.active_connections:
            fraud_alert_manager.disconnect(websocket)
    except Exception:
        if websocket in fraud_alert_manager.active_connections:
            fraud_alert_manager.disconnect(websocket)


async def broadcast_fraud_alert(alert: dict):
    await fraud_alert_manager.broadcast(alert)


@app.websocket("/ws/fund-updates")
async def websocket_fund_updates(websocket: WebSocket):
    """Authenticated WebSocket endpoint for real-time fund management updates."""
    from ws_manager import manager as ws_manager
    user = await _authenticate_websocket(websocket, require_admin=False)
    if not user:
        await websocket.close(code=1008)
        return
    is_admin = (user.email == settings.ADMIN_EMAIL or bool(getattr(user, "is_admin", False)))
    user_id = user.id
    device_id = None
    try:
        await ws_manager.connect(websocket, user_id, device_id)
        while True:
            data = await websocket.receive_json()
            if data.get("type") == "subscribe":
                channels = data.get("channels", [])
                for channel in channels:
                    if is_admin or channel == f"user:{user_id}":
                        await ws_manager.subscribe(websocket, channel)
                    else:
                        await websocket.send_json({"type": "error", "detail": f"Forbidden channel: {channel}"})
            elif data.get("type") == "ping":
                await websocket.send_json({"type": "pong", "timestamp": datetime.utcnow().isoformat()})
    except WebSocketDisconnect:
        await ws_manager.disconnect(websocket)
    except Exception as e:
        log.error(f"WebSocket error: {e}")
        try:
            await ws_manager.disconnect(websocket)
        except Exception:
            pass


# --- Static Files Mount ---

# This should be the LAST mount.

# The `html=True` argument makes it so that paths like "/" or "/about"

# will automatically serve "static/index.html" or "static/about.html".

# Fallback dashboard routes (mounted AFTER all primary routers and main.py routes so stubs never shadow real endpoints)

app.include_router(dashboard_stubs_router)

app.include_router(public_router)

app.mount("/", StaticFiles(directory="static", html=True), name="public")



if __name__ == "__main__":

    import os

    host = os.environ.get("HOST", "0.0.0.0")

    port = int(os.environ.get("PORT", 8000))

    uvicorn.run(app, host=host, port=port)