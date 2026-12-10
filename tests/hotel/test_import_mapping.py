"""Reading a hotel's room-list format: detection, mapping, matching, and the
one place an imported value becomes a booking value."""

import os
from datetime import date

import pytest

from uber.config import c
from uber.hotel import mapping
from uber.hotel.imports import parse_spreadsheet
from uber.models.hotel import RoomAssignment

from tests.hotel.factories import (make_application, make_assignment, make_attendee, make_hotel,
                                   make_inventory, make_room_type)


# A synthetic file in the shape of the room lists hotels actually send:
# real names and emails would be needless PII in the repo.
SAMPLE = os.path.join(os.path.dirname(__file__), 'fixtures', 'sample-room-list.xlsx')


def _sample_bytes():
    with open(SAMPLE, 'rb') as f:
        return f.read()


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------

def test_named_sheet_is_read(session):
    template = mapping.builtin_template()
    fields, rows, error = mapping.parse_with_template(
        _sample_bytes(), 'sample.xlsx', template)
    assert error is None
    assert rows, 'expected data rows'
    assert 'acknowledgement_number' in fields


def test_default_sheet_behavior_is_unchanged():
    """Existing callers pass no sheet name and must keep reading the active
    sheet."""
    raw = b'a,b\n1,2\n'
    fields, rows, error = parse_spreadsheet(raw, 'x.csv')
    assert error is None
    assert fields == ['a', 'b']
    assert rows == [{'a': '1', 'b': '2'}]


def test_header_row_is_xlsx_only():
    """CSV always treats its first line as the header, and header names are
    normalized (lowercased, spaces to underscores)."""
    raw = b'junk line\na,b\n1,2\n'
    fields, _rows, error = parse_spreadsheet(raw, 'x.csv', header_row=2)
    assert error is None
    assert fields == ['junk_line']


# ---------------------------------------------------------------------------
# detection
# ---------------------------------------------------------------------------

def test_the_sample_format_is_detected(session):
    fields, _rows, _error = mapping.parse_with_template(
        _sample_bytes(), 'sample.xlsx', None)
    template = mapping.detect_template(session, fields)
    assert template is not None
    assert template.name == 'Standard room list'


def test_an_unknown_layout_detects_nothing(session):
    assert mapping.detect_template(session, ['wibble', 'wobble']) is None


def test_a_bare_number_list_is_detected(session):
    template = mapping.detect_template(session, ['confirmation_num', 'hotel_confirmation_number'])
    assert template.name == 'Confirmation number list'


ROOM_LIST_HEADERS = ['Last Name', 'First Name', 'Email', 'Check-In', 'Checkout',
                     'Room Type', 'Attendee Type', 'Acknowledgement Number',
                     'Ext. Confirmation Number', 'Other Pay Description']


def _two_sheet_workbook():
    """An xlsx whose Room List sheet is deliberately not the active one."""
    import io

    from openpyxl import Workbook

    wb = Workbook()
    summary = wb.active
    summary.title = 'Summary'
    summary.append(['Totals', 'Nights'])
    summary.append([2, 6])
    rooms = wb.create_sheet('Room List')
    rooms.append(ROOM_LIST_HEADERS)
    rooms.append(['Example', 'Ada', 'ada.example@example.org', '2027-01-07',
                  '2027-01-10', 'Deluxe Guest Room', 'Attendee', 'ACK1',
                  '95555414', ''])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_detection_retries_the_other_sheets(session, no_cherrypy_session):
    """A workbook whose Room List sheet is not first must still detect and
    read the right sheet."""
    raw = _two_sheet_workbook()
    template = mapping.detect_upload_template(session, raw, 'rooms.xlsx')
    assert template is not None
    assert template.name == 'Standard room list'

    rows, error = mapping.build_rows(session, raw, 'rooms.xlsx', template)
    assert error is None
    assert len(rows) == 1
    assert rows[0]['mapped']['assignment.hotel_confirmation_number'] == 'ACK1'


# ---------------------------------------------------------------------------
# mapping
# ---------------------------------------------------------------------------

def test_sample_row_maps_to_our_fields(session):
    template = mapping.builtin_template()
    _fields, rows, _error = mapping.parse_with_template(
        _sample_bytes(), 'sample.xlsx', template)
    mapped = mapping.apply_maps(rows[0], template)

    assert mapped['assignment.hotel_confirmation_number'] == '3G07HMBV'
    assert mapped['attendee.email'] == 'ada.example@example.org'
    assert mapped['assignment.assigned_check_in_date'] == '2027-01-07'
    assert mapped['assignment.assigned_check_out_date'] == '2027-01-10'
    # The external confirmation number is the hotel's own, so we ignore it.
    assert 'ext._confirmation_number' not in mapped
    assert '95555414' not in str(mapped)


def test_enum_values_are_translated():
    template = mapping.builtin_template()
    template.column_map = {'pay': 'assignment.payment_type'}
    template.enum_map = {'assignment.payment_type': {'Room & Tax': 'masterbill'}}

    mapped = mapping.apply_maps({'pay': 'room & tax'}, template)
    assert mapped['assignment.payment_type'] == 'masterbill'


def test_a_date_format_is_honored():
    template = mapping.builtin_template()
    template.column_map = {'arrive': 'assignment.assigned_check_in_date'}
    template.format_map = {'assignment.assigned_check_in_date': '%m/%d/%Y'}

    mapped = mapping.apply_maps({'arrive': '01/07/2027'}, template)
    assert mapped['assignment.assigned_check_in_date'] == '2027-01-07'


