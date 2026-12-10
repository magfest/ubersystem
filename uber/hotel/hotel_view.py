"""What each hotel was sent, and what has become of those rooms since.

Every room export records the rooms its file listed and keeps the file, so a
hotel's view of the world can be rebuilt from the exports alone. Each room a
hotel was ever sent is now one of three things: still ours and exported; still
ours but no longer exported (expired, or cancelled before the hotel confirmed
it); or gone from the hotel (deleted, or moved to another hotel). Every export
accounts for all three, so a hotel never holds a booking it was not told about.
"""
import json
import uuid

from sqlalchemy import String, cast, func

from uber.config import c
from uber.hotel.exports import (BOOKING_BASE_COLS, BOOKING_GUEST_FIELDS, _GUEST_COL_RE, _stored_bookings,
                                booking_dict)
from uber.models.hotel import HotelExportLog, HotelRoomInventory, RoomAssignment

_CARD_FIELDS = ('cc_token', 'cc_card_type', 'cc_card_expiry', 'cc_card_holder')
# Booking fields only the JSON export carries.
_JSON_ONLY = ('response_id', 'hotel_id', 'partition_id', 'num_nights', 'hotel_rewards_number',
              'payment_type', 'num_occupants', 'guests', 'is_deleted') + _CARD_FIELDS


class GoneRoom:
    """A room a hotel was sent that is no longer one of its rooms."""

    def __init__(self, assignment_id, hotel_id, booking, last_export, removed_at,
                 inventory_id=None, hotel_number='', moved_to=None, removed_by='', attendee_id=None):
        self.assignment_id = assignment_id
        self.hotel_id = hotel_id
        self.booking = booking  # As last sent, without the card token.
        self.last_export = last_export  # None when the hotel was never sent it.
        self.removed_at = removed_at
        self.removed_by = removed_by
        self.inventory_id = inventory_id  # Its block when deleted, if tracked.
        self.hotel_number = hotel_number or ''
        self.moved_to = moved_to  # The room, when it moved to another hotel.
        self.attendee_id = attendee_id  # Its booker, when its deletion was tracked.

    @property
    def summary(self):
        b = self.booking
        name = ' '.join(filter(None, [b.get('legal_first_name'), b.get('legal_last_name')]))
        room = b.get('room_type') or b.get('suite_type') or 'Room'
        dates = ' to '.join(filter(None, [b.get('check_in_date'), b.get('check_out_date')]))
        return ', '.join(filter(None, [name, f"{room} at {b.get('hotel') or 'unknown hotel'}", dates]))

    def export_booking(self):
        return dict(self.booking, hotel_id=self.hotel_id, status='Deleted', is_cancelled=True, is_deleted=True,
                    last_modified_at=self.removed_at.isoformat() if self.removed_at else None)


def _as_booking(row):
    """A booking from a stored export, JSON or spreadsheet, in booking_dict's shape."""
    if 'guests' in row:
        booking = dict(row)
    else:
        booking, columns = {}, {}
        for key, value in row.items():
            match = _GUEST_COL_RE.fullmatch(key)
            if match:
                columns.setdefault(match.group(1), {})[match.group(2)] = value
            else:
                booking[key] = value
        booking['guests'] = [{f: g.get(f) or '' for f in BOOKING_GUEST_FIELDS}
                             for g in columns.values() if any(g.values())]
    booking = {**dict.fromkeys(BOOKING_BASE_COLS + list(_JSON_ONLY)), **booking}
    booking['guests'] = booking['guests'] or []
    booking.update(dict.fromkeys(_CARD_FIELDS))
    return json.loads(json.dumps(booking, default=str))


def _from_snapshot(session, room_id, snapshot):
    """A booking from a room's tracked deletion, for when no export file has it."""
    from uber.models import Attendee, LotteryApplication

    def get(model, key):
        return session.get(model, snapshot[key]) if snapshot.get(key) else None

    attendee, inv = get(Attendee, 'attendee_id'), get(HotelRoomInventory, 'inventory_id')
    app = get(LotteryApplication, 'lottery_application_id')
    return _as_booking({
        'assignment_id': room_id, 'guests': [],
        'lottery_application_id': snapshot.get('lottery_application_id'),
        'confirmation_num': app.confirmation_num if app else None,
        'hotel': inv.hotel.name if inv and inv.hotel else '',
        'room_type': inv.display_name if inv and not inv.is_suite else None,
        'suite_type': inv.display_name if inv and inv.is_suite else None,
        'check_in_date': snapshot.get('assigned_check_in_date'),
        'check_out_date': snapshot.get('assigned_check_out_date'),
        'legal_first_name': attendee.effective_hotel_first_name if attendee else '',
        'legal_last_name': attendee.effective_hotel_last_name if attendee else '',
        'email': attendee.email if attendee else '',
        **{key: snapshot.get(key) for key in (
            'hotel_confirmation_number', 'cancellation_confirmation_number', 'room_number')},
    })


