"""Test fixtures.

Runs against SQLite rather than Postgres. That is a deliberate tradeoff and worth stating: the
schema uses ``JSON().with_variant(JSONB, "postgresql")`` so the *shape* is identical, but JSONB
behaviour, the VARCHAR CHECK constraints, and concurrent-transaction semantics are only exercised
on real Postgres. These tests verify routing, authorisation, validation, and business rules — not
the storage engine.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

# Must be set before app.config is imported, since Settings validates at construction.
os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("JWT_SECRET", "test-secret-that-is-long-enough-to-pass-validation")
os.environ.setdefault(
    "CREDENTIAL_ENCRYPTION_KEY",
    "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff",
)
os.environ.setdefault("NOTIFICATIONS_DRY_RUN", "true")
# The consumers and sweeps need Redis; the HTTP surface under test does not.
os.environ.setdefault("RUN_BACKGROUND_WORKERS", "false")

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool  # noqa: E402
from visionpilot_core.enums import PlatformRole, SourceKind, SourceStatus, UserRole  # noqa: E402

from app import db as db_module  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Base, CameraSource, Organization, User, Zone  # noqa: E402
from app.security import hash_password  # noqa: E402

TEST_KEY = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"


@pytest.fixture
async def engine() -> AsyncIterator:
    """Fresh in-memory database per test.

    StaticPool with a shared connection, because each new SQLite ``:memory:`` connection gets its
    own empty database — without it the schema created here would be invisible to the request.
    """
    eng = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest.fixture
async def session_factory(engine) -> async_sessionmaker[AsyncSession]:  # noqa: ANN001
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


@pytest.fixture(autouse=True)
async def _patch_db(engine, session_factory, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN001
    """Point the app's lazily-created engine at the test database."""
    monkeypatch.setattr(db_module, "_engine", engine, raising=False)
    monkeypatch.setattr(db_module, "_session_factory", session_factory, raising=False)
    monkeypatch.setattr(db_module, "get_engine", lambda: engine)
    monkeypatch.setattr(db_module, "get_session_factory", lambda: session_factory)
    yield
    # Prevent the app's shutdown hook from disposing the fixture's engine twice.
    monkeypatch.setattr(db_module, "_engine", None, raising=False)


@pytest.fixture
async def seeded(session_factory) -> dict:  # noqa: ANN001
    """A tenant with an owner, a member, platform staff, a camera, and a zone."""
    from visionpilot_core.crypto import encrypt_secret, redact_stream_url

    url = "rtsp://admin:secret@10.0.0.64:554/Streaming/Channels/101"

    async with session_factory() as session:
        org = Organization(name="Demo", slug="demo", max_cameras=5)
        session.add(org)
        await session.flush()

        other_org = Organization(name="Other", slug="other", max_cameras=5)
        session.add(other_org)
        await session.flush()

        password = hash_password("correct-horse")

        owner = User(
            org_id=org.id,
            email="owner@demo.test",
            password_hash=password,
            role=UserRole.OWNER,
        )
        member = User(
            org_id=org.id,
            email="member@demo.test",
            password_hash=password,
            role=UserRole.MEMBER,
        )
        staff = User(
            org_id=org.id,
            email="staff@visionpilot.test",
            password_hash=password,
            role=UserRole.ADMIN,
            platform_role=PlatformRole.PLATFORM_ADMIN,
        )
        intruder = User(
            org_id=other_org.id,
            email="intruder@other.test",
            password_hash=password,
            role=UserRole.OWNER,
        )
        session.add_all([owner, member, staff, intruder])
        await session.flush()

        source = CameraSource(
            org_id=org.id,
            name="Front Gate",
            kind=SourceKind.RTSP_DIRECT,
            status=SourceStatus.PENDING,
            encrypted_url=encrypt_secret(url, TEST_KEY),
            redacted_url=redact_stream_url(url),
        )
        session.add(source)
        await session.flush()

        zone = Zone(
            source_id=source.id,
            name="Driveway",
            polygon=[
                {"x": 0.15, "y": 0.45},
                {"x": 0.85, "y": 0.45},
                {"x": 0.95, "y": 0.95},
                {"x": 0.05, "y": 0.95},
            ],
        )
        session.add(zone)
        await session.commit()

        return {
            "org_id": org.id,
            "other_org_id": other_org.id,
            "owner_email": owner.email,
            "member_email": member.email,
            "staff_email": staff.email,
            "intruder_email": intruder.email,
            "password": "correct-horse",
            "source_id": source.id,
            "zone_id": zone.id,
            "stream_url": url,
        }


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    """HTTP client over the ASGI app, exercising the real dependency graph."""
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        c._app = app  # type: ignore[attr-defined]
        yield c


@pytest.fixture
async def auth(client: AsyncClient, seeded: dict):  # noqa: ANN201
    """Factory returning an Authorization header for a seeded user."""

    async def _login(email: str) -> dict[str, str]:
        response = await client.post(
            "/api/auth/login",
            json={"email": email, "password": seeded["password"]},
        )
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['accessToken']}"}

    return _login
