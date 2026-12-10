"""uber.hotel.hotel_view: every export accounts for every room the hotel was sent."""
import inspect
import json
from datetime import date, datetime, timedelta

from pytz import UTC

from uber.config import c
from uber.hotel import mapping
from uber.hotel.exports import BOOKING_BASE_COLS, booking_export_data, render_booking_export, store_export_file
from uber.hotel.hotel_view import gone_rooms, unconfirmed_gone_rooms
from uber.models.hotel import RoomAssignment
from uber.models.tracking import Tracking

from tests.hotel.factories import make_assignment, make_attendee, make_hotel, make_inventory
from tests.hotel.test_exports_timeline import _api_call


def _room(session, hotel=None, **overrides):
    hotel = hotel or make_hotel(session)
    inv = make_inventory(session, hotel, name='Kings')
    ra = make_assignment(session, make_attendee(session, first='Bee', last='Lawhorn'), inventory=inv,
                         check_in=date(2027, 1, 7), check_out=date(2027, 1, 10), **overrides)
    session.flush()
    return hotel, ra


def _pull(session, monkeypatch, hotel):
    """The hotel portal's pull: {room id: booking}."""
    bookings = _api_call(session, monkeypatch, 'export_room_bookings', hotel=hotel.id)['bookings']
    return {b['assignment_id']: b for b in bookings}


def _delete(session, ra, when=None):
    """Delete a room as an admin page does: tracked, then gone."""
    room_id = str(ra.id)
    Tracking.track(session, c.DELETED, ra)
    session.flush()
    if when:
        session.query(Tracking).filter_by(fk_id=room_id, action=c.DELETED).update({'when': when})
    session.query(RoomAssignment).filter_by(id=room_id).delete(synchronize_session=False)
    session.expunge(ra)
    session.flush()
    return room_id


def test_every_room_the_hotel_was_sent_stays_in_its_exports(session, monkeypatch, no_cherrypy_session):
    hotel, deleted = _room(session, cc_token='tok_secret', cc_last_four='4242')
    _, expires = _room(session, hotel=hotel)
    _, moves = _room(session, hotel=hotel)
    _, stays = _room(session, hotel=hotel)
    first = _pull(session, monkeypatch, hotel)
    _, unsent = _room(session, hotel=hotel)

    expires.status = c.EXPIRED
    moves.inventory_id = make_inventory(session, make_hotel(session)).id
    session.flush()
    when = datetime.now(UTC) - timedelta(hours=1)
    deleted_id = _delete(session, deleted, when)
    unsent_id = _delete(session, unsent)

    second = _pull(session, monkeypatch, hotel)

    assert set(second) == set(first) and unsent_id not in second
    assert not second[str(stays.id)]['is_deleted']
    assert (second[str(expires.id)]['status'], second[str(expires.id)]['is_cancelled'],
            second[str(expires.id)]['is_deleted']) == ('Expired', True, False)
    for room_id in (deleted_id, str(moves.id)):
        b = second[room_id]
        assert (b['status'], b['is_cancelled'], b['is_deleted'], b['hotel_id']) == \
            ('Deleted', True, True, str(hotel.id))
    gone = second[deleted_id]
    assert (gone['legal_last_name'], gone['check_in_date'], gone['last_modified_at']) == \
        ('Lawhorn', '2027-01-07', when.isoformat())
    assert gone['cc_token'] is None and gone['cc_last_four'] == '4242'

    # Re-sending a deleted room changes nothing about it.
    assert _pull(session, monkeypatch, hotel)[deleted_id] == gone

    _, rows = booking_export_data(session, hotel.id)
    status = BOOKING_BASE_COLS.index('status')
    by_id = {row[0]: row for row in rows}
    assert set(by_id) == set(second)
    assert by_id[deleted_id][status] == 'Deleted' and by_id[str(moves.id)][status] == 'Deleted'


def test_a_room_last_sent_in_a_spreadsheet_keeps_its_guests(session):
    hotel, ra = _room(session)
    ra.occupants = [ra.attendee, make_attendee(session, first='Pat', last='Guest')]
    session.flush()
    _, name, content_type, raw = render_booking_export(session, hotel.id)
    store_export_file(session, hotel, raw, name, content_type, source='admin')
    room_id = _delete(session, ra)

    [gone] = gone_rooms(session, str(hotel.id))
    assert gone.assignment_id == room_id and gone.booking['legal_last_name'] == 'Lawhorn'
    assert [g['legal_last_name'] for g in gone.booking['guests']] == ['Guest']
    _, [row] = booking_export_data(session, hotel.id)
    assert row[BOOKING_BASE_COLS.index('status')] == 'Deleted' and 'Guest' in row[len(BOOKING_BASE_COLS):]


