"""Deleting a transferred badge's lottery entry when it leads or belongs to a group."""
import pytest

from uber.config import c
from uber.models.hotel import LotteryApplication

from tests.hotel.factories import make_application, make_attendee


@pytest.fixture
def emails(post_request, monkeypatch):
    sent = []
    monkeypatch.setattr(post_request.EmailService, 'queue_email',
                        lambda session, ident, to_model=None, **kwargs: sent.append((ident, to_model)))
    return sent


def _member(session, leader_app, **overrides):
    params = dict(status=c.COMPLETE, entry_type=c.GROUP_ENTRY, parent_application_id=leader_app.id)
    params.update(overrides)
    return make_application(session, make_attendee(session, 'Mia', 'Member'), **params)


def _exists(session, app_id):
    return session.query(LotteryApplication).filter_by(id=app_id).count() == 1


def test_transferring_a_leader_disbands_the_group(session, post_request, emails):
    leader_app = make_application(session, make_attendee(session, 'Lee', 'Leader'), room_group_name='Lee Group')
    leader_id = leader_app.id
    joined = _member(session, leader_app)
    invited = _member(session, leader_app, invited_by_id=leader_app.id, invite_status=c.INVITE_ACCEPTED)
    pending = make_application(session, make_attendee(session, 'Pat', 'Pending'), status=c.PARTIAL,
                               invited_by_id=leader_app.id, invite_status=c.INVITE_PENDING, invite_token='tok-1')
    session.refresh(leader_app)

    post_request.delete_transferred_entry(session, leader_app)
    session.flush()
    session.expire_all()

    assert not _exists(session, leader_id)
    for member in (joined, invited):
        assert member.parent_application_id is None
        assert member.entry_type != c.GROUP_ENTRY
        assert member.invited_by_id is None
    assert pending.invite_status == c.INVITE_CANCELLED
    assert pending.invite_token == ''
    assert sorted(emails, key=lambda e: e[1].id) == sorted(
        [('hotel_lottery_group_removed', joined), ('hotel_lottery_group_removed', invited)], key=lambda e: e[1].id)


def test_transferring_a_member_leaves_the_group_intact(session, post_request, emails):
    leader_app = make_application(session, make_attendee(session, 'Lee', 'Leader'), room_group_name='Lee Group')
    staying = _member(session, leader_app)
    leaving = _member(session, leader_app, invited_by_id=leader_app.id, invite_status=c.INVITE_ACCEPTED)
    leaving_id = leaving.id

    post_request.delete_transferred_entry(session, leaving)
    session.flush()
    session.expire_all()

    assert not _exists(session, leaving_id)
    assert leader_app.room_group_name == 'Lee Group'
    assert staying.parent_application_id == leader_app.id
    assert emails == [('hotel_lottery_group_member_left', leader_app)]


def test_transferring_an_unnamed_parent_resets_its_members(session, post_request, emails):
    parent_app = make_application(session, make_attendee(session, 'Lee', 'Leader'), status=c.PARTIAL)
    parent_id = parent_app.id
    member = _member(session, parent_app)
    session.refresh(parent_app)

    post_request.delete_transferred_entry(session, parent_app)
    session.flush()
    session.expire_all()

    assert not _exists(session, parent_id)
    assert member.parent_application_id is None
    assert member.entry_type != c.GROUP_ENTRY
