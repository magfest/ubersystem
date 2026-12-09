"""uber.hotel.assignment_log: the audit log on a room's edit page."""
import json
from datetime import timedelta

from uber.config import c
from uber.hotel.assignment_log import assignment_audit_log
from uber.hotel.exports import backfill_export_assignment_ids, store_export_file
from uber.models.hotel import HotelExportLog, HotelImportFile
from uber.models.tracking import Tracking

from tests.hotel.factories import N, make_assignment, make_attendee, make_hotel, make_inventory


def _room(session):
    hotel = make_hotel(session)
    inv = make_inventory(session, hotel, name='Kings')
    ra = make_assignment(session, make_attendee(session), inventory=inv, check_in=N[1], check_out=N[3])
    session.flush()
    return hotel, inv, ra


def _track(session, ra, when, data, action=None):
    session.add(Tracking(model='RoomAssignment', fk_id=ra.id, when=when, who='Tester', which=repr(ra),
                         data=data, action=action or c.UPDATED))
    session.flush()


def _export(session, hotel, rooms, when, name='rooms.json'):
    raw = json.dumps({'bookings': [{'assignment_id': ra.id, 'guests': []} for ra in rooms]}).encode()
    entry = store_export_file(session, hotel, raw, name, 'application/json', source='api')
    entry.exported_at = when
    session.flush()
    return entry


def _own(log, kind):
    return [e for e in log if e['kind'] == kind]


def test_changes_exports_and_imports_are_merged_newest_first(session):
    hotel, inv, ra = _room(session)
    other = make_assignment(session, make_attendee(session), inventory=inv, check_in=N[1], check_out=N[3])
    session.flush()
    base = ra.created + timedelta(hours=1)

    export = _export(session, hotel, [ra, other], base)
    _export(session, hotel, [other], base + timedelta(minutes=30), name='other.json')
    session.add(HotelImportFile(
        hotel_id=hotel.id, filename='back.csv', source='portal', uploaded_at=base + timedelta(hours=1),
        applied_from=base + timedelta(hours=2), applied_to=base + timedelta(hours=2, seconds=5),
        status='processed', parsed_rows=[{'index': 0, 'status': 'matched', 'assignment_ids': [ra.id]}]))
    _track(session, ra, base + timedelta(hours=2, seconds=1), "hotel_confirmation_number='None -> 'ABC123''")
    _track(session, ra, base + timedelta(hours=3),
           f"special_requests='None -> 'Low floor'', inventory_id='None -> '{inv.id}'', "
           "last_modified_at='None -> datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=<UTC>)'")

    log = [e for e in assignment_audit_log(session, ra) if e['at'] >= base]

    assert [e['kind'] for e in log] == ['change', 'change', 'import', 'export']
    assert log[3]['entry'].id == export.id
    assert log[2]['entry'].filename == 'back.csv' and log[2]['status'] == 'processed'
    # The change inside the import's window is credited to the file.
    assert log[1]['import_file'].id == log[2]['entry'].id
    assert log[1]['changes'] == [('Hotel confirmation #', '(empty)', 'ABC123')]
    assert log[0]['import_file'] is None
    # Bookkeeping is dropped and ids are shown as names.
    assert ('Special requests', '(empty)', 'Low floor') in log[0]['changes']
    block = dict((f, new) for f, old, new in log[0]['changes'])['Room block']
    assert 'Kings' in block and inv.id not in block
    assert len(log[0]['changes']) == 2


def test_repeat_exports_collapse_to_the_first(session):
    hotel, inv, ra = _room(session)
    base = ra.created + timedelta(hours=1)
    first = _export(session, hotel, [ra], base)
    _export(session, hotel, [ra], base + timedelta(hours=1))
    _export(session, hotel, [ra], base + timedelta(hours=2))
    _track(session, ra, base + timedelta(hours=3), "room_number='None -> '301''")
    after = _export(session, hotel, [ra], base + timedelta(hours=4))

    exports = _own(assignment_audit_log(session, ra), 'export')

    assert [e['entry'].id for e in exports] == [after.id, first.id]
    assert 'repeats' not in exports[0]
    assert exports[1]['repeats'] == 2 and exports[1]['latest'] == base + timedelta(hours=2)


def test_older_exports_are_backfilled_outside_the_page(session, tmp_path):
    hotel, inv, ra = _room(session)
    entry = _export(session, hotel, [ra], ra.created + timedelta(hours=1))
    gone = _export(session, hotel, [ra], ra.created + timedelta(hours=2), name='gone.json')
    entry.assignment_ids = gone.assignment_ids = None
    gone.filepath = str(tmp_path / 'not-on-this-pod.json')
    session.flush()

    assert _own(assignment_audit_log(session, ra), 'export') == []
    assert session.query(HotelExportLog).get(entry.id).assignment_ids is None

    assert backfill_export_assignment_ids(session) == 1
    session.flush()

    assert [e['entry'].id for e in _own(assignment_audit_log(session, ra), 'export')] == [entry.id]
    # A file this worker cannot see is retried later rather than recorded as empty.
    assert gone.assignment_ids is None


def test_roommates_are_named_and_card_tokens_hidden(session):
    hotel, inv, ra = _room(session)
    base = ra.created + timedelta(hours=1)
    _track(session, ra, base, '<Attendee Sam Roomie> id=abc; <RoomAssignment>', action=c.ITEM_ADDED)
    _track(session, ra, base + timedelta(minutes=1), "cc_token='None -> 'tok_secret''")

    log = [e for e in assignment_audit_log(session, ra) if e['at'] >= base]

    assert log[0]['changes'] == [('Card token', '(empty)', '(hidden)')]
    assert log[1]['action'] == 'roommate added' and log[1]['detail'] == '<Attendee Sam Roomie>'
