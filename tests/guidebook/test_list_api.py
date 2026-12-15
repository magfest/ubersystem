import base64
import uuid

import pytest
from sqlalchemy import event

from uber.config import c
from uber.models import Group, GuestGroup, MITSGame, MITSTeam, Session
from uber.utils import GuidebookUtils

from .helpers import AFTER, BEFORE, _file, _game, _guest, _mark_synced, _stamp


def _items(session):
    return {item['id']: item for item in GuidebookUtils.guidebook_list_items(session)}


def _band(session):
    group = _stamp(Group(name=f'Band {uuid.uuid4().hex[:8]}'), BEFORE)
    band = _stamp(GuestGroup(group=group, group_type=c.BAND), BEFORE)
    session.add_all([group, band])
    session.flush()
    return band


def _dealer(session, status):
    dealer = _stamp(Group(name=f'Dealer {uuid.uuid4().hex[:8]}', is_dealer=True, status=status), BEFORE)
    session.add(dealer)
    session.flush()
    return dealer


def test_items_cover_every_qualifying_record(session):
    guest, _ = _guest(session)
    band = _band(session)
    mivs = _game(session)
    retro = _game(session)
    retro.showcase_type = c.INDIE_RETRO
    approved = _dealer(session, c.APPROVED)
    unapproved = _dealer(session, c.UNAPPROVED)
    session.flush()

    items = _items(session)
    ours = {i: items[i]['category'] for i in (guest.id, band.id, mivs.id, retro.id, approved.id)}
    assert ours == {guest.id: 'guest', band.id: 'band', mivs.id: 'mivs', retro.id: 'indie_retro',
                    approved.id: 'dealer'}
    assert unapproved.id not in items


def test_guest_raw_name_keeps_bracket_tag(session):
    guest, _ = _guest(session)
    guest.group.name = '[GB:NOPUB] Test Band'
    session.flush()

    item = _items(session)[guest.id]
    assert item['raw_name'] == '[GB:NOPUB] Test Band'
    assert item['current']['guidebook_name'] == 'Test Band'


def test_guest_header_comes_from_bio(session):
    guest, bio = _guest(session)
    header = _file(session, bio, 'GuestBio', 'guidebook_header', BEFORE, extension='jpg')

    item = _items(session)[guest.id]
    assert item['header']['file_id'] == header.id
    assert item['header']['extension'] == 'jpg'
    assert item['header']['last_updated'].endswith('+00:00')
    assert item['thumbnail'] is None


def test_unsynced_record_has_null_snapshot(session):
    guest, _ = _guest(session)

    item = _items(session)[guest.id]
    assert item['approved'] is None
    assert item['synced_at'] is None


def test_synced_record_reports_snapshot_with_offset(session):
    guest, _ = _guest(session)
    _mark_synced(guest)
    session.flush()

    item = _items(session)[guest.id]
    assert item['approved'] == guest.guidebook_data
    assert item['synced_at'].endswith('+00:00')


def test_items_issue_bounded_queries(session):
    for _ in range(30):
        guest, bio = _guest(session)
        _file(session, bio, 'GuestBio', 'guidebook_header', BEFORE)
    session.expire_all()

    statements = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(Session.engine, 'before_cursor_execute', count)
    try:
        GuidebookUtils.guidebook_list_items(session)
    finally:
        event.remove(Session.engine, 'before_cursor_execute', count)
    assert len(statements) < 20, "\n".join(" ".join(s.split())[-110:] for s in statements)


def test_unmapped_showcase_type_is_skipped(session, caplog, monkeypatch):
    good = _game(session)
    odd = _game(session)
    odd.showcase_type = c.INDIE_RETRO
    session.flush()
    # The column only stores configured types, so simulate a type the category map does not know.
    monkeypatch.setattr(c, 'INDIE_RETRO', -1)

    items = _items(session)
    assert good.id in items
    assert odd.id not in items
    assert any(odd.id in r.getMessage() for r in caplog.records)