# ---------------------------------------------------------------------------
# matching
# ---------------------------------------------------------------------------

def _booking(session, email='guest@example.com', **kwargs):
    hotel = kwargs.pop('hotel', None) or make_hotel(session)
    room_type = make_room_type(session, name=kwargs.pop('type_name', 'Deluxe'))
    inv = make_inventory(session, hotel, room_type=room_type)
    attendee = make_attendee(session)
    attendee.email = email
    ra = make_assignment(session, attendee=attendee, inventory=inv,
                         check_in=date(2027, 1, 7), check_out=date(2027, 1, 10))
    session.flush()
    return ra


def test_a_known_confirmation_number_matches_outright(session, no_cherrypy_session):
    ra = _booking(session)
    ra.hotel_confirmation_number = 'ABC123'
    session.flush()

    found, status = mapping.match_row(
        session, {'assignment.hotel_confirmation_number': 'ABC123'})
    assert status == 'matched'
    assert found[0].id == ra.id


def test_email_matches_when_there_is_no_number(session, no_cherrypy_session):
    ra = _booking(session, email='someone@example.com')
    found, status = mapping.match_row(session, {'attendee.email': 'someone@example.com'})
    assert status == 'matched'
    assert found[0].id == ra.id


def test_two_bookings_for_one_email_are_ambiguous(session, no_cherrypy_session):
    hotel = make_hotel(session)
    inv = make_inventory(session, hotel)
    attendee = make_attendee(session)
    attendee.email = 'twice@example.com'
    make_assignment(session, attendee=attendee, inventory=inv,
                    check_in=date(2027, 1, 7), check_out=date(2027, 1, 10))
    make_assignment(session, attendee=attendee, inventory=inv,
                    check_in=date(2027, 1, 8), check_out=date(2027, 1, 11))
    session.flush()

    found, status = mapping.match_row(session, {'attendee.email': 'twice@example.com'})
    assert status == 'ambiguous'
    assert len(found) == 2


def test_check_in_date_narrows_an_ambiguous_match(session, no_cherrypy_session):
    hotel = make_hotel(session)
    inv = make_inventory(session, hotel)
    attendee = make_attendee(session)
    attendee.email = 'narrow@example.com'
    first = make_assignment(session, attendee=attendee, inventory=inv,
                            check_in=date(2027, 1, 7), check_out=date(2027, 1, 10))
    make_assignment(session, attendee=attendee, inventory=inv,
                    check_in=date(2027, 1, 8), check_out=date(2027, 1, 11))
    session.flush()

    found, status = mapping.match_row(session, {
        'attendee.email': 'narrow@example.com',
        'assignment.assigned_check_in_date': '2027-01-07',
    })
    assert status == 'matched'
    assert found[0].id == first.id


def test_an_unknown_guest_is_unmatched(session, no_cherrypy_session):
    _booking(session)
    found, status = mapping.match_row(session, {'attendee.email': 'nobody@example.com'})
    assert status == 'unmatched'
    assert found == []


# ---------------------------------------------------------------------------
# diffing and writing
# ---------------------------------------------------------------------------

def test_diff_reports_only_real_differences(session, no_cherrypy_session):
    ra = _booking(session, email='diff@example.com')
    diff = mapping.diff_row(ra, {
        'attendee.email': 'diff@example.com',
        'assignment.assigned_check_out_date': '2027-01-11',
    })
    by_key = {d['key']: d for d in diff}
    # Guest email only identifies the booking; it is never offered as a change.
    assert 'attendee.email' not in by_key
    assert by_key['assignment.assigned_check_out_date']['changed'] is True


def test_sync_writes_the_imported_value(session, no_cherrypy_session):
    ra = _booking(session)
    ok, _message = mapping.sync_value(
        session, ra, 'assignment.assigned_check_out_date', '2027-01-12')
    assert ok
    assert ra.assigned_check_out_date == date(2027, 1, 12)


def test_sync_refuses_guest_email(session, no_cherrypy_session):
    ra = _booking(session, email='keep@example.com')
    ok, message = mapping.sync_value(session, ra, 'attendee.email', 'other@example.com')
    assert not ok
    assert 'cannot be synced' in message
    assert ra.attendee.email == 'keep@example.com'


def test_room_type_moves_the_booking_to_that_block(session, no_cherrypy_session):
    ra = _booking(session, type_name='Deluxe King')
    hotel_id = ra.inventory.hotel_id
    from uber.models.hotel import LotteryHotel
    suite = make_inventory(session, session.query(LotteryHotel).get(hotel_id),
                           room_type=make_room_type(session, name='Harbor Suite'))
    session.flush()

    # The loose match that narrows candidates is not a change.
    assert not mapping.diff_row(ra, {'match.room_type': 'king'})[0]['changed']
    assert mapping.diff_row(ra, {'match.room_type': 'Harbor Suite'})[0]['changed']

    ok, message = mapping.sync_value(session, ra, 'match.room_type', 'No Such Room')
    assert not ok and 'No room block' in message
    ok, _message = mapping.sync_value(session, ra, 'match.room_type', 'harbor suite')
    assert ok and ra.inventory_id == suite.id


def test_bulk_apply_writes_only_the_chosen_fields(session, no_cherrypy_session):
    from uber.hotel.imports import apply_fields

    ra = _booking(session, email='bulk@example.com')
    raw = _room_list_csv([{'email': 'bulk@example.com', 'acknowledgement_number': 'BULK1',
                           'check-in': '2027-01-06', 'checkout': '2027-01-11'}])
    record = _upload_for_review(session, raw)['record']

    result = apply_fields(session, record, ['assignment.assigned_check_out_date', 'attendee.email'])
    assert result['updated'] == 1
    assert ra.assigned_check_out_date == date(2027, 1, 11)
    assert ra.assigned_check_in_date == date(2027, 1, 7)
    assert not ra.hotel_confirmation_number


