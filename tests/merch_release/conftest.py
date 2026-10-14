"""Pytest fixtures for the merch release-time tests.

Independent of tests/uber/conftest.py, which errors in setup on main. Most tests here need no database.
Tests that request `session` need DB_CONNECTION_STRING pointing at uber_test_merch before pytest starts;
uber.config reads it at import time.
"""

import os
from datetime import datetime

import pytest

TEST_DB_NAME = 'uber_test_merch'
EXPECTED_DSN = f'postgresql://uber_db:uber_db@db:5432/{TEST_DB_NAME}'

LADDER = {0: 'No thanks', 35: 'T-Shirt', 99: 'Supporter Pack', 120: 'Bonus Pack', 200: 'Season Pass'}
LEVELS = {'SHIRT': 35, 'SUPPORTER': 99, 'SEASON': 200, 'BONUS': 120}


@pytest.fixture
def frozen_now(monkeypatch):
    import uber.utils
    from uber.config import c

    now = c.EVENT_TIMEZONE.localize(datetime(2026, 10, 20, 11, 0))
    monkeypatch.setattr(uber.utils, 'localized_now', lambda: now)
    return now


@pytest.fixture
def merch_tiers(monkeypatch):
    from uber.config import c

    monkeypatch.setattr(c, 'DONATION_TIERS', dict(LADDER))
    for level, price in LEVELS.items():
        monkeypatch.setattr(c, level + '_LEVEL', price)
        monkeypatch.setattr(c, level + '_START', None, raising=False)
    monkeypatch.setattr(c, 'STANDALONE_DONATION_TIERS', {120})
    # The real property counts stock in the database.
    monkeypatch.setattr(type(c), 'SOLD_OUT_MERCH_TIERS', property(lambda self: []))
    return dict(LADDER)


def _ensure_database_exists():
    import sqlalchemy as sa

    admin_engine = sa.create_engine(EXPECTED_DSN.rsplit('/', 1)[0] + '/postgres', isolation_level='AUTOCOMMIT')
    try:
        with admin_engine.connect() as conn:
            exists = conn.execute(sa.text('SELECT 1 FROM pg_database WHERE datname = :name'),
                                  {'name': TEST_DB_NAME}).scalar()
            if not exists:
                conn.execute(sa.text(f'CREATE DATABASE {TEST_DB_NAME}'))
    finally:
        admin_engine.dispose()


@pytest.fixture(scope='session')
def database():
    if os.environ.get('DB_CONNECTION_STRING', '') != EXPECTED_DSN:
        pytest.fail(f'Database tests need DB_CONNECTION_STRING={EXPECTED_DSN} set on the pytest process.')
    _ensure_database_exists()

    from alembic import command
    from uber.migration import create_alembic_config
    from uber.models import Session, initialize_db

    cfg = create_alembic_config()
    cfg.attributes['connection'] = Session.engine
    command.upgrade(cfg, 'heads')
    # CherryPy's start event normally runs this; it attaches getters such as session.attendee() and
    # session.model_receipt() to the session class.
    initialize_db()
    yield


@pytest.fixture
def session(database):
    from uber.models import Session

    s = Session.session_factory()
    try:
        yield s
    finally:
        s.rollback()
        s.close()