def _image(session, parent, model_name, flag, when, tmp_path, data=b'\x89PNGdata', content_type='image/png'):
    file = _file(session, parent, model_name, flag, when)
    path = tmp_path / f'{file.id}.png'
    path.write_bytes(data)
    file.filepath = str(path)
    file.content_type = content_type
    session.flush()
    return file


def test_image_returns_current_bio_header(session, tmp_path):
    guest, bio = _guest(session)
    header = _image(session, bio, 'GuestBio', 'guidebook_header', BEFORE, tmp_path)

    result = GuidebookUtils.guidebook_list_image(session, header.id)
    assert base64.b64decode(result['data']) == b'\x89PNGdata'
    assert result['content_type'] == 'image/png'


def test_image_refuses_unflagged_file(session, tmp_path):
    guest, bio = _guest(session)
    other = _image(session, bio, 'GuestBio', 'w9_form', BEFORE, tmp_path)

    assert GuidebookUtils.guidebook_list_image(session, other.id) == {'success': False, 'reason': 'not_found'}


def test_image_refuses_file_of_unqualified_record(session, tmp_path):
    dealer = _dealer(session, c.UNAPPROVED)
    header = _image(session, dealer, 'Group', 'guidebook_header', BEFORE, tmp_path)

    assert GuidebookUtils.guidebook_list_image(session, header.id) == {'success': False, 'reason': 'not_found'}


def test_image_refuses_superseded_file(session, tmp_path):
    guest, bio = _guest(session)
    older = _image(session, bio, 'GuestBio', 'guidebook_header', BEFORE, tmp_path)
    newer = _image(session, bio, 'GuestBio', 'guidebook_header', AFTER, tmp_path)

    assert GuidebookUtils.guidebook_list_image(session, older.id) == {'success': False, 'reason': 'not_found'}
    assert GuidebookUtils.guidebook_list_image(session, newer.id)['content_type'] == 'image/png'


def test_image_refuses_malformed_and_unknown_ids(session):
    for bad in ('not-a-uuid', '', str(uuid.uuid4())):
        assert GuidebookUtils.guidebook_list_image(session, bad) == {'success': False, 'reason': 'not_found'}


def test_image_refuses_missing_file_on_disk(session, tmp_path):
    guest, bio = _guest(session)
    header = _image(session, bio, 'GuestBio', 'guidebook_header', BEFORE, tmp_path)
    header.filepath = str(tmp_path / 'gone.png')
    session.flush()

    assert GuidebookUtils.guidebook_list_image(session, header.id) == {'success': False, 'reason': 'not_found'}


def test_newest_file_tie_goes_to_higher_id(session):
    guest, bio = _guest(session)
    a = _file(session, bio, 'GuestBio', 'guidebook_header', BEFORE)
    b = _file(session, bio, 'GuestBio', 'guidebook_header', BEFORE)
    expected = max(a.id, b.id)

    assert GuidebookUtils.newest_guidebook_files([a, b])['guidebook_header'].id == expected
    assert GuidebookUtils.newest_guidebook_files([b, a])['guidebook_header'].id == expected


@pytest.fixture(autouse=True)
def flush_instead_of_commit(session, monkeypatch):
    # The mark method commits; the fixture only rolls back, so keep test rows out of the database.
    monkeypatch.setattr(session, 'commit', session.flush)


def _synced_guest(session):
    guest, bio = _guest(session)
    _mark_synced(guest)
    session.flush()
    # Reload so last_synced is the tracked column type, as it is on a record read from the database.
    session.expire_all()
    return guest, bio


