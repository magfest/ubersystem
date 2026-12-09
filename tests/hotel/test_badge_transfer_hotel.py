"""What a badge transfer requires of, and does to, the badge's hotel rooms
and lottery entry."""

import inspect
from datetime import timedelta

import pytest

from uber.config import c
from uber.utils import localized_now

from tests.hotel.factories import make_application, make_assignment, make_attendee, make_run

HAND_OFF = "make a roommate the room leader or cancel your hotel room"


def _actions(attendee):
    return [action for _, action in attendee.hotel_transfer_blockers]


QUEUED = []


def _transfer(session, monkeypatch, old, recipient=None):
    import uber.site_sections.hotel_lottery as hotel_lottery
    import uber.site_sections.preregistration as prereg
    from uber.errors import HTTPRedirect
    from uber.models import Attendee

    if not recipient:
        make_attendee(session, badge_status=c.PENDING_STATUS, transfer_code='XFERHOTEL')
    monkeypatch.setattr(Attendee, 'is_transferable', True)
    del QUEUED[:]
    monkeypatch.setattr(hotel_lottery.EmailService, 'queue_email',
                        lambda session, ident, to_model=None, **k: QUEUED.append((ident, to_model, k.get('data'))))
    handler = inspect.unwrap(prereg.Root.complete_badge_transfer)
    with pytest.raises(HTTPRedirect) as redirect:
        handler(prereg.Root(), session, id=old.id, code='XFERHOTEL')
    return str(redirect.value)


# ---------------------------------------------------------------------------
# what blocks a transfer
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('status', [c.CANCELLED, c.EXPIRED])
def test_a_dead_room_does_not_block_a_transfer(session, no_cherrypy_session, status):
    attendee = make_attendee(session)
    app = make_application(session, attendee, status=c.CANCELLED)
    make_assignment(session, attendee, status=status, lottery_application_id=app.id)
    session.flush()

    assert attendee.hotel_transfer_blockers == []


def test_a_room_leader_must_hand_off_or_cancel(session, no_cherrypy_session):
    attendee = make_attendee(session)
    make_assignment(session, attendee,
                    deposit_cutoff_date=localized_now().date() + timedelta(days=3))
    session.flush()

    assert _actions(attendee) == [HAND_OFF]
    assert attendee.transferable_actions == [HAND_OFF]
    assert "they are the leader of a hotel room" in attendee.cannot_transfer_reason


def test_past_the_card_deadline_the_leader_must_cancel(session, no_cherrypy_session):
    attendee = make_attendee(session)
    make_assignment(session, attendee,
                    deposit_cutoff_date=localized_now().date() - timedelta(days=1))
    session.flush()

    assert _actions(attendee) == ["cancel your hotel room"]


def test_a_pending_award_blocks_only_through_its_entry(session, no_cherrypy_session):
    attendee = make_attendee(session)
    run = make_run(session, status=c.LOTTERY_PENDING)
    app = make_application(session, attendee, lottery_run_id=run.id)
    make_assignment(session, attendee, lottery_run_id=run.id, lottery_application_id=app.id)
    session.flush()

    assert _actions(attendee) == ["withdraw your hotel lottery entry"]

    app.status = c.WITHDRAWN
    session.flush()

    assert attendee.hotel_transfer_blockers == []


def test_transfer_drops_a_pending_award_the_attendee_never_saw(session, post_request, monkeypatch):
    from uber.models.hotel import RoomAssignment

    old = make_attendee(session)
    run = make_run(session, status=c.LOTTERY_PENDING)
    app = make_application(session, old, status=c.WITHDRAWN, lottery_run_id=run.id)
    ra_id = make_assignment(session, old, lottery_run_id=run.id, lottery_application_id=app.id).id
    session.flush()

    assert 'Badge%20transferred' in _transfer(session, monkeypatch, old)
    assert session.query(RoomAssignment).filter_by(id=ra_id).first() is None


