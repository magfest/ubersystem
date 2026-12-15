"""The bulk "ask eligible entries to reconfirm" action on the lottery admin
index, and the attendee confirming their way back to COMPLETE."""
from datetime import datetime, timedelta

import pytest
from pytz import UTC

from uber.config import c
from uber.hotel.solver import build_eligible_applications
from uber.models import Email

from tests.hotel.factories import make_application, make_attendee
from tests.hotel.test_lottery_secrecy import _call, _render, world  # noqa: F401

IDENT = 'hotel_lottery_confirm_interest'


@pytest.fixture
def sites(world):  # noqa: F811
    from uber.site_sections.hotel_lottery import Root as Attendee
    from uber.site_sections.hotel_lottery_admin import Root as Admin
    return Admin, Attendee


def _entry(session, **overrides):
    params = dict(entry_type=c.ROOM_ENTRY, last_submitted=datetime.now(UTC) - timedelta(days=1),
                  current_step=99, guarantee_policy_accepted=True)
    params.update(overrides)
    return make_application(session, make_attendee(session), **params)


def _asked(session, app):
    session.flush()
    return session.query(Email).filter_by(ident=IDENT, fk_id=app.id).count()


def test_reset_emails_eligible_entries_and_confirming_restores_them(session, sites):
    Admin, Attendee = sites
    complete = _entry(session)
    unfinished = _entry(session, status=c.PARTIAL, last_submitted=None, current_step=0)
    withdrawn = _entry(session, status=c.WITHDRAWN)
    ineligible = _entry(session)
    ineligible.attendee.badge_status = c.INVALID_STATUS
    session.flush()
    assert not ineligible.attendee.hotel_lottery_eligible

    page = _call(Admin, 'index', session, filter_staff='false')
    assert page['reconfirm_count'] >= 1
    html = _render('hotel_lottery_admin/index.html', page)
    assert 'action="request_reconfirmation"' in html and 'name="filter_staff" value="false"' in html
    result = _call(Admin, 'request_reconfirmation', session)
    assert 'asked+to+confirm' in result['redirect'] or 'asked%20to%20confirm' in result['redirect']

    assert complete.status == c.NEEDS_CONFIRMATION and complete.reconfirmation_pending
    assert _asked(session, complete) == 1
    assert complete not in build_eligible_applications(session, c.ROOM_ENTRY, 'attendee')
    for untouched in (unfinished, withdrawn, ineligible):
        assert untouched.confirmation_requested_at is None
        assert _asked(session, untouched) == 0
    assert unfinished.status == c.PARTIAL and withdrawn.status == c.WITHDRAWN and ineligible.status == c.COMPLETE

    body = session.query(Email).filter_by(ident=IDENT, fk_id=complete.id).one().body
    assert f'/hotel_lottery/index?id={complete.id}' in body

    _call(Attendee, 'confirm_interest', session, id=complete.id)
    assert complete.status == c.COMPLETE and not complete.reconfirmation_pending
    assert complete in build_eligible_applications(session, c.ROOM_ENTRY, 'attendee')

    # A second request leaves a waiting entry alone and does not double an unsent email.
    waiting = _entry(session)
    _call(Admin, 'request_reconfirmation', session)
    requested_at = waiting.confirmation_requested_at
    _call(Admin, 'request_reconfirmation', session)
    assert _asked(session, waiting) == 1
    assert waiting.status == c.NEEDS_CONFIRMATION and waiting.confirmation_requested_at == requested_at
    # The re-asked entry's unsent copies collapse to one as well.
    assert _asked(session, complete) == 1

    # Once the first request has gone out, asking again sends a fresh one.
    for email in session.query(Email).filter_by(ident=IDENT, fk_id=waiting.id):
        email.status = c.SENT
    session.flush()
    _call(Admin, 'request_reconfirmation', session, filter_status=str(c.NEEDS_CONFIRMATION))
    assert _asked(session, waiting) == 2
    assert waiting.status == c.NEEDS_CONFIRMATION and waiting.confirmation_requested_at == requested_at


def test_filters_limit_which_entries_are_reset(session, sites):
    Admin, _Attendee = sites
    staff = _entry(session, is_staff_entry=True)
    attendee = _entry(session)
    suite = _entry(session, entry_type=c.SUITE_ENTRY)

    _call(Admin, 'request_reconfirmation', session, filter_staff='true')
    assert staff.status == c.NEEDS_CONFIRMATION
    assert attendee.status == suite.status == c.COMPLETE

    _call(Admin, 'request_reconfirmation', session, filter_entry_type=str(c.SUITE_ENTRY))
    assert suite.status == c.NEEDS_CONFIRMATION and attendee.status == c.COMPLETE

    # Filtering to a status that is never eligible resets nobody.
    _call(Admin, 'request_reconfirmation', session, filter_status=str(c.WITHDRAWN))
    assert attendee.status == c.COMPLETE


def test_only_leaders_are_asked_and_roommates_follow(session, sites):
    Admin, Attendee = sites
    leader = _entry(session, room_group_name='The Group')
    member = _entry(session, entry_type=c.GROUP_ENTRY, parent_application_id=leader.id)

    def in_next_run(app):
        return app in build_eligible_applications(session, c.ROOM_ENTRY, 'attendee')

    _call(Admin, 'request_reconfirmation', session)
    assert leader.status == c.NEEDS_CONFIRMATION and _asked(session, leader) == 1
    assert member.status == c.COMPLETE and _asked(session, member) == 0
    # The solver only seats roommates whose leader is in the run.
    assert not in_next_run(leader)
    assert 'leader confirms' in member.application_status_str
    assert 'you confirm' in leader.application_status_str

    _call(Attendee, 'confirm_interest', session, id=leader.id)
    assert leader.status == c.COMPLETE and in_next_run(leader) and in_next_run(member)


def test_attendee_pages_point_at_the_confirm_page(session, sites):
    Admin, Attendee = sites
    entry = _entry(session)
    _call(Admin, 'request_reconfirmation', session)

    assert entry.homepage_link == (f'index?id={entry.id}', 'Confirm Lottery Interest')
    assert entry.has_entry and not entry.can_reenter
    html = _render('hotel_lottery/index.html', _call(Attendee, 'index', session, id=entry.id))
    assert 'action="confirm_interest"' in html
    assert 'on hold in the hotel lottery until you confirm' in html


def test_unfinished_entries_stay_partial_when_confirming(session, sites):
    _Admin, Attendee = sites
    unfinished = _entry(session, status=c.PARTIAL, last_submitted=None, current_step=0,
                        guarantee_policy_accepted=False,
                        confirmation_requested_at=datetime.now(UTC))

    _call(Attendee, 'confirm_interest', session, id=unfinished.id)
    assert unfinished.status == c.PARTIAL
    assert unfinished.last_confirmed_at is not None


def test_a_get_resets_nothing(session, sites, monkeypatch):
    import cherrypy
    Admin, _Attendee = sites
    entry = _entry(session)
    monkeypatch.setattr(cherrypy.request, 'method', 'GET')

    _call(Admin, 'request_reconfirmation', session)
    assert entry.status == c.COMPLETE and _asked(session, entry) == 0
