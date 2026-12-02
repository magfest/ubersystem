# Merch release-time tests

Tests for the kick-in level opening time, the countdown card, and the keepalive. This directory has its own
conftest and does not use `tests/uber/conftest.py`, which errors in setup as of October 2026.

```bash
docker exec -e DB_CONNECTION_STRING=postgresql://uber_db:uber_db@db:5432/uber_test_merch \
    magprime-python python -m pytest /app/tests/merch_release/ -q -p no:cacheprovider
```

The `database` fixture creates `uber_test_merch` if it is missing and migrates it to head. Each `session` test
runs in one transaction that is rolled back, so tests must flush, never commit. Tests that call a page handler that
commits use `request_session` instead; its commits release savepoints inside an outer transaction that is rolled back.