def test_mark_writes_snapshot(session):
    guest, _ = _synced_guest(session)
    guest.last_synced = {}
    session.flush()
    session.expire_all()
    expected = guest.guidebook_data
    updated = guest.last_updated

    result = GuidebookUtils.mark_guidebook_list_item_synced(session, 'guest', guest.id, expected)
    assert result == {'success': True}
    session.refresh(guest)
    assert guest.last_synced['data']['guidebook'] == expected
    assert 'guidebook' in guest.last_synced
    assert guest.last_updated == updated


def _assert_refused(session, record, reason, category, record_id, expected):
    before = dict(record.last_synced)
    result = GuidebookUtils.mark_guidebook_list_item_synced(session, category, record_id, expected)
    assert result == {'success': False, 'reason': reason}
    assert record not in session.dirty
    session.refresh(record)
    assert dict(record.last_synced) == before


def test_mark_refuses_changed(session):
    guest, _ = _synced_guest(session)
    expected = dict(guest.guidebook_data, guidebook_desc='stale')

    _assert_refused(session, guest, 'changed', 'guest', guest.id, expected)


def test_mark_checks_changed_before_image_pending(session):
    guest, bio = _synced_guest(session)
    _file(session, bio, 'GuestBio', 'guidebook_header', AFTER)
    expected = dict(guest.guidebook_data, guidebook_desc='stale')

    _assert_refused(session, guest, 'changed', 'guest', guest.id, expected)


def test_mark_refuses_wrong_category(session):
    game = _game(session)
    game.showcase_type = c.INDIE_RETRO
    session.flush()
    session.expire_all()

    for category in ('mivs', 'nonsense', 'guest'):
        _assert_refused(session, game, 'not_found', category, game.id, game.guidebook_data)


def test_mark_canonicalizes_uuid(session):
    guest, _ = _synced_guest(session)

    _assert_refused(session, guest, 'not_found', 'guest', 'not-a-uuid', guest.guidebook_data)
    result = GuidebookUtils.mark_guidebook_list_item_synced(
        session, 'guest', f'urn:uuid:{guest.id}', guest.guidebook_data)
    assert result == {'success': True}


def test_image_refuses_non_uuid_forms(session):
    assert GuidebookUtils.guidebook_list_image(session, 'urn:uuid:nope') == {'success': False, 'reason': 'not_found'}


def test_mark_refuses_image_newer_than_sync(session):
    guest, bio = _synced_guest(session)
    _file(session, bio, 'GuestBio', 'guidebook_header', AFTER)

    _assert_refused(session, guest, 'image_pending', 'guest', guest.id, guest.guidebook_data)


def test_mark_refuses_image_on_never_synced(session):
    guest, bio = _guest(session)
    _file(session, bio, 'GuestBio', 'guidebook_header', BEFORE)

    _assert_refused(session, guest, 'image_pending', 'guest', guest.id, guest.guidebook_data)


def test_mark_allows_approved_image(session):
    guest, bio = _synced_guest(session)
    _file(session, bio, 'GuestBio', 'guidebook_header', BEFORE)

    result = GuidebookUtils.mark_guidebook_list_item_synced(session, 'guest', guest.id, guest.guidebook_data)
    assert result == {'success': True}


def test_mark_succeeds_for_approved_dealer(session):
    dealer = _dealer(session, c.APPROVED)
    session.expire_all()

    result = GuidebookUtils.mark_guidebook_list_item_synced(session, 'dealer', dealer.id, dealer.guidebook_data)
    assert result == {'success': True}
    assert dealer.last_synced['data']['guidebook'] == dealer.guidebook_data


def test_mark_succeeds_for_accepted_mits_game(session):
    team = _stamp(MITSTeam(name='Team', status=c.ACCEPTED), BEFORE)
    game = _stamp(MITSGame(team=team, name='Game'), BEFORE)
    session.add_all([team, game])
    session.flush()
    session.expire_all()

    result = GuidebookUtils.mark_guidebook_list_item_synced(session, 'mits', game.id, game.guidebook_data)
    assert result == {'success': True}
    assert game.last_synced['data']['guidebook'] == game.guidebook_data
