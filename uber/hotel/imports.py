"""Shared hotel confirmation/cancellation file import.

Used by both the uber-vault hotel portal (uber.api.HotelLookup.import_confirmation_file)
and the hotel lottery admin upload. Retains the raw CSV or XLSX (on disk under
UPLOADED_FILES_DIR) and holds it for review; numbers reach room assignments
only when an admin applies them.
"""
import csv
import io
import os
import uuid
from datetime import date, datetime

from pytz import UTC

from uber.config import c
from uber.hotel.service import hotel_sourced, queue_confirmation_updated_email


def _normalize(value):
    return str(value if value is not None else '').strip().lower().replace(' ', '_')


def cell_to_str(value):
    """Render one spreadsheet cell as a string.

    openpyxl returns date/datetime objects for date-formatted XLSX cells;
    those are rendered as ISO 8601 so downstream date parsing
    (parse_iso_date) and string matching behave identically for CSV and
    XLSX uploads. None becomes ''.
    """
    if value is None:
        return ''
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def parse_iso_date(raw):
    """Parse an ISO 8601 date ('YYYY-MM-DD') or datetime string to a date.

    Hotels may quote back either a bare date or a full datetime with
    optional offset; datetimes are projected to their date. Returns None if
    the value is blank or unparseable.
    """
    if not raw:
        return None
    raw = raw.strip()
    if not raw:
        return None
    # date.fromisoformat handles 'YYYY-MM-DD' on its own. For datetimes we
    # take the leading date portion.
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def parse_spreadsheet_with_headers(raw, filename, sheet_name=None, header_row=1):
    """Parse CSV or XLSX file bytes into (header_pairs, rows, error).

    header_pairs is [(raw_header, normalized_key)], preserving the header
    cells exactly as the file spells them alongside the normalized keys
    (lowercased, stripped, spaces treated as underscores) that the rows are
    keyed by. Rows are dicts keyed by those normalized names, with every
    value a string (dates/datetimes rendered as ISO 8601 via cell_to_str).
    XLSX is detected by filename extension or the PK zip magic bytes. Parse
    failures come back as an error string rather than raising.

    `sheet_name` picks a worksheet by name when a hotel's format does not put
    the data on the first sheet; `header_row` skips leading junk rows above
    the header. Both default to the original behavior.
    """
    name = (filename or '').lower()
    header_pairs = []
    rows = []
    try:
        if name.endswith(('.xlsx', '.xlsm')) or raw[:2] == b'PK':
            from openpyxl import load_workbook
            wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            sheet = (wb[sheet_name] if sheet_name and sheet_name in wb.sheetnames
                     else wb.active)
            header = None
            raw_header = None
            skip = max(0, int(header_row or 1) - 1)
            for excel_row in sheet.iter_rows(values_only=True):
                if skip:
                    skip -= 1
                    continue
                if header is None:
                    raw_header = [cell_to_str(cell).strip() for cell in excel_row]
                    header = [_normalize(cell) for cell in excel_row]
                    continue
                rows.append({header[i]: cell_to_str(v)
                             for i, v in enumerate(excel_row)
                             if i < len(header) and header[i]})
            header_pairs = [(raw_header[i], h)
                            for i, h in enumerate(header or []) if h]
        else:
            text = raw.decode('utf-8-sig', errors='replace')
            reader = csv.DictReader(io.StringIO(text))
            for record in reader:
                rows.append({_normalize(k): cell_to_str(v)
                             for k, v in record.items() if k})
            header_pairs = [(str(f).strip(), _normalize(f))
                            for f in (reader.fieldnames or []) if _normalize(f)]
    except Exception as e:
        return [], [], f'Could not parse file: {e}'
    return header_pairs, rows, None


def parse_spreadsheet(raw, filename, sheet_name=None, header_row=1):
    """Parse CSV or XLSX file bytes into (fieldnames, rows, error).

    Same as parse_spreadsheet_with_headers except only the normalized keys
    are returned, which is all most callers need.
    """
    header_pairs, rows, error = parse_spreadsheet_with_headers(
        raw, filename, sheet_name=sheet_name, header_row=header_row)
    return [key for _raw_header, key in header_pairs], rows, error