def test_sync_rejects_an_unreadable_date(session, no_cherrypy_session):
    ra = _booking(session)
    ok, message = mapping.sync_value(
        session, ra, 'assignment.assigned_check_in_date', 'not a date')
    assert not ok
    assert 'date' in message


def test_sync_rejects_an_unknown_payment_type(session, no_cherrypy_session):
    ra = _booking(session)
    ok, message = mapping.sync_value(
        session, ra, 'assignment.payment_type', 'wibble')
    assert not ok
    assert 'payment type' in message


def test_other_pay_description_maps_to_payment_type():
    """The sample's Other Pay Description column feeds payment_type through
    the enum map, and values with no entry pass through unchanged rather
    than crashing."""
    assert mapping.TARGETS_BY_KEY['assignment.payment_type']['kind'] == 'enum:payment_type'

    template = mapping.builtin_template()
    assert template.column_map['other_pay_description'] == 'assignment.payment_type'
    template.enum_map = {'assignment.payment_type': {'Room & Tax': 'masterbill'}}

    mapped = mapping.apply_maps({'other_pay_description': 'room & tax'}, template)
    assert mapped['assignment.payment_type'] == 'masterbill'

    unmapped = mapping.apply_maps({'other_pay_description': 'Comp'}, template)
    assert unmapped['assignment.payment_type'] == 'Comp'


def test_an_unmapped_payment_value_diffs_without_crashing(session, no_cherrypy_session):
    ra = _booking(session)
    diff = mapping.diff_row(ra, {'assignment.payment_type': 'Comp'})
    by_key = {d['key']: d for d in diff}
    assert by_key['assignment.payment_type']['imported'] == 'Comp'
    assert by_key['assignment.payment_type']['changed'] is True


def test_disambiguation_makes_the_rematch_unambiguous(session, no_cherrypy_session):
    """Stamping the row's acknowledgement number onto the chosen booking (as
    resolve_import_row does) makes every later match deterministic."""
    hotel = make_hotel(session)
    inv = make_inventory(session, hotel)
    attendee = make_attendee(session)
    attendee.email = 'dup@example.com'
    chosen = make_assignment(session, attendee=attendee, inventory=inv,
                             check_in=date(2027, 1, 7), check_out=date(2027, 1, 10))
    make_assignment(session, attendee=attendee, inventory=inv,
                    check_in=date(2027, 1, 7), check_out=date(2027, 1, 10))
    session.flush()

    mapped = {'attendee.email': 'dup@example.com',
              'assignment.hotel_confirmation_number': 'ACK42'}
    found, status = mapping.match_row(session, mapped)
    assert status == 'ambiguous'
    assert len(found) == 2

    chosen.hotel_confirmation_number = 'ACK42'
    session.flush()

    found, status = mapping.match_row(session, mapped)
    assert status == 'matched'
    assert found[0].id == chosen.id


# ---------------------------------------------------------------------------
# the import pipeline around the mapping layer
# ---------------------------------------------------------------------------

def _room_list_csv(rows):
    """CSV bytes with the standard room-list headers, so the built-in format
    is detected. Each row is a dict keyed by normalized column name."""
    import csv
    import io

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(ROOM_LIST_HEADERS)
    for row in rows:
        writer.writerow([row.get('last_name', ''), row.get('first_name', ''),
                         row.get('email', ''), row.get('check-in', ''),
                         row.get('checkout', ''), row.get('room_type', ''),
                         row.get('attendee_type', ''),
                         row.get('acknowledgement_number', ''),
                         row.get('ext._confirmation_number', ''),
                         row.get('other_pay_description', '')])
    return buf.getvalue().encode('utf-8')


def _upload_for_review(session, raw, filename='list.csv', hotel=None):
    from uber.hotel.imports import import_confirmation_file

    template = mapping.detect_upload_template(session, raw, filename, hotel=hotel)
    result = import_confirmation_file(session, raw, filename, hotel=hotel, template=template)
    mapping.prepare_import_review(session, result['record'], raw, filename, template=template)
    session.flush()
    return result


def test_template_import_writes_nothing_until_reviewed(session, no_cherrypy_session):
    """An upload waits for review untouched; applying it writes only the
    confirmation numbers of unambiguous matches."""
    from uber.hotel.imports import apply_fields

    ra = _booking(session, email='auto@example.com')
    raw = _room_list_csv([
        {'email': 'auto@example.com', 'acknowledgement_number': 'NEWACK',
         'checkout': '2027-01-11'},
        {'email': 'nobody@example.com', 'acknowledgement_number': 'MISSED'},
    ])

    result = _upload_for_review(session, raw)
    assert result['error'] is None and result['updated'] == 0
    record = result['record']
    assert not ra.hotel_confirmation_number
    assert record.matched_count == 1
    assert record.unmatched_count == 1
    assert record.effective_status == 'pending'
    assert record.applied_from is None and record.applied_to is None

    applied = apply_fields(session, record)
    assert applied['updated'] == 1
    assert ra.hotel_confirmation_number == 'NEWACK'
    # The differing checkout date still needs its own sync.
    assert ra.assigned_check_out_date == date(2027, 1, 10)
    assert record.updated_count == 1
    assert record.applied_from is not None and record.applied_to is not None
    assert record.effective_status == 'pending'

    assert apply_fields(session, record)['updated'] == 0