def test_a_gone_room_with_no_file_left_is_read_from_its_deletion(session, monkeypatch, no_cherrypy_session):
    import os
    from uber.models.hotel import HotelExportLog

    hotel, ra = _room(session, hotel_confirmation_number='74990460')
    inventory_id = ra.inventory_id
    _pull(session, monkeypatch, hotel)
    room_id = _delete(session, ra)
    for entry in session.query(HotelExportLog).filter_by(hotel_id=hotel.id):
        os.remove(entry.filepath)

    [gone] = gone_rooms(session, str(hotel.id))
    assert (gone.booking['hotel_confirmation_number'], gone.booking['check_in_date']) == ('74990460', '2027-01-07')
    assert gone.inventory_id == inventory_id and gone.hotel_number == '74990460'
    assert room_id in _pull(session, monkeypatch, hotel)


def test_a_gone_room_is_matched_by_its_id_or_numbers(session, monkeypatch, no_cherrypy_session):
    hotel, ra = _room(session, hotel_confirmation_number='74990460')
    _pull(session, monkeypatch, hotel)
    room_id = _delete(session, ra)

    for mapped in ({'match.assignment_id': room_id, 'attendee.email': 'nobody@example.com'},
                   {'assignment.hotel_confirmation_number': '74990460'}):
        found, status, _ = mapping.match_row_detail(session, mapped, hotel_id=str(hotel.id))
        assert (found, status) == ([], 'deleted')
        assert mapping.BookingIndex(session, hotel_id=str(hotel.id)).match(mapped)[0] == [room_id]

    # Another hotel was never sent it, so only the room ID finds it.
    other = str(make_hotel(session).id)
    assert mapping.match_row(session, {'match.assignment_id': room_id}, hotel_id=other)[1] == 'deleted'
    assert mapping.match_row(session, {'assignment.hotel_confirmation_number': '74990460'}, hotel_id=other)[1] \
        == 'unmatched'


def test_a_live_room_with_the_number_wins_over_a_gone_one(session, monkeypatch, no_cherrypy_session):
    hotel, gone = _room(session, hotel_confirmation_number='74990460')
    _pull(session, monkeypatch, hotel)
    _delete(session, gone)
    _, live = _room(session, hotel=hotel, hotel_confirmation_number='74990460')

    found, status = mapping.match_row(session, {'assignment.hotel_confirmation_number': '74990460'},
                                      hotel_id=str(hotel.id))
    assert (status, [r.id for r in found]) == ('matched', [live.id])


def test_review_counts_and_filters_deleted_rows(session, monkeypatch, no_cherrypy_session):
    from uber.hotel.imports import _store_file
    from uber.site_sections import hotel_lottery_admin

    hotel, ra = _room(session)
    _pull(session, monkeypatch, hotel)
    room_id = _delete(session, ra)
    raw = f'assignment_id,hotel_confirmation_number\n{room_id},74990460\n'.encode()
    record = _store_file(session, raw, 'back.csv', 'text/csv', hotel, 'admin', 'T')
    mapping.prepare_import_review(session, record, raw, 'back.csv')
    session.flush()

    assert (record.deleted_count, record.unmatched_count, record.row_count) == (1, 0, 1)
    review = inspect.unwrap(hotel_lottery_admin.Root.review_import)(
        hotel_lottery_admin.Root(), session, id=record.id, filter='deleted')
    assert review['counts']['deleted'] == 1
    [row] = review['rows']
    assert row['assignment'] is None and row['diff'] == []
    assert [room.assignment_id for room in row['deleted_rooms']] == [room_id]