def workbook_sheet_names(raw, filename):
    """Every sheet name in an XLSX upload; [] for CSV or unreadable files."""
    name = (filename or '').lower()
    if not (name.endswith(('.xlsx', '.xlsm')) or raw[:2] == b'PK'):
        return []
    try:
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        return list(wb.sheetnames)
    except Exception:
        return []


def parse_confirmation_rows(raw, filename):
    """Parse a CSV or XLSX file into a list of normalized-key dict rows.

    Returns (rows, error). Columns are matched case-insensitively with spaces
    treated as underscores. Parse failures come back as an error string rather
    than raising.
    """
    _fieldnames, rows, error = parse_spreadsheet(raw, filename)
    return rows, error


def _store_file(session, raw, filename, content_type, hotel, source, uploaded_by):
    from uber.models.hotel import HotelImportFile

    ext = os.path.splitext(filename or '')[1][:10]
    stored_name = f"hotel_import_{uuid.uuid4().hex}{ext}"
    os.makedirs(c.UPLOADED_FILES_DIR, exist_ok=True)
    filepath = os.path.join(c.UPLOADED_FILES_DIR, stored_name)
    with open(filepath, 'wb') as f:
        f.write(raw)

    record = HotelImportFile(
        hotel_id=hotel.id if hotel else None,
        filename=filename or stored_name,
        # CherryPy hands back a HeaderElement for an upload's type, which
        # psycopg can't adapt; the column just wants the text.
        content_type=str(content_type or ''),
        filepath=filepath,
        size=len(raw),
        source=source,
        uploaded_by=uploaded_by or '',
    )
    session.add(record)
    session.flush()
    return record


# Fields that identify the booking rather than change what was booked.
AUTO_FIELDS = ('assignment.hotel_confirmation_number',
               'assignment.cancellation_confirmation_number')


def _read_with_template(session, record, raw, filename, template, hotel):
    """Template-driven half of import_confirmation_file.

    Counts how the rows match and writes nothing: the upload waits for
    review, where apply_fields writes values on demand.
    """
    from uber.hotel import mapping

    _fieldnames, source_rows, error = mapping.parse_with_template(raw, filename, template)
    if error:
        record.note = error
        session.flush()
        return {'updated': 0, 'unchanged': 0, 'changes': [], 'error': error,
                'record': record}

    counts = {'matched': 0, 'ambiguous': 0, 'unmatched': 0, 'deleted': 0}
    bookings = mapping.BookingIndex(session, hotel_id=str(hotel.id) if hotel else None)
    for source in source_rows:
        _ids, status, _via = bookings.match(mapping.apply_maps(source, template))
        counts[status] += 1

    record.matched_count = counts['matched']
    record.ambiguous_count = counts['ambiguous']
    record.unmatched_count = counts['unmatched']
    record.deleted_count = counts['deleted']
    record.note = 'Waiting for review'
    session.flush()

    return {'updated': 0, 'unchanged': 0, 'changes': [], 'error': None,
            'record': record, 'counts': counts}


