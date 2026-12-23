"""Shared fixtures: a dedicated PostgreSQL test database (created from DATABASE_URL)."""

import os

import psycopg
import pytest
from dotenv import load_dotenv

TEST_DB = "chat_inflation_test"


@pytest.fixture(scope="session")
def test_dsn() -> str:
    load_dotenv()
    base = os.environ.get("DATABASE_URL")
    if not base:
        pytest.skip("DATABASE_URL not configured (compose db not up?)")
    dsn = base.rsplit("/", 1)[0] + f"/{TEST_DB}"
    admin = psycopg.connect(base, autocommit=True)
    try:
        exists = admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (TEST_DB,)).fetchone()
        if not exists:
            admin.execute(f'CREATE DATABASE "{TEST_DB}"')
    finally:
        admin.close()
    return dsn


@pytest.fixture()
async def test_db(test_dsn):
    from chat_inflation.db import Database

    db = Database(test_dsn)
    await db.open()
    await db.truncate()
    yield db
    await db.close()