def test_a_roommate_is_told_to_leave_and_warned_if_staff_override_it(session, no_cherrypy_session):
    booker = make_attendee(session, first='Room', last='Booker')
    roommate = make_attendee(session)
    ra = make_assignment(session, booker)
    ra.occupants.append(roommate)
    session.flush()

    assert roommate.transferable_actions == ["leave your hotel room"]
    assert roommate.hotel_transfer_losses == ["Your place in Room Booker's hotel room. They keep the room."]
    assert booker.transfer_action_notes == [
        f"Cancelling your hotel room cancels it for everyone staying in it ({roommate.full_name})."]


def test_an_entry_in_a_closed_lottery_is_named_as_a_loss(session, no_cherrypy_session):
    attendee = make_attendee(session)
    make_application(session, attendee)
    session.flush()

    assert attendee.hotel_transfer_losses == ["Your hotel lottery entry."]


def test_an_awarded_entry_stops_blocking_once_its_room_is_handed_off(session, no_cherrypy_session):
    old = make_attendee(session)
    app = make_application(session, old, status=c.AWARDED)
    make_assignment(session, make_attendee(session), lottery_application_id=app.id)
    session.flush()

    assert old.hotel_transfer_blockers == []


def test_occupying_someone_elses_room_does_not_block(session, no_cherrypy_session):
    roommate = make_attendee(session)
    ra = make_assignment(session, make_attendee(session))
    ra.occupants.append(roommate)
    session.flush()

    assert roommate.hotel_transfer_blockers == []


def test_transfer_refused_for_a_room_leader_even_when_forced_transferable(session, post_request, monkeypatch):
    old = make_attendee(session)
    ra = make_assignment(session, old)
    session.flush()

    result = _transfer(session, monkeypatch, old)

    assert 'Before%20you%20can%20transfer' in result and 'make%20a%20roommate' in result
    assert old.badge_status == c.COMPLETED_STATUS
    assert ra.attendee_id == old.id


# ---------------------------------------------------------------------------
# what a transfer cleans up
# ---------------------------------------------------------------------------

def test_transfer_removes_the_badge_from_rooms_it_occupies(session, post_request, monkeypatch):
    booker, old, other = (make_attendee(session) for _ in range(3))
    live = make_assignment(session, booker)
    dead = make_assignment(session, booker, status=c.CANCELLED)
    for ra in (live, dead):
        ra.occupants.extend([old, other])
    session.flush()

    assert 'Badge%20transferred' in _transfer(session, monkeypatch, old)
    session.refresh(live)
    session.refresh(dead)

    assert set(live.occupants) == {booker, other}
    assert live.attendee_id == booker.id and live.status == c.ASSIGNED
    assert old in dead.occupants
    left = [(to, data) for ident, to, data in QUEUED if ident == 'hotel_room_occupant_left']
    assert [to for to, _ in left] == [booker]
    assert left[0][1]['occupant_name'] == old.full_name and left[0][1]['transferred']


def test_transfer_passes_the_group_to_the_new_room_leader(session, post_request, monkeypatch):
    from uber.models.hotel import LotteryApplication

    old, heir, third = (make_attendee(session) for _ in range(3))
    old_app = make_application(session, old, status=c.AWARDED, room_group_name='Group')
    old_app_id = old_app.id
    heir_app = make_application(session, heir, entry_type=c.GROUP_ENTRY, parent_application_id=old_app.id)
    third_app = make_application(session, third, entry_type=c.GROUP_ENTRY, parent_application_id=old_app.id)
    # The room as make_room_leader leaves it: led by the heir, still linked to the old entry.
    ra = make_assignment(session, heir, lottery_application_id=old_app.id)
    ra.occupants.extend([old, third])
    session.flush()

    assert 'Badge%20transferred' in _transfer(session, monkeypatch, old)
    for obj in (ra, heir_app, third_app):
        session.refresh(obj)

    assert session.query(LotteryApplication).filter_by(id=old_app_id).first() is None
    assert ra.lottery_application_id == heir_app.id
    assert set(ra.occupants) == {heir, third}
    assert heir_app.parent_application_id is None
    assert heir_app.room_group_name == 'Group'
    assert heir_app.status == c.AWARDED
    assert third_app.parent_application_id == heir_app.id