def test_an_unrecognized_file_is_held_and_can_be_read_with_a_chosen_format(session, no_cherrypy_session):
    from uber.models.hotel import ImportMappingTemplate

    ra = _booking(session, email='odd@example.com')
    raw = b'Guest Mail,Conf\nodd@example.com,ODD1\n'

    record = _upload_for_review(session, raw, 'odd.csv')['record']
    assert record.effective_status == 'pending'
    assert not record.parsed_rows and not ra.hotel_confirmation_number

    template = ImportMappingTemplate(
        name='Odd hotel', column_map={
            'guest_mail': 'match.email', 'conf': 'assignment.hotel_confirmation_number'})
    session.add(template)
    session.flush()
    review = mapping.prepare_import_review(session, record, raw, 'odd.csv', template=template)
    assert review['counts']['matched'] == 1
    assert record.template_id == template.id
    assert [row['assignment_ids'] for row in record.parsed_rows] == [[str(ra.id)]]
    assert not ra.hotel_confirmation_number


def test_every_row_is_stored_and_older_capped_uploads_are_completed(session, no_cherrypy_session):
    from uber.hotel.imports import _store_file

    raw = _room_list_csv([
        {'email': f'row{i}@example.com', 'acknowledgement_number': f'ACK{i}'}
        for i in range(600)])

    record = _store_file(session, raw, 'big.csv', 'text/csv', None, 'admin', 'T')
    summary = mapping.prepare_import_review(session, record, raw, 'big.csv')
    assert summary is not None
    assert summary['total'] == 600
    assert len(record.parsed_rows) == 600

    # An upload from when only the first rows were kept.
    record.parsed_rows = record.parsed_rows[:2]
    session.flush()
    full = mapping.full_parsed_rows(session, record)
    assert [row['index'] for row in full] == list(range(600))
    assert len(record.parsed_rows) == 600
    assert record.row_count == 600


def test_matching_a_file_does_not_query_per_row(session, no_cherrypy_session):
    import sqlalchemy as sa

    hotel = make_hotel(session)
    _booking(session, email='row0@example.com', hotel=hotel)

    def queries_for(count):
        raw = _room_list_csv([{'email': f'row{i}@example.com'} for i in range(count)])
        seen = []

        def record(*args):
            seen.append(args[2])
        sa.event.listen(session.get_bind(), 'before_cursor_execute', record)
        try:
            rows, _error = mapping.build_rows(
                session, raw, 'list.csv', mapping.builtin_template(), hotel_id=str(hotel.id))
        finally:
            sa.event.remove(session.get_bind(), 'before_cursor_execute', record)
        assert [r['status'] for r in rows] == ['matched'] + ['unmatched'] * (count - 1)
        return len(seen)

    assert queries_for(40) == queries_for(2)


def test_header_map_round_trips(session):
    from uber.models.hotel import ImportMappingTemplate

    template = ImportMappingTemplate(
        name='Header map format',
        column_map={'acknowledgement_number': 'assignment.hotel_confirmation_number'},
        header_map={'acknowledgement_number': 'Acknowledgement Number'})
    session.add(template)
    session.flush()
    session.expire(template)

    stored = session.query(ImportMappingTemplate).get(template.id)
    assert stored.header_map == {'acknowledgement_number': 'Acknowledgement Number'}


def test_hotel_supplied_values_are_not_changes_the_hotel_has_yet_to_see(session, no_cherrypy_session):
    from uber.hotel.imports import apply_cancellation_rows, apply_fields, apply_confirmation_rows

    def unstamped(email):
        ra = _booking(session, email=email)
        ra.last_modified_at = None
        session.flush()
        return ra

    templated, synced, confirmed, cancelled, ours = [
        unstamped(f'{name}@example.com') for name in ('templated', 'synced', 'confirmed', 'cancelled', 'ours')]
    app = make_application(session, confirmed.attendee, confirmation_num='LOTTERY1')
    confirmed.lottery_application_id = cancelled.lottery_application_id = app.id
    session.flush()
    assert confirmed.last_modified_at is None

    raw = _room_list_csv([{'email': 'templated@example.com', 'acknowledgement_number': 'ACK1'}])
    apply_fields(session, _upload_for_review(session, raw)['record'])
    mapping.sync_value(session, synced, 'assignment.assigned_check_out_date', '2027-01-12')
    apply_confirmation_rows(session, [{'confirmation_num': 'LOTTERY1', 'new_confirmation_num': 'ACK2'}])
    assert templated.hotel_confirmation_number == 'ACK1' and confirmed.hotel_confirmation_number == 'ACK2'
    apply_cancellation_rows(session, [{'confirmation_num': 'LOTTERY1', 'cancellation_confirmation_number': 'X1'}])
    assert cancelled.status == c.CANCELLED
    assert [ra.last_modified_at for ra in (templated, synced, confirmed, cancelled)] == [None] * 4

    # Our own edits afterwards still count.
    ours.special_requests = 'Low floor'
    session.flush()
    assert ours.last_modified_at is not None


def test_our_room_number_edits_flag_the_room_but_the_hotels_do_not(session, no_cherrypy_session):
    ra = _booking(session)
    ra.last_modified_at = None
    session.flush()

    mapping.sync_value(session, ra, 'assignment.room_number', '301')
    assert ra.room_number == '301' and ra.last_modified_at is None

    ra.room_number = '302'
    session.flush()
    assert ra.last_modified_at is not None

    # Placing the booking in a catalogued room sets the number too.
    from uber.models.hotel import PhysicalRoom
    room = PhysicalRoom(hotel_id=ra.inventory.hotel_id, inventory_id=ra.inventory_id, room_number='410', floor='4')
    session.add(room)
    session.flush()
    ra.last_modified_at = None
    session.flush()
    ra.physical_room_id = room.id
    session.flush()
    assert ra.room_number == '410' and ra.last_modified_at is not None


