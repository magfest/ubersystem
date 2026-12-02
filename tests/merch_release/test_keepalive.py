import inspect

import cherrypy
import pytest
from sqlalchemy import event

from uber.config import c
from uber.errors import HTTPRedirect
from uber.models import Session
from uber.site_sections import preregistration


def test_handler_takes_no_session_argument():
    handler = inspect.unwrap(preregistration.Root.keepalive)
    assert 'session' not in inspect.signature(handler).parameters


def test_logged_in_ping_handler_checks_out_no_connection(monkeypatch):
    # Called directly, so the OIDC tool's account queries, which run first on a real request, are not counted.
    monkeypatch.setattr(c, 'ATTENDEE_ACCOUNTS_ENABLED', True)
    monkeypatch.setattr(cherrypy, 'session', {'attendee_account_id': 'account', 'csrf_token': 'token'},
                        raising=False)
    checkouts = []
    listener = lambda *args: checkouts.append(True)
    event.listen(Session.engine, 'checkout', listener)
    try:
        result = preregistration.Root().keepalive()
    finally:
        event.remove(Session.engine, 'checkout', listener)

    assert b'"success": true' in result
    assert checkouts == []


def test_ping_response_is_not_cached(monkeypatch):
    monkeypatch.setattr(c, 'ATTENDEE_ACCOUNTS_ENABLED', True)
    monkeypatch.setattr(cherrypy, 'session', {'attendee_account_id': 'account', 'csrf_token': 'token'},
                        raising=False)
    preregistration.Root().keepalive()
    assert cherrypy.response.headers.get('Cache-Control') == 'no-store'


def test_anonymous_ping_redirects(monkeypatch):
    monkeypatch.setattr(c, 'ATTENDEE_ACCOUNTS_ENABLED', True)
    monkeypatch.setattr(cherrypy, 'session', {}, raising=False)
    monkeypatch.setattr(cherrypy.request, 'attendee_account', None, raising=False)
    monkeypatch.setattr(cherrypy.request, 'admin_account', None, raising=False)
    # HTTPRedirect(save_location=True) records the requested URI for after login.
    monkeypatch.setattr(cherrypy.request, 'wsgi_environ', {'REQUEST_URI': '/preregistration/keepalive'},
                        raising=False)
    with pytest.raises(HTTPRedirect):
        preregistration.Root().keepalive()


def test_ping_reports_failure_when_csrf_session_is_gone(monkeypatch):
    # The OIDC login can still be valid after the CherryPy session expired; the submit needs csrf_token from the session.
    monkeypatch.setattr(c, 'ATTENDEE_ACCOUNTS_ENABLED', False)
    monkeypatch.setattr(cherrypy, 'session', {}, raising=False)
    assert b'"success": false' in preregistration.Root().keepalive()
    monkeypatch.setattr(cherrypy, 'session', {'csrf_token': 'token'}, raising=False)
    assert b'"success": true' in preregistration.Root().keepalive()