def apply_fields(session, record, keys=AUTO_FIELDS):
    """Write the chosen fields of an upload's matched rows onto their
    bookings. A row matched to several rooms only ever gets its numbers.
    Flushes, never commits. Returns {updated, unchanged, failed, changes}.
    """
    from uber.hotel import mapping
    from uber.models.hotel import HotelExportLog, RoomAssignment

    keys = [key for key in keys if key in mapping.BULK_KEYS]
    rows = [row for row in mapping.full_parsed_rows(session, record)
            if row.get('status') == 'matched']
    ids = {aid for row in rows for aid in row.get('assignment_ids', [])}
    by_id = {str(ra.id): ra for ra in session.query(RoomAssignment).filter(
        RoomAssignment.id.in_(ids)).all()} if ids else {}

    # The change feed records no link back to this file, so bracket the
    # writes (see uber.hotel.exports.import_changes).
    applied_from = datetime.now(UTC)

    updated = 0
    unchanged = 0
    failed = 0
    changes = []
    hotels_imported = set()
    for row in rows:
        mapped = row.get('mapped') or {}
        assignments = [by_id[i] for i in row.get('assignment_ids', []) if i in by_id]
        row_keys = keys if len(assignments) == 1 else [k for k in keys if k in AUTO_FIELDS]
        row_present = any((mapped.get(key) or '').strip() for key in row_keys)
        row_changed = False
        for ra in assignments:
            previous = ra.hotel_confirmation_number or ''
            for entry in mapping.diff_row(ra, mapped, via=row.get('via', '')):
                if entry['key'] not in row_keys or not entry['changed']:
                    continue
                ok, _msg = mapping.sync_value(session, ra, entry['key'], entry['imported'])
                if not ok:
                    failed += 1
                    continue
                row_changed = True
                changes.append({'field': entry['key'], 'old': entry['current'],
                                'new': entry['imported']})
                if ra.inventory and ra.inventory.hotel_id:
                    hotels_imported.add(str(ra.inventory.hotel_id))
            queue_confirmation_updated_email(session, ra, previous)
        if row_present:
            updated += 1 if row_changed else 0
            unchanged += 0 if row_changed else 1

    session.flush()  # emit the row updates before closing the window
    record.applied_from = record.applied_from or applied_from
    record.applied_to = datetime.now(UTC)
    record.updated_count = (record.updated_count or 0) + updated
    record.unchanged_count = unchanged
    record.note = f"{updated} updated, {unchanged} unchanged"
    session.add(record)

    for hotel_id in hotels_imported:
        session.add(HotelExportLog(
            hotel_id=hotel_id, export_type='confirmation_import', record_count=updated))
    session.flush()

    return {'updated': updated, 'unchanged': unchanged, 'failed': failed,
            'changes': changes}


def import_confirmation_file(session, raw, filename, hotel=None, source='',
                             uploaded_by='', content_type='', template=None):
    """Store the raw file and count how its rows match. Writes nothing to
    bookings: every upload waits for the review page (see
    apply_fields). A file no format recognizes is retained
    too, for an admin to pick a format. Returns {updated, unchanged, changes,
    error, record}.
    """
    record = _store_file(session, raw, filename, content_type, hotel, source, uploaded_by)

    if template is None:
        record.note = 'No format recognized'
        session.flush()
        return {'updated': 0, 'unchanged': 0, 'changes': [], 'error': None,
                'record': record}
    return _read_with_template(session, record, raw, filename, template, hotel)


def match_assignments(session, app_id='', conf=''):
    """Every RoomAssignment identified by one import row.

    Precedence: `app_id` (lottery_application_id), then `conf` as
    LotteryApplication.confirmation_num, then `conf` as
    RoomAssignment.hotel_confirmation_number (expanded to every assignment
    on the same application, so multi-room bookings stay in sync).
    Returns [] when nothing matches.
    """
    from uber.models import LotteryApplication
    from uber.models.hotel import RoomAssignment

    app_id = (app_id or '').strip()
    conf = (conf or '').strip()
    released = session.query(RoomAssignment).filter(RoomAssignment.is_released)

    if app_id:
        ras = released.filter_by(lottery_application_id=app_id).all()
        if ras:
            return ras
    if conf:
        app = session.query(LotteryApplication).filter(
            LotteryApplication.confirmation_num == conf).one_or_none()
        if app:
            ras = released.filter_by(lottery_application_id=app.id).all()
            if ras:
                return ras
        ra = released.filter_by(hotel_confirmation_number=conf).first()
        if ra:
            if ra.lottery_application_id:
                return released.filter_by(
                    lottery_application_id=ra.lottery_application_id).all()
            return [ra]
    return []