# ---------------------------------------------------------------------------
# confirmation number emails
# ---------------------------------------------------------------------------

def _confirmation_emails(session, ra):
    """What `ra` has been sent once the email sweep has run."""
    from uber.email import EmailService
    from uber.models import AutomatedEmail, Email

    session.flush()
    EmailService.check_emails_for_fixture(session, session.query(AutomatedEmail).filter_by(
        ident='hotel_lottery_confirmation_uploaded').one())
    return [e for e in session.query(Email).filter_by(fk_id=ra.id)
            if e.ident.startswith('hotel_lottery_confirmation_')]


@pytest.fixture
def email_fixtures(session, monkeypatch):
    """Both confirmation emails approved, as an admin would have them."""
    from uber.models import AutomatedEmail

    if not AutomatedEmail.initialized:
        AutomatedEmail.reconcile_fixtures()
        AutomatedEmail.initialized = True
    for row in session.query(AutomatedEmail).filter(
            AutomatedEmail.ident.startswith('hotel_lottery_confirmation_')):
        row.policy = c.AUTOSEND
    session.flush()
    # The sweep commits; keep it inside the per-test rollback.
    monkeypatch.setattr(session, 'commit', session.flush)


def test_hotel_upload_emails_the_confirmation_number(session, no_cherrypy_session, email_fixtures):
    from uber.hotel.imports import apply_fields, apply_confirmation_rows

    hotel = make_hotel(session, name='Harbor Hotel')
    ra = _booking(session, email='auto@example.com', hotel=hotel)
    raw = _room_list_csv([{'email': 'auto@example.com', 'acknowledgement_number': 'ACK1'}])

    apply_fields(session, _upload_for_review(session, raw)['record'])
    [email] = _confirmation_emails(session, ra)
    assert email.ident == 'hotel_lottery_confirmation_uploaded'
    assert email.to == 'auto@example.com'
    for expected in (f'Hello {ra.attendee.first_name}:', 'Harbor Hotel has uploaded',
                     '<strong>ACK1</strong>', 'Thursday, January 7', 'Sunday, January 10',
                     f'/hotel_lottery/room?id={ra.id}'):
        assert expected in email.body

    # The same file again changes nothing, so nobody is emailed twice.
    apply_fields(session, _upload_for_review(session, raw)['record'])
    assert len(_confirmation_emails(session, ra)) == 1

    # A replacement number is an update, not a first upload.
    app = make_application(session, ra.attendee, confirmation_num='LOTTERY9')
    ra.lottery_application_id = app.id
    session.flush()
    apply_confirmation_rows(session, [{'confirmation_num': 'LOTTERY9', 'new_confirmation_num': 'ACK2'}])
    assert sorted(e.ident for e in _confirmation_emails(session, ra)) == [
        'hotel_lottery_confirmation_updated', 'hotel_lottery_confirmation_uploaded']


def test_plain_confirmation_file_emails_once_per_room(session, no_cherrypy_session, email_fixtures):
    from uber.hotel.imports import apply_fields

    kept = _booking(session, email='kept@example.com')
    gone = _booking(session, email='gone@example.com')
    kept.lottery_application_id = make_application(
        session, kept.attendee, confirmation_num='KEPT1').id
    gone.lottery_application_id = make_application(
        session, gone.attendee, confirmation_num='GONE1').id
    session.flush()

    raw = (b'confirmation_num,hotel_confirmation_number,hotel_cancellation_number\n'
           b'KEPT1,ACK1,\n'
           b'GONE1,ACK2,X2\n')
    record = _upload_for_review(session, raw, 'numbers.csv')['record']
    assert record.matched_count == 2
    assert not kept.hotel_confirmation_number and gone.status != c.CANCELLED
    apply_fields(session, record)
    assert kept.hotel_confirmation_number == 'ACK1'

    [email] = _confirmation_emails(session, kept)
    assert email.ident == 'hotel_lottery_confirmation_uploaded'
    # Confirmed and cancelled in the same row: no "you're confirmed" email.
    assert gone.status == c.CANCELLED
    assert _confirmation_emails(session, gone) == []


def test_rooms_confirmed_before_the_email_existed_get_it_once(session, no_cherrypy_session, email_fixtures):
    from uber.hotel.imports import apply_cancellation_rows

    confirmed, unconfirmed, cancelled = [
        _booking(session, email=f'{name}@example.com') for name in ('confirmed', 'unconfirmed', 'cancelled')]
    cancelled.lottery_application_id = make_application(
        session, cancelled.attendee, confirmation_num='GONE2').id
    session.flush()
    session.execute(RoomAssignment.__table__.update().where(
        RoomAssignment.id.in_([confirmed.id, cancelled.id])).values(hotel_confirmation_number='OLDACK'))
    session.expire_all()
    apply_cancellation_rows(session, [{'confirmation_num': 'GONE2', 'cancellation_confirmation_number': 'X9'}])
    assert cancelled.status == c.CANCELLED

    _confirmation_emails(session, confirmed)  # a second sweep adds nothing
    assert [e.ident for e in _confirmation_emails(session, confirmed)] == ['hotel_lottery_confirmation_uploaded']
    assert _confirmation_emails(session, unconfirmed) == []
    assert _confirmation_emails(session, cancelled) == []


