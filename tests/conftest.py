import os

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

# The app builds its engine from DATABASE_URL at import time, and pytest-dotenv may already
# have loaded .env, so these are overwritten (not defaulted) before anything from app is imported.
TEST_URL = make_url(os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://bankadmin:test@localhost:5432/bankdb_test",
))
if TEST_URL.host not in ("localhost", "127.0.0.1", "db") or not (TEST_URL.database or "").endswith("_test"):
    raise pytest.UsageError(
        f"Refusing to run: tests wipe their database, and '{TEST_URL.database}' on "
        f"'{TEST_URL.host}' is not a local database ending in _test"
    )

os.environ["DATABASE_URL"] = TEST_URL.render_as_string(hide_password=False)
os.environ["DISCORD_TOKEN"] = "not-a-real-token"
os.environ["GUILD_ID"] = "1"
os.environ["MY_ID"] = "1"

from httpx import ASGITransport, AsyncClient

from app.database import Base, SessionLocal, engine as app_engine, get_session, init_db
from app.main import app
from app.services.materials import seed_materials
from app.ws.manager import manager
from scenarios import Bank


@pytest.fixture(scope="session")
def engine():
    """Creates the test database if needed. The dev database is never touched."""
    name = TEST_URL.database
    server = create_engine(TEST_URL.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with server.connect() as conn:
        if not conn.scalar(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}):
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        # A locking bug should fail its test, not hang the whole run
        conn.execute(text(f"ALTER DATABASE \"{name}\" SET lock_timeout = '5s'"))
        conn.execute(text(f'ALTER DATABASE "{name}" SET synchronous_commit = off'))
    server.dispose()

    # Dropping the schema also clears tables and enums that no longer exist in the models
    with app_engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    init_db()
    yield app_engine
    app_engine.dispose()


@pytest.fixture(autouse=True)
def fresh_db(engine):
    """Every test starts with empty tables, IDs counting from 1, and seeded materials."""
    # DELETE, not TRUNCATE: TRUNCATE waits on the disk for every table, over a second per test
    with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
        conn.execute(text(
            "SELECT setval(format('%I.%I', schemaname, sequencename)::regclass, start_value, false) "
            "FROM pg_sequences WHERE schemaname = 'public'"
        ))
    with SessionLocal() as s:
        seed_materials(s)
    manager.connections.clear()
    yield
    manager.connections.clear()


@pytest.fixture
def session(engine):
    with SessionLocal() as s:
        yield s


@pytest.fixture
def bank():
    return Bank()


@pytest_asyncio.fixture
async def client(session):
    def override():
        yield session
    app.dependency_overrides[get_session] = override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()
