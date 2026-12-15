"""An export alone leaves a room editable: later exports carry the changes."""

from datetime import date

import pytest

from uber.config import c
from uber.errors import HTTPRedirect
from uber.jinja import JinjaEnv

from tests.hotel.factories import (make_application, make_assignment, make_attendee, make_hotel,
                                   make_inventory)
from tests.hotel.test_inactive_rooms import _handler, _render_rooms_list


@pytest.fixture
def exported(session):
    """An exported room with a hotel confirmation number and one roommate."""
    booker, mate = make_attendee(session), make_attendee(session)
    app = make_application(session, booker, export_locked=True)
    ra = make_assignment(session, booker, make_inventory(session, make_hotel(session)),
                         check_in=date(2027, 1, 6), check_out=date(2027, 1, 10),
                         lottery_application_id=app.id, hotel_confirmation_number='CONF123',
                         special_requests='')
    ra.occupants.append(mate)
    session.flush()
    session.expire_all()
    assert ra.export_locked and not ra.changes_locked
    return ra, booker, mate


def test_booker_can_still_edit_the_room(session, post_request, monkeypatch, exported):
    ra, booker, mate = exported
    monkeypatch.setattr(post_request, '_viewer_attendee', lambda s: booker)

    with pytest.raises(HTTPRedirect):
        _handler('save_special_requests')(session, assignment_id=ra.id, special_requests='Late checkout')
    with pytest.raises(HTTPRedirect):
        _handler('remove_occupant')(session, assignment_id=ra.id, occupant_attendee_id=mate.id)

    session.expire_all()
    assert ra.special_requests == 'Late checkout'
    assert mate not in ra.occupants


def test_booker_can_still_change_the_card(session, post_request, monkeypatch, exported):
    from uber.site_sections.hotel_lottery import _secure_flow_assignment

    ra, booker, _ = exported
    monkeypatch.setattr(post_request, '_viewer_attendee', lambda s: booker)
    monkeypatch.setattr(post_request, '_can_view_as_attendee', lambda s, attendee_id: True)

    with pytest.raises(HTTPRedirect):
        _handler('save_billing_address')(session, assignment_id=ra.id, city='Baltimore')
    session.expire_all()
    assert ra.city == 'Baltimore'
    assert _secure_flow_assignment(session, ra.id) == (ra, None)


def test_roommate_can_leave(session, post_request, monkeypatch, exported):
    ra, _, mate = exported
    monkeypatch.setattr(post_request, '_viewer_attendee', lambda s: mate)

    with pytest.raises(HTTPRedirect):
        _handler('leave_room')(session, assignment_id=ra.id)

    session.expire_all()
    assert mate not in ra.occupants


def test_pages_offer_the_edit_controls(session, post_request, exported):
    from uber.site_sections.hotel_lottery import _render_room_detail

    ra, booker, _ = exported
    ctx = _render_room_detail(session, ra.id, booker.id, '')
    ctx['c'] = c
    html = JinjaEnv.env().get_template('hotel_lottery/room.html').render(ctx)

    for shown in ('action="edit_room"', 'action="remove_occupant"', 'action="invite_email"',
                  'action="make_room_leader"', 'decline?', 'still make changes here',
                  'secure_room?assignment_id', 'action="save_billing_address"'):
        assert shown in html
    assert 'Contact the hotel' not in html
    assert 'decline?' in _render_rooms_list(session, booker)