def test_a_second_replacement_before_sending_leaves_one_updated_email(session, no_cherrypy_session, email_fixtures):
    from uber.hotel.imports import apply_confirmation_rows
    from uber.models import Email

    ra = _booking(session, email='twice@example.com')
    ra.lottery_application_id = make_application(session, ra.attendee, confirmation_num='TWICE1').id
    ra.hotel_confirmation_number = 'ACK1'
    session.flush()

    for number in ('ACK2', 'ACK3'):
        apply_confirmation_rows(session, [{'confirmation_num': 'TWICE1', 'new_confirmation_num': number}])
    session.flush()

    [email] = session.query(Email).filter_by(fk_id=ra.id, ident='hotel_lottery_confirmation_updated').all()
    assert email.status != c.SENT


def test_a_booking_with_two_rooms_gets_one_email_of_each_kind(session, no_cherrypy_session, email_fixtures):
    from uber.hotel.imports import apply_confirmation_rows
    from uber.models import Email

    first = _booking(session, email='suite@example.com')
    second = make_assignment(session, attendee=first.attendee, inventory=first.inventory,
                             check_in=date(2027, 1, 7), check_out=date(2027, 1, 10))
    app = make_application(session, first.attendee, confirmation_num='SUITE1')
    first.lottery_application_id = second.lottery_application_id = app.id
    session.flush()

    apply_confirmation_rows(session, [{'confirmation_num': 'SUITE1', 'hotel_confirmation_number': 'ACK1'}])
    assert first.hotel_confirmation_number == second.hotel_confirmation_number == 'ACK1'
    _confirmation_emails(session, first)
    apply_confirmation_rows(session, [{'confirmation_num': 'SUITE1', 'new_confirmation_num': 'ACK2'}])
    _confirmation_emails(session, first)  # a second sweep adds nothing

    emails = session.query(Email).filter(Email.fk_id.in_([first.id, second.id]),
                                         Email.ident.startswith('hotel_lottery_confirmation_'))
    assert sorted(e.ident for e in emails) == [
        'hotel_lottery_confirmation_updated', 'hotel_lottery_confirmation_uploaded']
    assert next(e for e in emails if e.ident.endswith('uploaded')).fk_id == first.id


def test_staff_crash_space_is_not_told_to_change_its_own_dates(session, no_cherrypy_session, email_fixtures):
    lottery = _booking(session, email='lottery@example.com')
    crash = _booking(session, email='crash@example.com')
    lottery.hotel_confirmation_number = 'ACK1'
    crash.hotel_confirmation_number = 'ACK2'
    crash.assignment_reason = c.STAFF_CRASH_SPACE

    [lottery_email] = _confirmation_emails(session, lottery)
    [crash_email] = _confirmation_emails(session, crash)
    assert 'change your dates of stay' in lottery_email.body
    assert 'change your dates of stay' not in crash_email.body
    assert '<strong>ACK2</strong>' in crash_email.body


def test_list_targets_from_repeated_headings_are_collapsed():
    template = mapping.draft_template({
        'column_map': {'email': ['match.ignore', 'attendee.email'],
                       'check-in': ['assignment.assigned_check_in_date'] * 2},
        'format_map': {'assignment.assigned_check_in_date': ['', '%m/%d/%Y']},
    })
    assert mapping.apply_maps({'email': 'a@b.c', 'check-in': '01/02/2027'}, template) == {
        'attendee.email': 'a@b.c',
        'assignment.assigned_check_in_date': '2027-01-02',
    }


# ---------------------------------------------------------------------------
# combined-name patterns and matching by hand
# ---------------------------------------------------------------------------

ROOMING_LIST = (
    b'Room,Name,Conf. No.,Arr.,Dep.,Room,Res.,Adl.,Chl.,Nts.,Rms.\n'
    b',"Allen,Kaiden",34779122,1/6/2027,1/11/2027,KING,CO-G,1,0,5,1\n'
    b',"Noel,Nathaniel W",34779440,1/6/2027,1/11/2027,KING,CO-G,1,0,5,1\n'
    b',"Nobody,Atall",34779999,1/6/2027,1/11/2027,KING,CO-G,1,0,5,1\n'
    b',tal Block Code MAG1 MAGfest 2026  352715,,Reservations,59,,,59,0,213,59\n'
)

ROOMING_LIST_SPEC = {
    'column_map': {
        'name': 'match.pattern',
        'conf._no.': 'assignment.hotel_confirmation_number',
        'arr.': 'assignment.assigned_check_in_date',
        'dep.': 'assignment.assigned_check_out_date',
        'room': 'match.room_type',
    },
    'format_map': {
        'match.pattern': '%last_name, %first_name',
        'assignment.assigned_check_in_date': '%m/%d/%Y',
        'assignment.assigned_check_out_date': '%m/%d/%Y',
    },
}


def _named_booking(session, first, last, hotel=None):
    ra = _booking(session, email=f'{first}.{last}@example.com'.lower(), hotel=hotel)
    ra.attendee.first_name, ra.attendee.last_name = first, last
    session.flush()
    return ra


def test_a_pattern_splits_a_combined_name():
    split = mapping.split_pattern
    assert split('Allen,Kaiden', '%last_name, %first_name') == {
        'match.last_name': 'Allen', 'match.first_name': 'Kaiden'}
    assert split('Kaiden  Allen', '%first_name %last_name') == {
        'match.first_name': 'Kaiden', 'match.last_name': 'Allen'}
    assert split('Allen, Kaiden (VIP)', '%last_name,%first_name (%ignore)') == {
        'match.last_name': 'Allen', 'match.first_name': 'Kaiden'}
    assert split('no separator here', '%last_name, %first_name') == {}
    assert split('Allen,Kaiden', '') == {}


