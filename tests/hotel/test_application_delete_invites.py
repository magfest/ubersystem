"""Deleting a lottery application (as a badge transfer does) must release the
room-guest invites it sent instead of tripping the invited_by foreign key."""

import pytest

from uber.config import c

from tests.hotel.factories import make_application, make_assignment, make_attendee


def _invite(session, leader_app, status=c.INVITE_PENDING, token='tok'):
    guest_app = make_application(
        session, make_attendee(session), status=c.PARTIAL, entry_type=c.GROUP_ENTRY,
        invited_by_id=leader_app.id, invite_status=status, invite_token=token)
    session.flush()
    return guest_app


def test_deleting_an_application_cancels_its_pending_invites(session):
    leader_app = make_application(session, make_attendee(session), room_group_name='Group')
    guest_app = _invite(session, leader_app)

    session.delete(leader_app)
    session.flush()
    session.refresh(guest_app)

    assert guest_app.invited_by_id is None
    assert guest_app.invite_token == ''
    assert guest_app.invite_status == c.INVITE_CANCELLED


@pytest.mark.parametrize('status', [c.INVITE_ACCEPTED, c.INVITE_EXPIRED])
def test_deleting_an_application_keeps_settled_invite_statuses(session, status):
    leader_app = make_application(session, make_attendee(session), room_group_name='Group')
    guest_app = _invite(session, leader_app, status=status, token='')

    session.delete(leader_app)
    session.flush()
    session.refresh(guest_app)

    assert guest_app.invited_by_id is None
    assert guest_app.invite_status == status


def test_deleting_an_application_leaves_other_invites_alone(session):
    leader_app = make_application(session, make_attendee(session), room_group_name='Group')
    other_leader = make_application(session, make_attendee(session), room_group_name='Other')
    _invite(session, leader_app, token='tok-a')
    other_guest = _invite(session, other_leader, token='tok-b')

    session.delete(leader_app)
    session.flush()
    session.refresh(other_guest)

    assert other_guest.invited_by_id == other_leader.id
    assert other_guest.invite_token == 'tok-b'
    assert other_guest.invite_status == c.INVITE_PENDING


def test_badge_transfer_succeeds_when_old_badge_sent_invites(session, post_request, monkeypatch):
    import inspect

    import uber.site_sections.preregistration as prereg
    from uber.errors import HTTPRedirect
    from uber.models import Attendee
    from uber.models.hotel import LotteryApplication

    old = make_attendee(session)
    make_attendee(session, badge_status=c.PENDING_STATUS, transfer_code='XFERTEST')
    leader_app = make_application(session, old, room_group_name='Group')
    leader_app_id = leader_app.id
    guest_app = _invite(session, leader_app)

    monkeypatch.setattr(Attendee, 'is_transferable', True)
    monkeypatch.setattr(prereg.EmailService, 'queue_email', lambda *a, **k: None)

    handler = inspect.unwrap(prereg.Root.complete_badge_transfer)
    with pytest.raises(HTTPRedirect) as redirect:
        handler(prereg.Root(), session, id=old.id, code='XFERTEST')

    assert 'Badge%20transferred' in str(redirect.value)
    assert session.query(LotteryApplication).filter_by(id=leader_app_id).first() is None
    session.refresh(guest_app)
    assert guest_app.invited_by_id is None
    assert guest_app.invite_status == c.INVITE_CANCELLED


def _transfer(session, monkeypatch, old):
    import inspect

    import uber.site_sections.preregistration as prereg
    from uber.errors import HTTPRedirect
    from uber.models import Attendee

    make_attendee(session, badge_status=c.PENDING_STATUS, transfer_code='XFERROOM')
    monkeypatch.setattr(Attendee, 'is_transferable', True)
    monkeypatch.setattr(prereg.EmailService, 'queue_email', lambda *a, **k: None)
    handler = inspect.unwrap(prereg.Root.complete_badge_transfer)
    with pytest.raises(HTTPRedirect) as redirect:
        handler(prereg.Root(), session, id=old.id, code='XFERROOM')
    return str(redirect.value)


def test_deleting_an_application_unlinks_its_room_assignments(session, no_cherrypy_session):
    attendee = make_attendee(session)
    app = make_application(session, attendee, status=c.CANCELLED)
    ra = make_assignment(session, attendee, status=c.CANCELLED, lottery_application_id=app.id)
    session.flush()

    session.delete(app)
    session.flush()
    session.refresh(ra)

    assert ra.lottery_application_id is None
    assert ra.attendee_id == attendee.id
    assert ra.status == c.CANCELLED


def test_badge_transfer_succeeds_with_a_cancelled_room(session, post_request, monkeypatch):
    from uber.models.hotel import LotteryApplication

    old = make_attendee(session)
    app = make_application(session, old, status=c.CANCELLED)
    app_id = app.id
    ra = make_assignment(session, old, status=c.CANCELLED, lottery_application_id=app.id)
    session.flush()

    assert 'Badge%20transferred' in _transfer(session, monkeypatch, old)
    assert session.query(LotteryApplication).filter_by(id=app_id).first() is None
    session.refresh(ra)
    assert ra.lottery_application_id is None


@pytest.mark.parametrize('status', [c.ASSIGNED, c.SECURED])
def test_badge_transfer_refused_while_entry_holds_a_live_room(session, post_request, monkeypatch, status):
    old = make_attendee(session)
    app = make_application(session, old, status=c.AWARDED)
    ra = make_assignment(session, old, status=status, lottery_application_id=app.id)
    session.flush()

    assert 'Before%20you%20can%20transfer' in _transfer(session, monkeypatch, old)
    session.refresh(old)
    session.refresh(ra)
    assert old.badge_status == c.COMPLETED_STATUS
    assert ra.lottery_application_id == app.id


def test_deleting_a_group_leader_application_detaches_members(session):
    leader_app = make_application(session, make_attendee(session), room_group_name='Group')
    member_app = make_application(session, make_attendee(session), entry_type=c.GROUP_ENTRY,
                                  parent_application_id=leader_app.id)
    session.flush()

    session.delete(leader_app)
    session.flush()
    session.refresh(member_app)

    assert member_app.parent_application_id is None
