import sqlalchemy as sa
from datetime import timedelta

from uber.config import c
from uber.hotel.exports import _CHANGE_NOISE, _CHANGE_RE, _clean_change_value, exports_listing_room
from uber.models import Attendee
from uber.models.hotel import (HotelImportFile, HotelRoomInventory, InventoryPartition,
                               PhysicalRoom)
from uber.models.tracking import Tracking

_FIELD_LABELS = {
    'attendee_id': 'Booker',
    'inventory_id': 'Room block',
    'partition_id': 'Partition',
    'physical_room_id': 'Physical room',
    'assigned_check_in_date': 'Check-in',
    'assigned_check_out_date': 'Check-out',
    'hotel_confirmation_number': 'Hotel confirmation #',
    'cancellation_confirmation_number': 'Cancellation confirmation #',
    'cc_token': 'Card token',
}
# Never shown, even though the change feed holds them.
_REDACTED = {'cc_token'}


def _field_label(field):
    return _FIELD_LABELS.get(field) or field.replace('_', ' ').capitalize()


def _reference_names(session, changes):
    """{id: display name} for the rows that id-valued changes point at."""
    lookups = {
        'attendee_id': (Attendee, lambda a: a.full_name),
        'inventory_id': (HotelRoomInventory, lambda i: ' - '.join(
            filter(None, [i.hotel.name if i.hotel else '', i.room_type.name if i.room_type else '', i.name]))),
        'partition_id': (InventoryPartition, lambda p: p.name),
        'physical_room_id': (PhysicalRoom, lambda r: r.room_number),
    }
    names = {}
    for field, (model, label) in lookups.items():
        ids = {value for f, old, new in changes if f == field for value in (old, new) if value != '(empty)'}
        if ids:
            names.update({str(row.id): label(row) for row in session.query(model).filter(model.id.in_(ids))})
    return names


def _import_windows(session):
    """[(from, to, file)] for the writes each hotel upload applied."""
    cols = sa.orm.load_only(HotelImportFile.filename, HotelImportFile.uploaded_at,
                            HotelImportFile.applied_from, HotelImportFile.applied_to)
    windows = []
    for entry in session.query(HotelImportFile).options(cols, sa.orm.lazyload(HotelImportFile.hotel)):
        start, end = entry.applied_from, entry.applied_to
        if not start and entry.uploaded_at:
            start, end = entry.uploaded_at, entry.uploaded_at + timedelta(minutes=1)
        if start and end:
            windows.append((start, end, entry))
    return windows


def _change_events(session, ra):
    entries = (session.query(Tracking)
               .filter(Tracking.model == 'RoomAssignment', Tracking.fk_id == ra.id)
               .order_by(Tracking.when.desc()).all())
    windows = _import_windows(session) if entries else []
    events = []
    for entry in entries:
        changes, detail = [], ''
        if entry.action == c.UPDATED:
            changes = [(field, _clean_change_value(old), _clean_change_value(new))
                       for field, old, new in _CHANGE_RE.findall(entry.data or '')
                       if field not in _CHANGE_NOISE]
            if not changes:
                continue
        elif entry.action in (c.ITEM_ADDED, c.ITEM_REMOVED):
            # "<Attendee ...> id=...; <room>": name the roommate.
            detail = (entry.data or '').split(' id=')[0]
        events.append({
            'kind': 'change', 'at': entry.when, 'who': entry.who_repr, 'page': entry.page,
            'action': {c.ITEM_ADDED: 'roommate added', c.ITEM_REMOVED: 'roommate removed'}.get(
                entry.action, entry.action_label),
            'changes': changes, 'detail': detail,
            'import_file': next((f for start, end, f in windows if start < entry.when <= end), None),
        })

    names = _reference_names(session, [change for e in events for change in e['changes']])
    for event in events:
        event['changes'] = [
            (_field_label(field),
             *('(hidden)' if field in _REDACTED and v != '(empty)' else names.get(v, v) for v in (old, new)))
            for field, old, new in event['changes']]
    return events


def _export_events(session, ra):
    return [{
        'kind': 'export', 'at': log.exported_at, 'who': log.exported_by, 'entry': log,
        'source': log.source or 'admin', 'has_file': bool(log.filepath),
    } for log in exports_listing_room(session, ra.id) if log.exported_at]


def _import_events(session, ra, changed_by):
    """Uploads with a row matched to this room, plus any that changed it.
    Rows past the stored cap of a large file are only seen if applied."""
    matched = HotelImportFile.parsed_rows.contains([{'assignment_ids': [str(ra.id)]}])
    filters = [matched]
    if changed_by:
        filters.append(HotelImportFile.id.in_(changed_by))
    cols = sa.orm.load_only(HotelImportFile.filename, HotelImportFile.uploaded_at, HotelImportFile.uploaded_by,
                            HotelImportFile.source, HotelImportFile.status, HotelImportFile.applied_to,
                            HotelImportFile.hotel_id)
    return [{
        'kind': 'import', 'at': f.uploaded_at, 'who': f.uploaded_by, 'entry': f,
        'source': f.source or 'admin', 'status': f.effective_status,
    } for f in session.query(HotelImportFile).filter(sa.or_(*filters)).options(cols) if f.uploaded_at]


def _collapse_exports(events):
    """Fold each run of back-to-back exports into its oldest one, which is
    when the hotel first got that state of the room."""
    out = []
    for event in events:  # newest first
        last = out[-1] if out else None
        if event['kind'] == 'export' and last and last['kind'] == 'export':
            repeats = last.pop('repeats', 0) + 1
            out[-1] = dict(event, repeats=repeats, latest=last.get('latest', last['at']))
        else:
            out.append(event)
    return out


def assignment_audit_log(session, ra):
    """Everything recorded about one room, newest first. Needs only its id,
    so works for a room that no longer exists."""
    changes = _change_events(session, ra)
    changed_by = {e['import_file'].id for e in changes if e['import_file']}
    events = changes + _export_events(session, ra) + _import_events(session, ra, changed_by)
    order = {'change': 0, 'export': 1, 'import': 2}
    events.sort(key=lambda e: order[e['kind']])
    events.sort(key=lambda e: e['at'], reverse=True)
    return _collapse_exports(events)