def test_a_rooming_list_matches_on_reformatted_names(session, no_cherrypy_session):
    hotel = make_hotel(session)
    allen = _named_booking(session, 'Kaiden', 'Allen', hotel=hotel)
    noel = _named_booking(session, 'Nathaniel', 'Noel', hotel=hotel)

    rows, error = mapping.build_rows(
        session, ROOMING_LIST, 'list.csv', mapping.draft_template(ROOMING_LIST_SPEC),
        hotel_id=str(hotel.id))
    assert error is None
    assert [r['status'] for r in rows] == ['matched', 'matched', 'unmatched', 'unmatched']
    assert rows[0]['assignment_ids'] == [str(allen.id)]
    assert rows[1]['assignment_ids'] == [str(noel.id)]
    assert rows[0]['mapped']['assignment.assigned_check_in_date'] == '2027-01-06'


def test_an_unmatched_row_can_be_matched_and_rematched_by_hand(session, no_cherrypy_session):
    from uber.models.hotel import HotelImportFile

    hotel = make_hotel(session)
    wrong = _named_booking(session, 'Adam', 'Tall', hotel=hotel)
    right = _named_booking(session, 'Atall', 'Nobodie', hotel=hotel)
    session.flush()

    rows, _error = mapping.build_rows(
        session, ROOMING_LIST, 'list.csv', mapping.draft_template(ROOMING_LIST_SPEC),
        hotel_id=str(hotel.id))
    record = HotelImportFile(hotel_id=hotel.id, filename='list.csv', parsed_rows=rows,
                             unmatched_count=4)
    session.add(record)
    session.flush()

    assert [ra.id for ra in mapping.search_bookings(
        session, 'atall nobod', hotel_id=str(hotel.id))] == [right.id]

    assert mapping.assign_row(session, record, 2, wrong)
    session.flush()
    assert wrong.hotel_confirmation_number == '34779999'
    assert (record.matched_count, record.unmatched_count) == (1, 3)

    assert mapping.assign_row(session, record, 2, right)
    session.flush()
    assert wrong.hotel_confirmation_number == ''
    assert right.hotel_confirmation_number == '34779999'
    assert record.parsed_rows[2]['assignment_ids'] == [str(right.id)]
    assert (record.matched_count, record.unmatched_count) == (1, 3)

    # The match has to survive a reload, which is what the review page shows.
    session.expire(record)
    assert record.parsed_rows[2]['status'] == 'matched'
    assert record.parsed_rows[2]['assignment_ids'] == [str(right.id)]

    assert not mapping.assign_row(session, record, 99, right)


def test_the_editor_is_told_which_list_values_a_file_uses(session, no_cherrypy_session):
    template = mapping.draft_template(ROOMING_LIST_SPEC)
    rows, _error = mapping.build_rows(session, ROOMING_LIST, 'list.csv', template)
    assert mapping.enum_source_values(rows, template) == {'match.room_type': ['KING']}


def test_list_backed_fields_offer_their_available_values(session, no_cherrypy_session):
    _booking(session, type_name='Deluxe King')
    choices = mapping.enum_choices(session)
    assert {'value': 'Deluxe King', 'label': 'Deluxe King'} in choices['match.room_type']
    assert {c['value'] for c in choices['assignment.payment_type']} == set(c.HOTEL_PAYMENT_TYPES)


def test_a_row_naming_a_roommate_matches_without_touching_the_leader(session, no_cherrypy_session):
    hotel = make_hotel(session)
    ra = _named_booking(session, 'Lee', 'Leader', hotel=hotel)
    roommate = make_attendee(session)
    roommate.first_name, roommate.last_name = 'Robin', 'Roomie'
    session.refresh(ra)
    ra.occupants.append(roommate)
    session.flush()

    mapped = {'attendee.hotel_first_name': 'Robin', 'attendee.hotel_last_name': 'Roomie',
              'assignment.hotel_confirmation_number': 'RM1'}
    found, status, via = mapping.match_row_detail(session, mapped, hotel_id=str(hotel.id))
    assert (status, via, found[0].id) == ('matched', 'roommate', ra.id)
    assert [d['key'] for d in mapping.diff_row(ra, mapped, via=via)] == [
        'assignment.hotel_confirmation_number']

    # The leader's own name still matches as the leader.
    leader = {'match.first_name': 'Lee', 'match.last_name': 'Leader'}
    assert mapping.match_row_detail(session, leader, hotel_id=str(hotel.id))[2] == ''


def test_matching_a_roommate_row_by_hand_also_protects_the_leader(session, no_cherrypy_session):
    from uber.models.hotel import HotelImportFile

    hotel = make_hotel(session)
    ra = _named_booking(session, 'Lee', 'Leader', hotel=hotel)
    roommate = make_attendee(session)
    roommate.hotel_first_name, roommate.hotel_last_name = 'Atall', 'Nobody'
    session.refresh(ra)
    ra.occupants.append(roommate)
    session.flush()

    rows = [{'index': 0, 'source': {}, 'status': 'unmatched', 'assignment_ids': [],
             'mapped': {'match.first_name': 'Atall', 'match.last_name': 'Nobody'}}]
    record = HotelImportFile(hotel_id=hotel.id, filename='x.csv', parsed_rows=rows,
                             unmatched_count=1)
    session.add(record)
    session.flush()
    assert mapping.assign_row(session, record, 0, ra)
    assert record.parsed_rows[0]['via'] == 'roommate'