def test_transfer_links_a_handed_off_room_to_a_non_member_leaders_entry(session, post_request, monkeypatch):
    old, new_leader = make_attendee(session), make_attendee(session)
    old_app = make_application(session, old, status=c.AWARDED)
    new_app = make_application(session, new_leader, status=c.COMPLETE)
    ra = make_assignment(session, new_leader, lottery_application_id=old_app.id)
    session.flush()

    assert 'Badge%20transferred' in _transfer(session, monkeypatch, old)
    session.refresh(ra)
    session.refresh(new_app)

    assert ra.lottery_application_id == new_app.id
    assert new_app.status == c.AWARDED


def test_transfer_disbands_a_group_with_no_room_to_inherit(session, post_request, monkeypatch):
    old, member = make_attendee(session), make_attendee(session)
    old_app = make_application(session, old, status=c.CANCELLED, room_group_name='Group')
    member_app = make_application(session, member, entry_type=c.GROUP_ENTRY,
                                  parent_application_id=old_app.id)
    session.flush()

    assert 'Badge%20transferred' in _transfer(session, monkeypatch, old)
    session.refresh(member_app)

    assert member_app.parent_application_id is None
    assert member_app.entry_type != c.GROUP_ENTRY


def test_recipient_gets_none_of_the_old_badges_hotel_details(session, post_request, monkeypatch):
    from uber.models.hotel import RoomAssignment

    booker = make_attendee(session)
    old = make_attendee(session, hotel_first_name='Legal', hotel_last_name='Name')
    make_application(session, old, status=c.CANCELLED)
    make_assignment(session, old, status=c.CANCELLED)
    shared = make_assignment(session, booker)
    shared.occupants.append(old)
    recipient = make_attendee(session, badge_status=c.PENDING_STATUS, transfer_code='XFERHOTEL',
                              hotel_first_name='Mine', hotel_last_name='Own')
    session.flush()

    assert 'Badge%20transferred' in _transfer(session, monkeypatch, old, recipient)
    session.refresh(recipient)

    assert (recipient.hotel_first_name, recipient.hotel_last_name) == ('Mine', 'Own')
    assert recipient.lottery_application is None
    assert recipient.room_assignments == [] and recipient.occupied_rooms == []
    assert session.query(RoomAssignment).filter_by(attendee_id=recipient.id).count() == 0


def test_recipient_keeps_their_own_address(session, post_request, monkeypatch):
    theirs = dict(address1='1 Old St', address2='Apt 2', city='Oldtown', region='MD', country='United States')
    mine = dict(address1='9 New Rd', address2='', city='Newville', region='VA', country='Canada')
    old = make_attendee(session, **theirs)
    recipient = make_attendee(session, badge_status=c.PENDING_STATUS, transfer_code='XFERHOTEL', **mine)
    session.flush()

    assert 'Badge%20transferred' in _transfer(session, monkeypatch, old, recipient)
    session.refresh(recipient)

    assert {attr: getattr(recipient, attr) for attr in mine} == mine


def test_roommates_are_emailed_when_their_room_ends(session, post_request, monkeypatch):
    import uber.hotel.service as service

    booker, roommate = make_attendee(session), make_attendee(session)
    ra = make_assignment(session, booker)
    ra.occupants.append(roommate)
    session.flush()
    sent = []
    monkeypatch.setattr(service, 'email_room_change',
                        lambda session, ident, to, ra, **data: sent.append((ident, to, data['reason'])))

    ra.status = c.EXPIRED
    session.flush()

    assert sent == [('hotel_room_cancelled_occupant', roommate, 'expired')]
