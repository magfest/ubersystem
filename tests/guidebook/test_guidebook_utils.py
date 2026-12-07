from uber.models import GuestBio, IndieGame
from uber.utils import GuidebookUtils

from .helpers import AFTER, BEFORE, _file, _game, _guest, _mark_synced, _stamp


def test_guest_images_read_from_bio(session):
    guest, bio = _guest(session)
    bio_header = _file(session, bio, 'GuestBio', 'guidebook_header', BEFORE)
    assert GuidebookUtils.get_guidebook_images(session, guest)[0][1].id == bio_header.id


def test_newest_file_per_flag_wins(session):
    guest, bio = _guest(session)
    older = _file(session, bio, 'GuestBio', 'guidebook_header', BEFORE)
    newer = _file(session, bio, 'GuestBio', 'guidebook_header', AFTER)
    thumb = _file(session, bio, 'GuestBio', 'guidebook_thumbnail', BEFORE)
    newest = GuidebookUtils.newest_guidebook_files([older, newer, thumb])
    assert newest['guidebook_header'].id == newer.id
    assert newest['guidebook_thumbnail'].id == thumb.id
    assert GuidebookUtils.newest_guidebook_files([older]).keys() == {'guidebook_header'}


def test_bio_text_edit_makes_guest_stale(session):
    guest, bio = _guest(session, desc='Old text')
    _mark_synced(guest)
    bio.desc = 'New text'
    _stamp(bio, AFTER)
    session.flush()
    assert guest in GuidebookUtils.get_changed_models(session)[0]['Guest']


def test_bio_image_upload_makes_guest_stale(session):
    guest, bio = _guest(session)
    _mark_synced(guest)
    _file(session, bio, 'GuestBio', 'guidebook_header', AFTER)
    cl_updates, _, image_updates = GuidebookUtils.get_changed_models(session)
    assert guest in cl_updates['Guest']
    assert 'guidebook_header' in image_updates[guest.id]


def test_guest_with_new_text_and_images_listed_once(session):
    guest, bio = _guest(session, desc='Old text')
    _mark_synced(guest)
    bio.desc = 'New text'
    _stamp(bio, AFTER)
    _file(session, bio, 'GuestBio', 'guidebook_header', AFTER)
    _file(session, bio, 'GuestBio', 'guidebook_thumbnail', AFTER)
    cl_updates, _, image_updates = GuidebookUtils.get_changed_models(session)
    assert cl_updates['Guest'].count(guest) == 1
    assert image_updates[guest.id] == ['guidebook_header', 'guidebook_thumbnail']


def test_game_image_upload_makes_game_stale(session):
    game = _game(session)
    _mark_synced(game)
    _file(session, game, 'IndieGame', 'guidebook_thumbnail', AFTER)
    assert game in GuidebookUtils.get_changed_models(session)[0]['MIVS']


def test_synced_guest_with_old_bio_not_stale(session):
    guest, bio = _guest(session)
    _file(session, bio, 'GuestBio', 'guidebook_header', BEFORE)
    _mark_synced(guest)
    assert guest not in GuidebookUtils.get_changed_models(session)[0]['Guest']


def test_never_synced_guest_is_stale(session):
    guest, _ = _guest(session)
    assert guest in GuidebookUtils.get_changed_models(session)[0]['Guest']


def test_auto_sync_setting_defaults_off():
    from uber.config import c
    assert c.GUIDEBOOK_AUTO_SYNC is False
