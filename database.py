# database.py
# Establishes connection to SQL database (Postgres/MySQL) and ORM setup.

import ssl
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from sqlalchemy.pool import AsyncAdaptedQueuePool
from config import settings # Assuming config.py defines DATABASE_URL

# Respect explicit local SQLite mode; otherwise use resolved settings.DATABASE_URL
if getattr(settings, "USE_LOCAL_DB", "false").lower() == "true":
    _raw_db_url = settings.DATABASE_URL
else:
    _raw_db_url = settings.DATABASE_URL or getattr(settings, "SUPABASE_DB_URL", None)

# Normalize to asyncpg URL when possible (async SQLAlchemy + asyncpg driver)
if _raw_db_url.startswith("postgres://"):
    SQLALCHEMY_DATABASE_URL = _raw_db_url.replace("postgres://", "postgresql+asyncpg://", 1)
elif _raw_db_url.startswith("postgresql://") and "asyncpg" not in _raw_db_url:
    SQLALCHEMY_DATABASE_URL = _raw_db_url.replace("postgresql://", "postgresql+asyncpg://", 1)
else:
    SQLALCHEMY_DATABASE_URL = _raw_db_url

# Some connection strings include `sslmode=require` (common for libpq).
# asyncpg does not accept an `sslmode` keyword in connect(); instead we
# provide an `ssl` boolean/SSLContext via connect_args and strip sslmode
# from the URL query string so SQLAlchemy/asyncpg don't pass it through.
_ssl_required = False
parts = urlsplit(SQLALCHEMY_DATABASE_URL)
if parts.query:
    qs = dict(parse_qsl(parts.query))
    sslmode = qs.pop("sslmode", None)
    qs.pop("pgbouncer", None)  # asyncpg does not accept pgbouncer query parameter
    if sslmode and sslmode.lower() in ("require", "verify-full", "verify-ca"):
        _ssl_required = True
    # Rebuild URL without sslmode and pgbouncer
    if qs:
        new_query = urlencode(qs)
    else:
        new_query = ""
    SQLALCHEMY_DATABASE_URL = urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))

# Enforce SSL for Supabase-managed hosts and when sslmode is requested.
if not _ssl_required and parts.hostname and parts.hostname.endswith(".supabase.co"):
    _ssl_required = True


def get_db_url():
    """Get the database URL for use in migration scripts."""
    return SQLALCHEMY_DATABASE_URL


def get_alembic_db_url():
    """Get the synchronous database URL for Alembic migrations and sync SQLAlchemy sessions."""
    if getattr(settings, 'ALEMBIC_DATABASE_URL', None):
        url = settings.ALEMBIC_DATABASE_URL
    else:
        url = SQLALCHEMY_DATABASE_URL
    if url and "postgresql+asyncpg://" in url:
        url = url.replace("postgresql+asyncpg://", "postgresql://", 1)
    if url and "sqlite+aiosqlite://" in url:
        url = url.replace("sqlite+aiosqlite://", "sqlite://", 1)
    if url and "postgresql" in url:
        _p = urlsplit(url)
        if _p.query:
            _qs = [(k, v) for k, v in parse_qsl(_p.query) if k not in ("pgbouncer", "connection_limit", "pool_timeout", "ssl")]
            url = urlunsplit((_p.scheme, _p.netloc, _p.path, urlencode(_qs), _p.fragment))
    return url

# Set up appropriate connect_args based on database type
connect_args = {}
if "postgresql" in SQLALCHEMY_DATABASE_URL:
    # PostgreSQL-specific settings (fail fast instead of hanging proxy)
    connect_args = {
        "timeout": 10,
        "command_timeout": 30,
        "server_settings": {"application_name": "financial_services"},
    }

    if _ssl_required:
        ca_cert = getattr(settings, "DB_SSL_CA_CERT", None)
        ssl_verify_full = bool(
            parts.query and any(
                k == "sslmode" and v.lower() in ("verify-full", "verify-ca")
                for k, v in parse_qsl(parts.query)
            )
        )
        if ca_cert and Path(ca_cert).exists():
            ssl_context = ssl.create_default_context(cafile=ca_cert)
            ssl_context.check_hostname = ssl_verify_full
            ssl_context.verify_mode = ssl.CERT_REQUIRED
        elif ssl_verify_full:
            ssl_context = ssl.create_default_context()
            ssl_context.check_hostname = True
            ssl_context.verify_mode = ssl.CERT_REQUIRED
        else:
            # Standard sslmode=require (encrypts TLS without requiring custom Supabase pooler CA bundle)
            ssl_context = ssl.create_default_context()
            ssl_context.check_hostname = False
            ssl_context.verify_mode = ssl.CERT_NONE
        connect_args["ssl"] = ssl_context

    if parts.port == 6543 or "pooler.supabase.com" in (parts.hostname or "").lower():
        connect_args["statement_cache_size"] = 0
elif "sqlite" in SQLALCHEMY_DATABASE_URL:
    # SQLite-specific settings
    connect_args = {
        "timeout": 30,
        "check_same_thread": False
    }

# Use connection pooling for better stability
# AsyncAdaptedQueuePool: Manages async connections with a pool (better than NullPool for async)
engine = create_async_engine(
    SQLALCHEMY_DATABASE_URL, 
    echo=False,
    poolclass=AsyncAdaptedQueuePool,
    pool_size=8,
    max_overflow=12,
    pool_timeout=15,
    pool_pre_ping=True,  # Test connections before using them
    pool_recycle=300,    # Recycle connections every 5 min (prevents stale Supabase pooler drops)
    connect_args=connect_args
)

SessionLocal = async_sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False  # Better for read-heavy operations
)

# Synchronous engine/session for legacy sync-written routers and services
_sync_db_url = get_alembic_db_url()
if "sqlite" in _sync_db_url:
    _sync_connect_args = {"check_same_thread": False, "timeout": 30}
elif "postgresql" in _sync_db_url and _ssl_required and "sslmode=" not in _sync_db_url:
    _sync_connect_args = {"sslmode": "require"}
else:
    _sync_connect_args = {}
sync_engine = create_engine(
    _sync_db_url,
    echo=False,
    pool_pre_ping=True,
    pool_recycle=300,
    connect_args=_sync_connect_args,
)

SyncSessionLocal = sessionmaker(
    bind=sync_engine,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
)

Base = declarative_base()

async def get_db():
    """Dependency generator for FastAPI routes to access the async database session."""
    async with SessionLocal() as session:
        yield session


def get_sync_db():
    """Dependency generator for FastAPI routes requiring a synchronous SQLAlchemy Session."""
    db = SyncSessionLocal()
    try:
        yield db
    finally:
        db.close()