def _tracked_deletions(session, room_ids):
    """{room id: (when, who, snapshot)} for the rooms' tracked deletions."""
    from uber.models.tracking import Tracking

    found = {}
    for fk_id, when, who, snapshot in (session.query(Tracking.fk_id, Tracking.when, Tracking.who, Tracking.snapshot)
                                       .filter(Tracking.model == 'RoomAssignment', Tracking.action == c.DELETED,
                                               Tracking.fk_id.in_(room_ids))
                                       .order_by(Tracking.when)):
        try:
            snapshot = json.loads(snapshot)
        except ValueError:
            snapshot = None
        found[str(fk_id)] = (when, who, snapshot if isinstance(snapshot, dict) else {})
    return found


def tracked_room(session, room_id):
    """A deleted room as its tracked deletion recorded it, whether or not any
    hotel was sent it; None when no deletion of that id was tracked."""
    try:
        room_id = str(uuid.UUID(str(room_id).strip()))
    except ValueError:
        return None
    deletion = _tracked_deletions(session, [room_id]).get(room_id)
    if not deletion:
        return None
    when, who, snapshot = deletion
    inv = session.get(HotelRoomInventory, snapshot['inventory_id']) if snapshot.get('inventory_id') else None
    return GoneRoom(room_id, str(inv.hotel_id) if inv and inv.hotel_id else None,
                    _from_snapshot(session, room_id, snapshot), None, when,
                    inventory_id=snapshot.get('inventory_id'),
                    hotel_number=snapshot.get('hotel_confirmation_number'), removed_by=who,
                    attendee_id=snapshot.get('attendee_id'))


def room_id_context(session, room_id):
    """What we know of one of our room IDs: ('room', the room) while it
    exists, ('history', id) when only its tracked changes or the exports that
    listed it are left, ('unknown', id) for an ID we never had, or None for
    something that is not a room ID."""
    from uber.models.tracking import Tracking

    try:
        room_id = str(uuid.UUID(str(room_id).strip()))
    except ValueError:
        return None
    room = session.get(RoomAssignment, room_id)
    if room:
        return 'room', room
    tracked = session.query(Tracking.id).filter(Tracking.model == 'RoomAssignment', Tracking.fk_id == room_id)
    listed = session.query(HotelExportLog.id).filter(HotelExportLog.export_type == 'room_export',
                                                     HotelExportLog.assignment_ids.has_key(room_id))
    if tracked.first() or listed.first():
        return 'history', room_id
    return 'unknown', room_id


def _latest_listings(session, hotel_id=None):
    """(room_id, hotel_id, log_id, exported_at): the latest export to each
    hotel that listed each room."""
    listed = (session.query(HotelExportLog.hotel_id.label('hotel_id'), HotelExportLog.id.label('log_id'),
                            HotelExportLog.exported_at.label('exported_at'),
                            func.jsonb_array_elements_text(HotelExportLog.assignment_ids).label('room_id'))
              .filter(HotelExportLog.export_type == 'room_export',
                      HotelExportLog.hotel_id != None,  # noqa: E711
                      HotelExportLog.assignment_ids != None))  # noqa: E711
    if hotel_id:
        listed = listed.filter(HotelExportLog.hotel_id == hotel_id)
    listed = listed.subquery()
    return (session.query(listed).distinct(listed.c.room_id, listed.c.hotel_id)
            .order_by(listed.c.room_id, listed.c.hotel_id, listed.c.exported_at.desc())
            .subquery())


def dropped_rooms(session, hotel_id):
    """This hotel's rooms that an export listed but exports now leave out:
    expired, or cancelled before the hotel confirmed them."""
    latest = _latest_listings(session, hotel_id)
    return (session.query(RoomAssignment)
            .join(HotelRoomInventory, HotelRoomInventory.id == RoomAssignment.inventory_id)
            .join(latest, cast(RoomAssignment.id, String) == latest.c.room_id)
            .filter(HotelRoomInventory.hotel_id == hotel_id, ~RoomAssignment.in_hotel_export)
            .order_by(RoomAssignment.created).all())