def test_rooms_gone_without_a_hotel_number_are_listed(session, monkeypatch, no_cherrypy_session):
    hotel, unconfirmed = _room(session)
    _, confirmed = _room(session, hotel=hotel)
    _pull(session, monkeypatch, hotel)
    last = store_export_file(session, hotel, json.dumps({'bookings': [
        {'assignment_id': unconfirmed.id, 'guests': []}]}).encode(),
        'again.json', 'application/json', source='api')
    # Confirmed after it was last sent: its tracked deletion still knows.
    confirmed.hotel_confirmation_number = '74990460'
    session.flush()
    room_id = _delete(session, unconfirmed)
    _delete(session, confirmed)

    listed = [(g.assignment_id, g.last_export.id) for g in unconfirmed_gone_rooms(session)
              if g.hotel_id == str(hotel.id)]
    assert listed == [(room_id, last.id)]


# ---------------------------------------------------------------------------
# room IDs the hotel was never sent
# ---------------------------------------------------------------------------

def _review(session, hotel, csv_text):
    from uber.hotel.imports import _store_file
    from uber.site_sections import hotel_lottery_admin

    raw = csv_text.encode()
    record = _store_file(session, raw, 'back.csv', 'text/csv', hotel, 'admin', 'T')
    mapping.prepare_import_review(session, record, raw, 'back.csv')
    session.flush()
    return inspect.unwrap(hotel_lottery_admin.Root.review_import)(
        hotel_lottery_admin.Root(), session, id=record.id)['rows']


def test_a_tracked_deletion_the_hotel_was_never_sent_is_matched_by_room_id(session, no_cherrypy_session):
    when = datetime.now(UTC) - timedelta(days=1)
    hotel, ra = _room(session, hotel_confirmation_number='74990460')
    _, other = _room(session, hotel=hotel)
    room_id = _delete(session, ra, when)

    # The room ID wins over another room's email.
    found, status = mapping.match_row(session, {'match.assignment_id': room_id.upper(),
                                                'attendee.email': other.attendee.email}, hotel_id=str(hotel.id))
    assert (found, status) == ([], 'deleted')

    [row] = _review(session, hotel, f'assignment_id,hotel_confirmation_number\n{room_id},74990460\n')
    [room] = row['deleted_rooms']
    assert (room.assignment_id, room.last_export, room.removed_at, room.hotel_number) == \
        (room_id, None, when, '74990460')
    assert room.booking['legal_last_name'] == 'Lawhorn' and room.booking['check_in_date'] == '2027-01-07'
    assert 'room_context' not in row


def test_review_says_what_an_unknown_room_id_is(session, no_cherrypy_session):
    hotel, ra = _room(session)
    _, elsewhere = _room(session)
    _, bulk_deleted = _room(session, hotel=hotel)
    gone_id = str(bulk_deleted.id)
    session.add(Tracking(model='RoomAssignment', fk_id=gone_id, who='T', which='RA', action=c.UPDATED,
                         data="room_number='None -> '301''"))
    session.query(RoomAssignment).filter_by(id=gone_id).delete(synchronize_session=False)
    session.expunge(bulk_deleted)
    session.flush()
    nowhere = '00000000-0000-4000-8000-000000000000'

    rows = _review(session, hotel, 'assignment_id,hotel_confirmation_number\n' + ''.join(
        f'{room_id},H{i}\n' for i, room_id in enumerate((elsewhere.id, gone_id, nowhere, ra.id))))

    assert [r['status'] for r in rows] == ['unmatched'] * 3 + ['matched']
    assert rows[0]['room_context'] == ('room', elsewhere)
    assert rows[1]['room_context'] == ('history', gone_id)
    assert rows[2]['room_context'] == ('unknown', nowhere)
    assert 'room_context' not in rows[3]


def test_room_history_shows_what_is_left_of_a_deleted_room(session, no_cherrypy_session):
    import pytest
    from uber.errors import HTTPRedirect
    from uber.site_sections import hotel_lottery_admin

    history = lambda room_id: inspect.unwrap(hotel_lottery_admin.Root.room_history)(  # noqa: E731
        hotel_lottery_admin.Root(), session, id=room_id)
    hotel, ra = _room(session)
    attendee = ra.attendee
    _, live = _room(session)
    room_id = _delete(session, ra)

    page = history(room_id)
    assert page['room'].assignment_id == room_id and page['attendee'] == attendee
    assert page['audit_log'][0]['action'] == 'deleted'
    for room_id, where in ((str(live.id), 'edit_room_assignment'), ('00000000-0000-4000-8000-000000000000', 'rooms'),
                           ('nonsense', 'rooms')):
        with pytest.raises(HTTPRedirect) as redirect:
            history(room_id)
        assert where in str(redirect.value)
