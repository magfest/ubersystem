"""Pytest fixtures for the merch release-time tests.

Independent of tests/uber/conftest.py, which errors in setup as of October 2026. Tests that request `session`
or `request_session` need DB_CONNECTION_STRING pointing at uber_test_merch before pytest starts;
uber.config reads it at import time.
"""

import os
from datetime import datetime

import pytest

TEST_DB_NAME = 'uber_test_merch'
EXPECTED_DSN = f'postgresql://uber_db:uber_db@db:5432/{TEST_DB_NAME}'

# 120 is standalone and priced inside the ladder, so tests cover both nesting rules.
LADDER = {0: 'No thanks', 35: 'T-Shirt', 99: 'Supporter Pack', 120: 'Bonus Pack', 200: 'Season Pass'}
LEVELS = {'SHIRT': 35, 'SUPPORTER': 99, 'SEASON': 200, 'BONUS': 120}


@pytest.fixture
def frozen_now(monkeypatch):
    import uber.utils
    from uber.config import c

    now = c.EVENT_TIMEZONE.localize(datetime(2026, 10, 20, 11, 0))
    monkeypatch.setattr(uber.utils, 'localized_now', lambda: now)
    return now


@pytest.fixture(autouse=True)
def fresh_request_cache():
    # Each test is one request; request_cached_property values must not leak into the next test.
    from uber.config import threadlocal

    threadlocal.clear()
    yield
    threadlocal.clear()


def _install_ladder(monkeypatch):
    from uber.config import c

    monkeypatch.setattr(c, 'DONATION_TIERS', dict(LADDER))
    monkeypatch.setattr(c, 'DONATION_TIER_ITEMS', {price: [name] for price, name in LADDER.items() if price})
    for level, price in LEVELS.items():
        monkeypatch.setattr(c, level + '_LEVEL', price)
        monkeypatch.setattr(c, level + '_START', None, raising=False)
    monkeypatch.setattr(c, 'STANDALONE_DONATION_TIERS', {120})


@pytest.fixture
def merch_tiers(monkeypatch):
    """Install the ladder with SOLD_OUT_MERCH_TIERS stubbed empty, so no stock or config check runs."""
    from uber.config import c

    _install_ladder(monkeypatch)
    monkeypatch.setattr(type(c), 'SOLD_OUT_MERCH_TIERS', property(lambda self: []))
    return dict(LADDER)


@pytest.fixture
def unlimited_merch_tiers(monkeypatch):
    """Install the ladder with the real SOLD_OUT_MERCH_TIERS and no level out of stock."""
    from uber.config import c

    _install_ladder(monkeypatch)
    monkeypatch.setattr(c, 'SHARED_KICKIN_STOCKS', False)
    monkeypatch.setattr(type(c), 'kickin_availability_matrix', property(lambda self: {
        getattr(self, level + '_LEVEL'): True for level in self.KICKIN_LEVELS}))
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


@pytest.fixture
def request_session(database):
    """A session that page handlers may commit and roll back, discarded at teardown.

    It runs inside one outer transaction, so commit and rollback only move savepoints. Session() calls join it,
    as they join the request session in a page handler.
    """
    from uber.models import Session, _request_sessions

    connection = Session.engine.connect()
    outer = connection.begin()
    s = Session.session_factory(bind=connection, join_transaction_mode='create_savepoint')
    previous = getattr(_request_sessions, 'current', None)
    _request_sessions.current = s
    try:
        yield s
    finally:
        _request_sessions.current = previous
        s.close()
        outer.rollback()
        connection.close()