@hotel_sourced
def apply_confirmation_rows(session, rows, apply_changes=True):
    """Shared row applier for hotel confirmation numbers.

    Row columns: `lottery_application_id` and/or `confirmation_num`
    identify the booking (see match_assignments); `new_confirmation_num`
    (preferred) or `hotel_confirmation_number` is the value to write.
    Rows without a value are skipped. The value is written to EVERY
    assignment on the matched booking, one preview entry per assignment.

    An assignment whose number was replaced is emailed the new one; a
    first number is announced by the email sweep.

    Flushes, never commits - the caller owns the transaction.
    Returns {'new', 'changed', 'unchanged', 'unmatched', 'applied'}.
    """
    preview = {'new': [], 'changed': [], 'unchanged': [], 'unmatched': [],
               'applied': 0}

    for row in rows:
        app_id = (row.get('lottery_application_id') or '').strip()
        conf = (row.get('confirmation_num') or '').strip()
        new_conf = ((row.get('new_confirmation_num')
                     or row.get('hotel_confirmation_number') or '')).strip()
        if not new_conf:
            continue

        assignments = match_assignments(session, app_id, conf)
        if not assignments:
            preview['unmatched'].append({
                'lottery_application_id': app_id,
                'confirmation_num': conf,
                'new_confirmation_num': new_conf,
            })
            continue

        for assignment in assignments:
            existing = assignment.hotel_confirmation_number or ''
            if existing == new_conf:
                preview['unchanged'].append({'assignment': assignment})
                continue

            bucket = 'changed' if existing else 'new'
            preview[bucket].append({
                'assignment': assignment,
                'old': existing,
                'new': new_conf,
            })

            if apply_changes:
                assignment.hotel_confirmation_number = new_conf
                session.add(assignment)
                preview['applied'] += 1
                # A row that also cancels the room is not good news.
                if not (row.get('cancellation_confirmation_number')
                        or row.get('hotel_cancellation_number') or '').strip():
                    queue_confirmation_updated_email(session, assignment, existing)

    session.flush()
    return preview


@hotel_sourced
def apply_cancellation_rows(session, rows, apply_changes=True):
    """Shared row applier for hotel cancellation numbers.

    A row's presence means "this booking was cancelled": callers whose
    file layout lists every booking (like the bookings-export re-import)
    must pre-filter to rows that actually carry a cancellation number.

    Row columns: `lottery_application_id` and/or `confirmation_num`
    identify the booking (see match_assignments);
    `cancellation_confirmation_number` (or `hotel_cancellation_number`)
    is the hotel's cancel record id, optional - it defaults to 'imported'
    when applying. Setting it triggers the model presave that flips
    status to CANCELLED. Applies to EVERY assignment on the matched
    booking, one preview entry per assignment.

    Flushes, never commits - the caller owns the transaction.
    Returns {'matched', 'already', 'unmatched', 'applied'}.
    """
    preview = {'matched': [], 'already': [], 'unmatched': [], 'applied': 0}

    for row in rows:
        app_id = (row.get('lottery_application_id') or '').strip()
        conf = (row.get('confirmation_num') or '').strip()
        cancel_num = ((row.get('cancellation_confirmation_number')
                       or row.get('hotel_cancellation_number') or '')).strip()
        if not app_id and not conf:
            continue

        assignments = match_assignments(session, app_id, conf)
        if not assignments:
            preview['unmatched'].append({
                'confirmation_num': conf,
                'cancellation_confirmation_number': cancel_num,
            })
            continue

        for assignment in assignments:
            if assignment.status == c.CANCELLED:
                preview['already'].append({
                    'assignment': assignment,
                    'cancellation_confirmation_number': cancel_num,
                })
                if apply_changes and cancel_num \
                        and not assignment.cancellation_confirmation_number:
                    assignment.cancellation_confirmation_number = cancel_num
                    session.add(assignment)
                    preview['applied'] += 1
                continue

            preview['matched'].append({
                'assignment': assignment,
                'cancellation_confirmation_number': cancel_num,
            })

            if apply_changes:
                assignment.cancellation_confirmation_number = cancel_num or 'imported'
                # The model's cancellation_flips_status presave takes care
                # of status = CANCELLED.
                session.add(assignment)
                preview['applied'] += 1

    session.flush()
    return preview