def gone_rooms(session, hotel_id=None):
    """[GoneRoom] for each room an export to this hotel (any hotel when None)
    listed that is no longer one of that hotel's rooms, oldest removal first.
    The booking is the one in the latest file that has it; the tracked
    deletion says when it went and what the hotel's number was by then."""
    latest = _latest_listings(session, hotel_id)
    here = (session.query(RoomAssignment.id)
            .join(HotelRoomInventory, HotelRoomInventory.id == RoomAssignment.inventory_id)
            .filter(cast(RoomAssignment.id, String) == latest.c.room_id,
                    HotelRoomInventory.hotel_id == latest.c.hotel_id).exists())
    listings = []
    for room_id, listed_hotel, log_id in session.query(
            latest.c.room_id, latest.c.hotel_id, latest.c.log_id).filter(~here):
        try:
            listings.append((str(uuid.UUID(room_id)), str(listed_hotel), str(log_id)))
        except ValueError:
            continue
    if not listings:
        return []

    ids = {room_id for room_id, _, _ in listings}
    logs = {str(entry.id): entry for entry in session.query(HotelExportLog).filter(
        HotelExportLog.id.in_({log_id for _, _, log_id in listings}))}
    deletions = _tracked_deletions(session, ids)
    moved = {str(ra.id): ra for ra in session.query(RoomAssignment).filter(RoomAssignment.id.in_(ids))}

    files, gone = {}, []
    for room_id, listed_hotel, log_id in listings:
        entry = logs[log_id]
        if log_id not in files:
            files[log_id] = _stored_bookings(entry)
        saved = files[log_id].get(room_id)
        if saved is None:
            # That file is not on this server; try the ones before it.
            for older in (session.query(HotelExportLog)
                          .filter(HotelExportLog.export_type == 'room_export',
                                  HotelExportLog.hotel_id == listed_hotel,
                                  HotelExportLog.assignment_ids.has_key(room_id),
                                  HotelExportLog.exported_at < entry.exported_at)
                          .order_by(HotelExportLog.exported_at.desc())):
                saved = _stored_bookings(older).get(room_id)
                if saved is not None:
                    break

        room = moved.get(room_id)
        deleted_at, deleted_by, snapshot = (None, '', {}) if room else deletions.get(room_id, (None, '', {}))
        booking = _as_booking(saved) if saved is not None else _from_snapshot(session, room_id, snapshot)
        removed_at = (room.last_modified_at or room.last_updated) if room else deleted_at
        gone.append(GoneRoom(
            room_id, listed_hotel, booking, entry, removed_at=removed_at or entry.exported_at,
            inventory_id=snapshot.get('inventory_id'),
            hotel_number=snapshot.get('hotel_confirmation_number') or booking.get('hotel_confirmation_number'),
            moved_to=room, removed_by=deleted_by, attendee_id=snapshot.get('attendee_id')))
    return sorted(gone, key=lambda g: g.removed_at)


def earlier_bookings(session, hotel_id, inventory_ids=None):
    """Bookings for the rooms earlier exports to this hotel listed that its
    exported rooms no longer cover: dropped rooms as they stand, gone rooms
    as last sent and marked deleted. A pull scoped to some of the hotel's
    blocks leaves out rooms known to be in its other blocks."""
    dropped, gone = dropped_rooms(session, hotel_id), gone_rooms(session, hotel_id)
    if inventory_ids:
        inventory_ids = {str(i) for i in inventory_ids}
        blocks = {str(i) for (i,) in session.query(HotelRoomInventory.id).filter_by(hotel_id=hotel_id)}
        dropped = [ra for ra in dropped if str(ra.inventory_id) in inventory_ids]
        gone = [g for g in gone if g.inventory_id in inventory_ids or g.inventory_id not in blocks]
    return [booking_dict(ra, ra.lottery_application) for ra in dropped] + [g.export_booking() for g in gone]


def unconfirmed_gone_rooms(session):
    """Rooms gone from a hotel that it never gave its confirmation number
    for, so it may not find its own booking to cancel. Newest first."""
    return [g for g in reversed(gone_rooms(session)) if not g.hotel_number]