def test_a_hand_match_past_the_storage_cap_survives_a_reread(session, no_cherrypy_session,
                                                              tmp_path, monkeypatch):
    from uber.models.hotel import HotelImportFile

    hotel = make_hotel(session)
    right = _named_booking(session, 'Atall', 'Nobodie', hotel=hotel)
    session.flush()

    template = mapping.draft_template(ROOMING_LIST_SPEC)
    monkeypatch.setattr(mapping, 'detect_upload_template', lambda *args, **kwargs: template)
    upload = tmp_path / 'list.csv'
    upload.write_bytes(ROOMING_LIST if isinstance(ROOMING_LIST, bytes) else ROOMING_LIST.encode())

    rows, _error = mapping.build_rows(session, ROOMING_LIST, 'list.csv', template,
                                      hotel_id=str(hotel.id))
    # Only the first two rows are stored, as older uploads over 500 rows were.
    record = HotelImportFile(hotel_id=hotel.id, filename='list.csv', filepath=str(upload),
                             parsed_rows=rows[:2], unmatched_count=4)
    session.add(record)
    session.flush()

    assert mapping.assign_row(session, record, 3, right)
    session.flush()
    session.expire(record)

    reread = mapping.full_parsed_rows(session, record)
    assert [r['index'] for r in reread] == [0, 1, 2, 3]
    assert reread[3]['status'] == 'matched'
    assert reread[3]['assignment_ids'] == [str(right.id)]


def test_review_of_an_older_capped_upload_follows_file_order(session, no_cherrypy_session):
    import inspect
    from uber.hotel.imports import _store_file
    from uber.site_sections import hotel_lottery_admin

    raw = _room_list_csv([{'email': f'row{i}@example.com'} for i in range(120)])
    record = _store_file(session, raw, 'big.csv', 'text/csv', None, 'admin', 'T')
    mapping.prepare_import_review(session, record, raw, 'big.csv')
    full = mapping.full_parsed_rows(session, record)
    # An older upload: its first rows plus 60 matched by hand from further down.
    record.parsed_rows = full[:2] + full[60:120]
    session.flush()

    review = lambda page: inspect.unwrap(hotel_lottery_admin.Root.review_import)(  # noqa: E731
        hotel_lottery_admin.Root(), session, id=record.id, page=str(page))

    assert [r['index'] for r in review(1)['rows']] == list(range(50))
    assert [r['index'] for r in review(2)['rows']] == list(range(50, 100))


# ---------------------------------------------------------------------------
# our room ID
# ---------------------------------------------------------------------------

def test_our_room_id_picks_one_room_over_every_other_signal(session, no_cherrypy_session):
    hotel = make_hotel(session)
    ra = _booking(session, email='first@example.com', hotel=hotel)
    other = _booking(session, email='second@example.com', hotel=hotel)
    other.hotel_confirmation_number = 'ACK2'
    session.flush()

    mapped = {'match.assignment_id': f' {str(ra.id).upper()} ',
              'attendee.email': 'second@example.com', 'assignment.hotel_confirmation_number': 'ACK2'}
    found, status, via = mapping.match_row_detail(session, mapped, hotel_id=str(hotel.id))
    assert (status, via, [r.id for r in found]) == ('matched', '', [ra.id])


def test_an_unknown_room_id_falls_back_to_the_other_signals(session, no_cherrypy_session):
    hotel = make_hotel(session)
    ra = _booking(session, email='fallback@example.com', hotel=hotel)
    elsewhere = _booking(session, email='elsewhere@example.com')

    for room_id in ('not-a-room', str(elsewhere.id)):
        mapped = {'match.assignment_id': room_id, 'attendee.email': 'fallback@example.com'}
        found, status = mapping.match_row(session, mapped, hotel_id=str(hotel.id))
        assert (status, [r.id for r in found]) == ('matched', [ra.id])


def test_a_room_id_row_naming_a_roommate_keeps_guest_fields_off_the_leader(session, no_cherrypy_session):
    hotel = make_hotel(session)
    ra = _named_booking(session, 'Lee', 'Leader', hotel=hotel)
    roommate = make_attendee(session)
    roommate.first_name, roommate.last_name = 'Robin', 'Roomie'
    session.refresh(ra)
    ra.occupants.append(roommate)
    session.flush()

    mapped = {'match.assignment_id': str(ra.id),
              'attendee.hotel_first_name': 'Robin', 'attendee.hotel_last_name': 'Roomie'}
    assert mapping.match_row_detail(session, mapped)[2] == 'roommate'
    mapped.update({'attendee.hotel_first_name': 'Lee', 'attendee.hotel_last_name': 'Leader'})
    assert mapping.match_row_detail(session, mapped)[2] == ''


def test_a_returned_export_is_read_by_room_id(session, no_cherrypy_session):
    hotel = make_hotel(session)
    ra = _booking(session, hotel=hotel)
    template = mapping.detect_template(session, ['assignment_id', 'hotel_confirmation_number'])
    assert template.name == 'Confirmation number list'

    raw = f'assignment_id,hotel_confirmation_number\n{ra.id},HOTEL9\n'.encode()
    rows, error = mapping.build_rows(session, raw, 'back.csv', template, hotel_id=str(hotel.id))
    assert not error
    assert (rows[0]['status'], rows[0]['assignment_ids']) == ('matched', [str(ra.id)])
    assert rows[0]['mapped']['assignment.hotel_confirmation_number'] == 'HOTEL9'
