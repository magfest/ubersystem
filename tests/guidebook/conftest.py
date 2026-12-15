"""Pytest bootstrap for the Guidebook sync helpers.

Mirrors tests/shifts/conftest.py and avoids tests/uber/conftest.py, which fails
at collection on main. Run from the repository root inside the dev Python container:

    DB_CONNECTION_STRING=postgresql://uber_db:uber_db@db:5432/uber_test_guidebook \
        python -m pytest tests/guidebook/ -q
"""

import logging
import os

import pytest

TEST_DB_NAME = 'uber_test_guidebook'
EXPECTED_DSN = f'postgresql://uber_db:uber_db@db:5432/{TEST_DB_NAME}'

# uber.models binds its engine to this variable at import time, so it cannot be
# corrected once pytest has started.
if os.environ.get('DB_CONNECTION_STRING', '') != EXPECTED_DSN:
    raise pytest.UsageError(f'tests/guidebook must run with DB_CONNECTION_STRING={EXPECTED_DSN}')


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


@pytest.fixture(scope='session', autouse=True)
def database():
    """Create the test database if missing and migrate it to head."""
    _ensure_database_exists()

    from alembic import command

    from uber.migration import create_alembic_config
    from uber.models import Session, initialize_db

    # The cherrypy 'start' hook normally binds model getters such as session.panel_applicant.
    initialize_db()

    cfg = create_alembic_config()
    cfg.attributes['connection'] = Session.engine
    command.upgrade(cfg, 'heads')
    # alembic/env.py calls fileConfig(), which disables every logger that already
    # exists. Re-enable ours so caplog can see handler errors.
    for name, logger in logging.root.manager.loggerDict.items():
        if name.startswith('uber') and isinstance(logger, logging.Logger):
            logger.disabled = False
    yield


@pytest.fixture
def session():
    """Yield a session; tests flush rows and the fixture rolls them back."""
    from uber.models import Session

    with Session() as s:
        yield s
        s.rollback()
