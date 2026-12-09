import json
import re
import secrets
import uuid
import cherrypy
import logging
from datetime import datetime, timedelta
from dateutil import parser as dateparser
from pytz import UTC
from sqlalchemy.orm.exc import NoResultFound

from uber.config import c
from uber.custom_tags import readable_join
from uber.decorators import all_renderable, ajax, ajax_gettable, requires_account
from uber.errors import HTTPRedirect
from uber.forms import load_forms
from uber.models import Attendee, LotteryApplication, RoomAssignment
from uber.models.hotel import (RoomAssignmentInvite, OverflowReveal,
                               OverflowRevealLink)
from uber.hotel.queries import occupant_stay_dates
from uber.hotel.waitlist import WaitlistError, resize_assignment
from uber.email import EmailService
from uber.hotel.service import email_room_change
from uber.utils import (RegistrationCode, check_csrf, redirect_with_params,
                        validate_model, get_age_from_birthday,
                        normalize_email_legacy)

log = logging.getLogger(__name__)



def _room_url(assignment_id, attendee_id='', message=''):
    """Per-room editor URL (`room?id=...&attendee_id=...&message=...`),
    fully quoted for `raise HTTPRedirect(_room_url(...))` with no further
    substitution (see redirect_with_params for the HTTPRedirect footgun).
    `id` is always present, even when empty, so the room handler renders
    its own "Room not found." bounce."""
    from urllib.parse import quote
    return redirect_with_params('room?id=' + quote(str(assignment_id)),
                                attendee_id=attendee_id, message=message)


def _require_post_csrf(params, redirect):
    """Guard for the attendee-facing lottery-entry mutators.

    Two things every one of them needs and none of them had: a mutation
    must never fire on a bare GET (a prefetch, a crawler, or a stray
    `<img src>` would silently run it), and every POST must carry a
    valid CSRF token. `redirect` is where a non-POST request is bounced.

    Mirrors `_require_post_csrf` in hotel_lottery_admin and the same gate
    `room_action` applies to the per-room handlers below.
    """
    if cherrypy.request.method != 'POST':
        raise HTTPRedirect(redirect)
    check_csrf(params.get('csrf_token'))


def _lock_message(ra):
    if ra.staff_managed:
        return 'This room is assigned by staffing and cannot be changed here.'
    if ra.export_locked:
        return 'Your booking has been sent to the hotel. Please contact your hotel to make changes.'
    return 'Your room is now locked. Please contact your hotel to make changes.'


def _require_unlocked(ra, attendee_id='', card=False):
    """Redirect back to the room editor if the room is locked. Card details
    (`card=True`) are never locked, so a room can still be secured before its
    card deadline."""
    if not card and ra.changes_locked:
        raise HTTPRedirect(_room_url(ra.id, attendee_id, message=_lock_message(ra)))


def _require_live(ra, attendee_id=''):
    """Raise HTTPRedirect back to the room page if the assignment no longer
    holds inventory. Expired and cancelled rows stay on file as a record, and
    their inventory may already belong to someone else."""
    if not ra.is_live:
        raise HTTPRedirect(_room_url(
            ra.id, attendee_id,
            message="This room is no longer active and can't be changed."))


def room_action(func=None, *, allow='leader', allow_inactive=False, card=False):
    """Boilerplate wrapper for POST-only per-room mutations.

    Handles what every such handler repeats by hand: bounce GETs back to
    the room page, check CSRF, resolve `assignment_id` to a RoomAssignment
    (consistent "Room not found." redirect), refuse locked rooms,
    refuse rooms that are no longer live, and verify the acting viewer may
    touch the room at all. By default only the room leader (booker) or a
    Hotel Lottery Admin passes; `allow='occupant'` also admits current
    occupants (e.g. leaving a room). `allow_inactive=True` admits expired
    and cancelled rooms, for actions that stay meaningful after the room
    is released. `card=True` marks card details (see _require_unlocked).
    The wrapped handler receives the resolved row as `ra`:

        @requires_account(Attendee)
        @room_action
        def my_action(self, session, ra, attendee_id='', **params): ...
    """
    from functools import wraps

    def decorate(fn):
        @wraps(fn)
        def wrapper(self, session, assignment_id=None, attendee_id='',
                    csrf_token=None, **params):
            if cherrypy.request.method != 'POST':
                raise HTTPRedirect(_room_url(assignment_id or '', attendee_id))
            check_csrf(csrf_token)
            ra = (session.query(RoomAssignment).get(assignment_id)
                  if assignment_id else None)
            if not ra or not ra.is_released:
                raise HTTPRedirect('rooms?message={}', 'Room not found.')
            _require_unlocked(ra, attendee_id, card=card)
            _require_room_access(session, ra, attendee_id,
                                 allow_occupant=(allow == 'occupant'))
            if not allow_inactive:
                _require_live(ra, attendee_id)
            return fn(self, session, ra=ra, attendee_id=attendee_id, **params)
        return wrapper

    if func is not None:
        return decorate(func)
    return decorate


def _check_stay_window(new_ci, new_co):
    """Attendee-entered stay dates must be at least one night and sit
    inside the lottery's check-in / check-out window (the same bounds
    the lottery entry form and secure_room enforce). Returns an error
    message, or None when the dates are acceptable.
    """
    if new_co <= new_ci:
        return 'Check-out must be at least one night after check-in.'
    ci_start = c.HOTEL_LOTTERY_CHECKIN_START.date() if c.HOTEL_LOTTERY_CHECKIN_START else None
    co_end = c.HOTEL_LOTTERY_CHECKOUT_END.date() if c.HOTEL_LOTTERY_CHECKOUT_END else None
    if (ci_start and new_ci < ci_start) or (co_end and new_co > co_end):
        return ('Rooms are available from {} to {}. Please choose dates '
                'within that range.'.format(
                    ci_start.strftime('%a %b %-d') if ci_start else 'the event start',
                    co_end.strftime('%a %b %-d') if co_end else 'the event end'))
    return None


def _require_room_access(session, ra, attendee_id='', allow_occupant=False):
    """Ownership gate for per-room mutations: the acting viewer must be
    the room's leader (booker), or with allow_occupant=True a current
    occupant. Hotel Lottery Admins always pass. The read path enforces
    the same rule in `_render_room_detail`; every write path must apply
    it too, or any logged-in attendee holding an assignment UUID could
    edit someone else's room.
    """
    from uber.hotel.perms import is_lottery_admin
    if is_lottery_admin():
        return
    if attendee_id:
        _require_view_as_attendee(session, attendee_id)
        viewer = session.attendee(attendee_id)
    else:
        viewer = _viewer_attendee(session)
    if viewer:
        if viewer.id == ra.attendee_id:
            return
        if allow_occupant and any(
                o.id == viewer.id for o in (ra.occupants or [])):
            return
    raise HTTPRedirect('rooms?message={}',
                       'You do not have access to that room.')


def _open_seats(session, ra):
    """How many more people can be added to this room (occupants +
    pending invites combined). Capacity comes from the inventory."""
    cap = ra.inventory.capacity if ra.inventory else 0
    occupant_count = len(getattr(ra, 'occupants', None) or [])
    pending = (session.query(RoomAssignmentInvite)
               .filter_by(room_assignment_id=ra.id).count())
    return max(0, cap - occupant_count - pending)


def _generate_invite_token():
    """Short URL-safe code (~10 chars). Doubles as the redeem code
    shown to the leader for out-of-band sharing."""
    return secrets.token_urlsafe(8)[:12]


def _effective_vault_reference(ra):
    """The vault scope a card for this room belongs to. Mirrors the
    logic in `create_vault_session`: prefer the inventory's explicit
    `vault_reference`, else a per-hotel fallback, else 'default'.

    A vaulted card token is only valid within its own reference, so two
    rooms can share a card iff their effective references match (e.g. a
    suite and its connectors at the same hotel)."""
    inv = ra.inventory
    if inv and inv.vault_reference:
        return inv.vault_reference
    if inv:
        return f"hotel_{inv.hotel_id}"
    return "default"


def _card_reuse_sources(session, ra):
    """The booker's other rooms whose vaulted card could secure this one:
    a card on file AND the same effective vault reference (a token is only
    valid within its own vault scope). Callers layer on their own extra
    filters (live-only, has-billing-address) and presentation."""
    if not ra.attendee_id:
        return []
    target_ref = _effective_vault_reference(ra)
    return [other for other in
            session.query(RoomAssignment)
            .filter(RoomAssignment.attendee_id == ra.attendee_id,
                    RoomAssignment.id != ra.id,
                    RoomAssignment.is_released,
                    RoomAssignment.cc_token.isnot(None)).all()
            if _effective_vault_reference(other) == target_ref]


def _resolve_assignment(session, assignment_id, application=None, *,
                        match_application=False, statuses='live',
                        require_cc=None, without_card=False):
    """Resolve a RoomAssignment by id, or fall back to the application's
    earliest primary (non-connector) assignment.

    Shared skeleton for confirm / decline / secure_room / edit_room:

      * assignment_id, when given, is looked up directly. With
        match_application=True a row belonging to a different
        application is discarded (falling through to the default pick);
        otherwise the caller does its own post-checks.
      * The fallback queries the application's assignments with
        parent_assignment_id IS NULL, ordered by assigned check-in
        (nulls first), filtered by:
          - statuses: 'live' for RoomAssignment.is_live, or an iterable
            of exact status consts;
          - require_cc filters payment_type through the require_cc
            hybrid (True keeps card-guaranteed types, False the rest);
          - without_card=True adds cc_token IS NULL.

    Rows from a lottery run that hasn't been awarded yet are never
    returned (see RoomAssignment.is_released).

    Returns the row or None; callers keep their own error redirects.
    """
    ra = None
    if assignment_id:
        ra = session.query(RoomAssignment).get(assignment_id)
        if ra and not ra.is_released:
            ra = None
        if match_application and ra and (
                application is None
                or ra.lottery_application_id != application.id):
            ra = None
    if not ra and application is not None:
        filters = [
            RoomAssignment.lottery_application_id == application.id,
            RoomAssignment.parent_assignment_id.is_(None),
            RoomAssignment.is_released,
        ]
        if statuses == 'live':
            filters.append(RoomAssignment.is_live)
        elif statuses:
            filters.append(RoomAssignment.status.in_(list(statuses)))
        if require_cc is not None:
            filters.append(RoomAssignment.require_cc if require_cc
                           else ~RoomAssignment.require_cc)
        if without_card:
            filters.append(RoomAssignment.cc_token.is_(None))
        ra = (session.query(RoomAssignment)
              .filter(*filters)
              .order_by(RoomAssignment.assigned_check_in_date.asc().nullsfirst())
              .first())
    return ra


def _secure_flow_assignment(session, assignment_id, *, token=None,
                            require_token=False):
    """Shared guard chain for the ajax card-capture endpoints
    (create_vault_session / save_card_token / secure_room_callback):
    resolve the assignment, refuse non-live rooms,
    and (optionally) require a card token.

    Returns (assignment, error) where exactly one is None. The error is
    the exact ``{'error': ...}`` dict the endpoints have always
    returned, so callers just ``return error`` untouched.
    """
    ra = (session.query(RoomAssignment).get(assignment_id)
          if assignment_id else None)
    # Same booker gate as the secure_room page; reported as not-found so the id isn't confirmed.
    if not ra or not ra.is_released or not _can_view_as_attendee(session, ra.attendee_id):
        return None, {'error': 'Assignment not found.'}
    if not ra.is_live:
        return None, {'error': 'This room is not in a state that can be secured.'}
    if require_token and not token:
        return None, {'error': 'No card token received.'}
    return ra, None


def _captured_at(ra):
    return ra.cc_captured_at.isoformat() if ra.cc_captured_at else ''


def _render_room_detail(session, assignment_id, attendee_id, message):
    """Per-room editor context. Module-level so the @all_renderable
    machinery doesn't wrap it as a renderable handler (which would
    have CherryPy looking for `hotel_lottery/_render_room_detail.html`).
    """
    ra = session.query(RoomAssignment).get(assignment_id)
    if not ra or not ra.is_released:
        raise HTTPRedirect('rooms?message={}', 'Room not found.')

    # Resolve the viewer's attendee - explicit attendee_id wins (admin
    # support flows can pass one), otherwise fall back to whichever
    # attendee is logged in.
    viewer = None
    if attendee_id:
        # Cross-attendee viewing requires Hotel Lottery Admin OR the
        # attendee belonging to the logged-in attendee account.
        _require_view_as_attendee(session, attendee_id)
        viewer = session.attendee(attendee_id)
    else:
        viewer = _viewer_attendee(session)
    if not viewer:
        # `/preregistration/homepage` crashes if the requester is
        # logged in as an admin with no AttendeeAccount, so route
        # the dead-end to the landing page instead.
        raise HTTPRedirect('/landing/index?message={}',
                           'Please log in as an attendee to view this room.')

    is_leader = (viewer.id == ra.attendee_id)
    is_occupant = any(o.id == viewer.id for o in (ra.occupants or []))
    if not is_leader and not is_occupant:
        raise HTTPRedirect('rooms?message={}',
                           'You do not have access to that room.')

    # Pending invites + capacity. Leader-only data; guests see only
    # the room itself.
    pending_invites = []
    open_seats = 0
    if is_leader:
        pending_invites = (session.query(RoomAssignmentInvite)
                           .filter_by(room_assignment_id=ra.id)
                           .order_by(RoomAssignmentInvite.created.asc()).all())
        open_seats = _open_seats(session, ra)

    # Cross-room copy candidates: every distinct occupant across the
    # leader's OTHER rooms (excludes this one and the leader themselves).
    # Also collect the leader's OTHER rooms once so we can reuse the
    # query for the card-reuse picker below.
    copy_candidates = []
    card_source_rooms = []
    if is_leader:
        other_rooms = (session.query(RoomAssignment)
                       .filter(RoomAssignment.attendee_id == viewer.id,
                               RoomAssignment.id != ra.id,
                               RoomAssignment.is_live,
                               RoomAssignment.is_released).all())
        seen_ids = {o.id for o in (ra.occupants or [])}
        for other in other_rooms:
            for occ in (other.occupants or []):
                if occ.id in seen_ids or occ.id == viewer.id or not occ.can_hold_hotel_room:
                    continue
                seen_ids.add(occ.id)
                copy_candidates.append(occ)

        # Card-reuse candidates: the leader's other live rooms that
        # already have a card on file AND share this room's vault scope
        # (so the token is actually valid here). Only offered when this
        # room takes a card.
        if ra.require_cc:
            card_source_rooms = [
                other for other in _card_reuse_sources(session, ra)
                if other.is_live]

    return {
        'assignment': ra,
        'viewer': viewer,
        'is_leader': is_leader,
        'application': ra.lottery_application,
        'pending_invites': pending_invites,
        'open_seats': open_seats,
        'copy_candidates': copy_candidates,
        'card_source_rooms': card_source_rooms,
        'message': message,
        'vault_enabled': c.VAULT_ENABLED,
        'stay_dates': occupant_stay_dates(session, [ra.id])[ra.id] if ra.staff_managed else {},
    }


def _viewer_attendee(session):
    """Resolve the currently-logged-in viewer to their Attendee record.
    """
    aa = session.current_attendee_account()
    if aa and aa.attendees:
        # Multi-badge accounts: prefer the badge with actual hotel
        # involvement (booked or occupied rooms) over an arbitrary
        # first badge. Handlers acting on a specific room should
        # still pass attendee_id explicitly.
        with_rooms = [a for a in aa.attendees
                      if any(ra.is_live for ra in a.released_room_assignments)
                      or a.released_occupied_rooms]
        if with_rooms:
            return with_rooms[0]
        return next((a for a in aa.attendees if a.can_hold_hotel_room), aa.attendees[0])
    admin = session.current_admin_account()
    if admin and admin.attendee:
        return admin.attendee
    return None


def _attendee_account_owns(session, attendee_id):
    """True if the currently-logged-in attendee account claims the
    given attendee_id among its attendees. Used as the non-admin
    branch of the view-as-attendee access gate."""
    if not attendee_id:
        return False
    aa = session.current_attendee_account()
    if not aa:
        return False
    return any(str(a.id) == str(attendee_id) for a in (aa.attendees or []))


def _admin_account_is(session, attendee_id):
    """True if the logged-in admin account is linked to this attendee,
    i.e. a staffer viewing their own badge. Staff who log in with their
    admin (e.g. Google Workspace) identity may have no attendee account
    on the request at all; requires_account already lets them through
    for their own badge, so the hotel gate must too."""
    if not attendee_id:
        return False
    admin = session.current_admin_account()
    return bool(admin and admin.attendee_id
                and str(admin.attendee_id) == str(attendee_id))


def _can_view_as_attendee(session, attendee_id):
    """Authorization for the attendee-facing hotel pages when an
    explicit `?attendee_id=X` is supplied.

    Three paths are permitted:
      1. The requester is a global Hotel Lottery Admin (lottery
         support staff viewing/editing any attendee's records).
      2. The requester is logged into the AttendeeAccount that owns
         the target attendee (the normal multi-attendee household
         case - one account, multiple attendees).
      3. The requester's admin account is linked to the target
         attendee - the same person, logged in as staff.

    Anything else - including admins without hotel_lottery_admin
    access, or attendees trying to pry at someone else's URL - is
    rejected. The lottery admin path is the *only* mechanism by
    which one human can view a different human's hotel pages, and
    by design that's the same population that already sees the
    "View as Attendee" button in /hotel_lottery_admin/.
    """
    from uber.hotel.perms import is_lottery_admin
    if is_lottery_admin():
        return True
    return (_attendee_account_owns(session, attendee_id)
            or _admin_account_is(session, attendee_id))


def _require_view_as_attendee(session, attendee_id, redirect='rooms'):
    """Hard gate: raise HTTPRedirect to landing if the requester isn't
    allowed to view the given attendee. Use at the top of every
    attendee-facing handler that accepts an explicit attendee_id."""
    if _can_view_as_attendee(session, attendee_id):
        return
    raise HTTPRedirect(
        '/landing/index?message={}',
        'You do not have permission to view that attendee.')


def _stamp_entry_started(application):
    """Stamp entry_started and capture the request metadata the first
    time an application is touched. Idempotent - an already-started
    entry keeps its original timestamp and metadata."""
    if application.entry_started:
        return
    application.entry_started = datetime.now()
    application.entry_metadata = {
        'ip_address': cherrypy.request.headers.get('X-Forwarded-For', cherrypy.request.remote.ip),
        'user_agent': cherrypy.request.headers.get('User-Agent', ''),
        'referer': cherrypy.request.headers.get('Referer', '')}


# Admin-only forms (LotteryAdminInfo) go through hotel_lottery_admin's own validator.
ATTENDEE_LOTTERY_FORMS = {'LotteryInfo', 'RoomLottery', 'SuiteLottery', 'LotteryConfirm', 'LotteryRoomGroup'}


def _join_room_group(session, application, group_id):
    message, got_new_conf_num = '', None

    try:
        room_group = session.lottery_application(group_id)
    except NoResultFound:
        message = f"No {c.HOTEL_LOTTERY_GROUP_TERM.lower()} found!"
    else:
        if not room_group.room_group_name or room_group.parent_application_id:
            message = f"No {c.HOTEL_LOTTERY_GROUP_TERM.lower()} found!"
        elif len(room_group.valid_group_members) >= _max_room_capacity_for_group(session, room_group):
            message = f"This {c.HOTEL_LOTTERY_GROUP_TERM.lower()} is full."
        elif room_group.is_staff_entry and not application.qualifies_for_staff_lottery:
            message = f"You are not eligible to join this {c.HOTEL_LOTTERY_GROUP_TERM.lower()}."
        elif room_group.locked:
            message = f"This {c.HOTEL_LOTTERY_GROUP_TERM.lower()} is locked."
    if message:
        return message, got_new_conf_num
    
    if application.entry_type != c.GROUP_ENTRY and application.status not in [c.COMPLETE, c.NEEDS_CONFIRMATION]:
        # We can revert to a completed app if the attendee leaves the group,
        # but it's too messy for incomplete apps, so we clear them instead
        defaults = LotteryApplication().to_dict()
        for attr in defaults:
            if attr not in ['id', 'attendee_id', 'response_id',
                            'cellphone',
                            'terms_accepted', 'data_policy_accepted',
                            'entry_started', 'entry_metadata']:
                setattr(application, attr, defaults.get(attr))
    elif application.entry_type != c.GROUP_ENTRY:
        application.confirmation_num = ''
        got_new_conf_num = True

    _stamp_entry_started(application)

    application.status = c.COMPLETE
    application.entry_type = c.GROUP_ENTRY
    application.last_submitted = datetime.now()
    application.attendee.hotel_eligible = False
    application.parent_application = room_group
    if application.is_staff_entry and not application.parent_application.is_staff_entry:
        application.is_staff_entry = False
    elif application.parent_application.is_staff_entry:
        application.is_staff_entry = True

    return message, got_new_conf_num


def _is_post_cutoff(application):
    """True when this entry is being accepted past the standard lottery
    form deadline - i.e. the global form window is closed but a
    LotteryRun with apply_cutoff=False is still letting entries through.

    Drives the post-cutoff banner in the confirmation email.
    """
    if application.is_staff_entry:
        return not c.STAFF_HOTEL_LOTTERY_IN_WINDOW
    if application.qualifies_for_staff_lottery:
        return not c.STAFF_HOTEL_LOTTERY_IN_WINDOW and not c.HOTEL_LOTTERY_IN_WINDOW
    return not c.HOTEL_LOTTERY_IN_WINDOW


def _max_room_capacity_for_group(session, application):
    """Largest awarded-room capacity minus the leader, with a sensible
    fallback. Used to cap group invites - the leader can rotate
    occupants per-room via the M2M, but the group size is bounded by
    the largest room they've actually been awarded.
    """
    capacities = [
        (ra.inventory.capacity if ra.inventory else 0)
        for ra in (session.query(RoomAssignment)
                   .filter(RoomAssignment.lottery_application_id == application.id,
                           RoomAssignment.is_live,
                           RoomAssignment.is_released)
                   .all())
    ]
    if not capacities:
        return 3
    return max(0, max(capacities) - 1)


def _disband_room_group(session, application, commit=True):
    old_room_group_name = application.room_group_name
    application.room_group_name = ''
    application.invite_code = ''

    for member in list(application.group_members):
        member = _reset_group_member(member)
        session.add(member)
        if commit:
            session.commit()
        EmailService.queue_email(
            session, 'hotel_lottery_group_removed', member,
            subject=f'{c.EVENT_NAME} Lottery {c.HOTEL_LOTTERY_GROUP_TERM} "{old_room_group_name}" Disbanded',
            data={
            'parent': application, 'old_room_group_name': old_room_group_name})

    application.release_invites(session)
    if commit:
        session.commit()


def delete_transferred_entry(session, application):
    """Delete a transferred badge's lottery entry, disbanding or leaving its group first."""
    leader = application.parent_application
    if application.room_group_name:
        _disband_room_group(session, application, commit=False)
    else:
        application.release_invites(session)
        for member in list(application.group_members):
            session.add(_reset_group_member(member))

    if leader:
        EmailService.queue_email(
            session, 'hotel_lottery_group_member_left', leader,
            subject=f'{application.attendee.first_name} has left your {c.EVENT_NAME} Lottery {c.HOTEL_LOTTERY_GROUP_TERM}',
            data={'member_name': application.attendee.full_name})
    session.delete(application)


def _hand_over_group(session, application, new_leader):
    """Make `new_leader` the head of `application`'s group; the old leader
    becomes a member. Returns every application in the group."""
    leader_entry = application.to_dict()
    defaults = LotteryApplication().to_dict()

    # Room state is not copied here: it lives on `RoomAssignment` rows,
    # which already carry `lottery_application_id` pointing at the
    # leader's application.
    for attr in ['earliest_checkin_date', 'latest_checkin_date', 'earliest_checkout_date', 'latest_checkout_date',
                 'hotel_preference', 'room_type_preference', 'wants_ada', 'ada_requests',
                 'room_opt_out', 'suite_type_preference', 'suite_terms_accepted', 'guarantee_policy_accepted',
                 'room_group_name',
                 'status', 'entry_type', 'current_step']:
        setattr(new_leader, attr, leader_entry.get(attr))
        setattr(application, attr, defaults.get(attr))

    all_group_members = application.group_members + [application]
    for member in all_group_members:
        if member != new_leader:
            member.parent_application_id = new_leader.id
            session.add(member)

    application.status = new_leader.status
    application.entry_type = c.GROUP_ENTRY
    new_leader.parent_application_id = None
    return all_group_members


def release_badge_from_hotel(session, attendee):
    """Drop a badge's hotel ties when it is transferred away: it leaves every
    live room it sleeps in and its lottery entry is deleted. A group passes to
    whoever now leads the entry's room, or is disbanded."""
    for ra in list(attendee.occupied_rooms):
        if ra.is_live:
            ra.occupants.remove(attendee)
            session.add(ra)
            if ra.is_released and ra.attendee_id != attendee.id:
                email_room_change(session, 'hotel_room_occupant_left', ra.attendee, ra,
                                   occupant_name=attendee.full_name, transferred=True)

    # A pending award the attendee never saw goes with them.
    for ra in list(attendee.active_room_assignments):
        if not ra.is_released:
            session.delete(ra)

    app = attendee.lottery_application
    if not app:
        return

    handed_off = [ra for ra in session.query(RoomAssignment).filter_by(lottery_application_id=app.id)
                  if ra.is_live and ra.attendee_id != attendee.id]
    heirs = {ra.id: ra.attendee.lottery_application for ra in handed_off if ra.attendee}
    members = list(app.group_members)
    heir = next((entry for entry in heirs.values() if entry in members), None)
    if heir:
        for member in _hand_over_group(session, app, heir):
            if member != app:
                EmailService.queue_email(
                    session, 'group_lottery_leader_changed', member,
                    subject=f'{c.EVENT_NAME} Lottery {c.HOTEL_LOTTERY_GROUP_TERM} Leader Changed',
                    data={'old_leader': app, 'old_leader_name': app.group_leader_name,
                          'new_leader': heir, 'new_leader_name': heir.group_leader_name})
    elif members:
        _disband_room_group(session, app, commit=False)

    for ra in handed_off:
        entry = heir or heirs.get(ra.id)
        ra.lottery_application_id = entry.id if entry else None
        session.add(ra)
    session.flush()
    for entry in {e.id: e for e in [heir, *heirs.values()] if e}.values():
        entry.sync_award_status(session)
    # Stale after the re-parenting above; a delete would null the members' new parent.
    session.expire(app, ['group_members'])
    delete_transferred_entry(session, app)


def _reset_group_member(application):
    if application.guarantee_policy_accepted and not application.finalized and c.REVERT_DISBANDED_GROUP_MEMBERS:
        if application.suite_type_preference:
            application.entry_type = c.SUITE_ENTRY
        else:
            application.entry_type = c.ROOM_ENTRY
        application.last_submitted = datetime.now()
    else:
        application.entry_type = None
        application.status = c.WITHDRAWN
        application.terms_accepted = False
        application.data_policy_accepted = False
        application.attendee.restore_crash_space_eligibility()
    
    if application.status == c.COMPLETE and c.STAFF_HOTEL_LOTTERY_OPEN and application.qualifies_for_staff_lottery:
        application.is_staff_entry = True
    else:
        application.is_staff_entry = False

    application.parent_application = None
    application.confirmation_num = ''
    return application


def _clear_application(application, status=c.WITHDRAWN):
    application.attendee.restore_crash_space_eligibility()
    keep_attrs = [
        'id', 'attendee_id', 'response_id', 'cellphone']

    defaults = LotteryApplication().to_dict()
    for attr in defaults:
        if attr not in keep_attrs:
            setattr(application, attr, defaults.get(attr))
    application.status = status
    return application


def _queue_entry_confirmation(session, application, action_str):
    """Queue the "your lottery entry is confirmed" email.

    Shared by every handler that re-affirms an existing entry without
    walking the attendee back through the entry form
    (`enter_attendee_lottery`, `reenter_lottery`); `action_str` is the
    phrase the template drops into "Thank you for <action_str>".
    """
    EmailService.queue_email(
        session, 'hotel_lottery_confirmation', application,
        subject=c.EVENT_NAME_AND_YEAR + f' {application.entry_type_label} Lottery Confirmation',
        data={
            'maybe_swapped': False,
            'new_conf': False,
            'post_cutoff': _is_post_cutoff(application),
            'action_str': action_str,
        })


def _queue_room_secured_email(session, ra):
    """Queue the per-room "Hotel Lottery Award Confirmed!" email for a
    room the attendee just secured."""
    EmailService.queue_email(session, 'hotel_lottery_secured', ra)


def _return_link(attendee_id):
    if c.ATTENDEE_ACCOUNTS_ENABLED:
        return "../preregistration/homepage?"
    else:
        return f"../preregistration/confirm?id={attendee_id}&"


def _entry_form_context(session, application, include_suites):
    """Pricing and room-type availability data shared by both entry forms.

    Staff rates only ship when the entrant qualifies for them. Suite pages
    also carry room blocks, since a suite entry can fall back to the room
    lottery via room_opt_out.
    """
    from uber.hotel.pricing import entry_pricing_config
    from uber.hotel.queries import active_inventory_type_map
    from uber.models.hotel import LotteryRoomType

    show_staff_rates = bool(c.STAFF_HOTEL_LOTTERY_OPEN
                            and application.qualifies_for_staff_lottery)
    type_names = {str(rt.id): rt.name for rt in
                  session.query(LotteryRoomType).filter_by(active=True).all()}
    return {
        'pricing_config': entry_pricing_config(
            session, include_rooms=True, include_suites=include_suites,
            show_staff_rates=show_staff_rates),
        'availability_config': {
            'room': active_inventory_type_map(session, is_suite=False),
            'suite': active_inventory_type_map(session, is_suite=True),
            'type_names': type_names,
        },
    }


@all_renderable(public=True)
class Root:
    @ajax_gettable
    def overflow_reveal(self, session, token=None, **params):
        """Public page (token-gated). Pre-reveal: countdown. Post-reveal:
        renders the booking links. The page polls itself near the reveal
        time so attendees don't need to refresh manually.
        """
        reveal, link = self._resolve_reveal_token(session, token)
        if not token:
            return {'error': 'missing-token'}
        if not reveal:
            return {'error': 'invalid-token'}
        if not reveal.active:
            return {'error': 'inactive'}
        access_error = self._reveal_access_error(session, reveal, link)
        if access_error:
            return {'error': access_error}

        self._stamp_reveal_click(session, reveal, link)

        now = datetime.now(c.EVENT_TIMEZONE) if reveal.reveal_at else None
        is_revealed = reveal.reveal_at and reveal.reveal_at <= now
        return {
            'reveal_name': reveal.name,
            'reveal_at_iso': reveal.reveal_at.isoformat() if reveal.reveal_at else None,
            'is_revealed': bool(is_revealed),
            'booking_links': reveal.booking_links if is_revealed else [],
        }

    def _resolve_reveal_token(self, session, token):
        """(reveal, link) for a token, or (None, None).

        A token is either one attendee's unique link or the reveal's shared
        token. Shared views have no row to stamp, so their clicks are only
        counted in aggregate.
        """
        if not token:
            return None, None
        link = session.query(OverflowRevealLink).filter_by(token=token).first()
        if link:
            return link.overflow_reveal, link
        reveal = session.query(OverflowReveal).filter(
            OverflowReveal.shared_token == token,
            OverflowReveal.shared_token != '').first()
        return reveal, None

    def _reveal_access_error(self, session, reveal, link):
        """Return None if this viewer may see the reveal, else an error key.

        requires_account cannot be used here: it keys off an id parameter and
        a model lookup, and these endpoints are token-keyed with no id.

        A unique link must belong to the viewer, so forwarding one does not
        hand over access.
        """
        if not reveal.enforces_login:
            return None

        from uber.hotel.perms import is_lottery_admin
        if is_lottery_admin():
            return None

        viewer = _viewer_attendee(session)
        if not viewer:
            return 'login-required'
        if link is not None:
            owns = (_attendee_account_owns(session, link.attendee_id)
                    or _admin_account_is(session, link.attendee_id))
            return None if owns else 'wrong-account'
        return None if viewer.hotel_lottery_eligible else 'wrong-account'

    def _stamp_reveal_click(self, session, reveal, link):
        if link is not None:
            if not link.clicked_at:
                link.clicked_at = datetime.now(UTC)
                session.add(link)
                session.commit()
            return
        reveal.shared_clicks = (reveal.shared_clicks or 0) + 1
        session.add(reveal)
        session.commit()

    # Plain HTML view (the email links point here; the JS-poll variant uses
    # the ajax endpoint above when polling for reveal time).
    def overflow_reveal_page(self, session, token=None, message=''):
        # No CSRF gate on purpose: this is a public, token-authenticated
        # landing page opened by GET straight from an email. The token IS
        # the credential (there's no ambient session authority to forge
        # against), and the only write is stamping `clicked_at` once.
        if not token:
            raise HTTPRedirect('../preregistration/homepage')
        reveal, link = self._resolve_reveal_token(session, token)
        if not reveal or not reveal.active:
            return {'error': 'invalid-token', 'message': message}
        access_error = self._reveal_access_error(session, reveal, link)
        if access_error:
            # The token comes back so the sign-in link can return here.
            return {'error': access_error, 'token': token, 'message': message}

        self._stamp_reveal_click(session, reveal, link)

        now = datetime.now(c.EVENT_TIMEZONE) if reveal.reveal_at else None
        is_revealed = bool(reveal.reveal_at and reveal.reveal_at <= now)
        return {
            'reveal': reveal,
            'token': token,
            'is_revealed': is_revealed,
            # Passed separately and only once revealed. The template must never
            # read reveal.booking_links, or the URLs ship with the countdown.
            'booking_links': reveal.booking_links if is_revealed else [],
            'message': message,
        }

    @requires_account(LotteryApplication)
    def confirm_interest(self, session, id, csrf_token=None):
        """Stamp last_confirmed_at on a LotteryApplication.

        Visible from the status page when the admin set
        confirmation_requested_at and the attendee hasn't confirmed since.
        A NEEDS_CONFIRMATION entry returns to COMPLETE.
        LotteryRun.confirmation_window_start filters which apps are
        eligible for the next run based on this timestamp.
        """
        if cherrypy.request.method != 'POST':
            raise HTTPRedirect('index?id={}', id)
        check_csrf(csrf_token)
        application = session.lottery_application(id)
        if application.status == c.NEEDS_CONFIRMATION:
            application.status = c.COMPLETE
        application.last_confirmed_at = datetime.now(UTC)
        session.add(application)
        session.commit()
        raise HTTPRedirect(
            'index?id={}&message={}', id,
            "Thanks - your interest in the hotel lottery has been confirmed.")

    @requires_account(Attendee)
    def copy_booking_info(self, session, attendee_id, target_id, source_id,
                          return_to_room='', csrf_token=None):
        """Copy CC vault token + billing address from one of the attendee's
        assignments to another. Both must belong to the same attendee.

        When `return_to_room` is truthy the redirect lands back on the
        target room's editor (the per-room "Card on file" surface posts
        with it set); otherwise it falls back to the rooms list.
        """
        if cherrypy.request.method != 'POST':
            raise HTTPRedirect('rooms?attendee_id={}', attendee_id)
        check_csrf(csrf_token)

        def _fail(msg):
            if return_to_room and target_id:
                raise HTTPRedirect(_room_url(target_id, attendee_id, message=msg))
            raise HTTPRedirect('rooms?attendee_id={}&message={}', attendee_id, msg)

        # attendee_id is caller-supplied: the viewer must be allowed to act
        # as that attendee before we treat their rooms as the viewer's own.
        _require_view_as_attendee(session, attendee_id)
        attendee = session.attendee(attendee_id)
        source = session.query(RoomAssignment).get(source_id)
        target = session.query(RoomAssignment).get(target_id)
        if not source or not target or source.attendee_id != attendee.id \
                or target.attendee_id != attendee.id \
                or not source.is_released or not target.is_released:
            _fail('Assignment not found.')

        if not source.cc_token:
            _fail('That room has no card on file to reuse.')
        # A vaulted token is only valid within its own vault scope, so
        # refuse a cross-hotel copy that would land an unusable token.
        if _effective_vault_reference(source) != _effective_vault_reference(target):
            _fail("That room's card can't be reused here - it belongs to a "
                  "different hotel's payment system.")

        was_secured = target.status == c.SECURED
        target.copy_card_from(source)
        session.add(target)
        session.commit()
        if target.status == c.SECURED and not was_secured:
            _queue_room_secured_email(session, target)
            session.commit()

        msg = 'Card reused from your other room.'
        if return_to_room:
            raise HTTPRedirect(_room_url(target.id, attendee_id, message=msg))
        raise HTTPRedirect('rooms?attendee_id={}&message={}', attendee_id, msg)

    @requires_account(Attendee)
    def room(self, session, id, attendee_id=None, message='', **params):
        """Per-room editor at /hotel_lottery/room?id=X.

        Served from a query-string URL rather than a positional path
        component so the relative asset paths in base.html (which assume
        depth 1 from the host) keep resolving.
        """
        return _render_room_detail(session, id, attendee_id, message)

    @requires_account(Attendee)
    def rooms(self, session, attendee_id=None, message='', **params):
        # List view. Fall back to whichever attendee is logged in.
        if not attendee_id:
            viewer = _viewer_attendee(session)
            if viewer:
                attendee_id = viewer.id
        if not attendee_id:
            # Same dead-end routing as _render_room_detail:
            # `/preregistration/homepage` 500s for a requester with no
            # AttendeeAccount, so send them to the landing page instead.
            raise HTTPRedirect('/landing/index?message={}',
                               'Please log in as an attendee to view '
                               'your rooms.')

        # Cross-attendee viewing (an admin passing ?attendee_id=X for
        # someone other than themselves) requires Hotel Lottery Admin
        # access, or the attendee belonging to the logged-in account.
        _require_view_as_attendee(session, attendee_id)

        attendee = session.attendee(attendee_id)
        assignments = (session.query(RoomAssignment)
                       .filter(RoomAssignment.attendee_id == attendee.id,
                               RoomAssignment.is_released)
                       .order_by(RoomAssignment.assigned_check_in_date
                                 .asc().nullsfirst(),
                                 RoomAssignment.created.asc()).all())

        # Also include rooms where this attendee is an occupant but
        # not the booker (so guests see the rooms they're part of).
        guest_rooms = [ra for ra in attendee.released_occupied_rooms
                       if ra.attendee_id != attendee.id]

        # Connector children render under their live parent suite via the
        # child_assignments relationship. Any other child (the suite is
        # booked by someone else, or is no longer live) gets its own
        # top-level card; the template flags it via is_orphan_connector.
        live_parent_ids = {ra.id for ra in assignments
                           if ra.is_live and not ra.parent_assignment_id}
        top_level = [ra for ra in assignments
                     if ra.parent_assignment_id not in live_parent_ids]

        # Expired and cancelled rooms stay on file as a record but no longer
        # hold inventory, so they get their own read-only section.
        # Staff crash space has no leader, so it is listed the same for
        # the booker and for every roommate.
        return {
            'attendee': attendee,
            'primaries': [ra for ra in top_level if ra.is_live and not ra.staff_managed],
            'guest_in': [ra for ra in guest_rooms if ra.is_live and not ra.staff_managed],
            'crash_rooms': [ra for ra in top_level + guest_rooms if ra.is_live and ra.staff_managed],
            'inactive_rooms': ([ra for ra in top_level if not ra.is_live]
                               + [ra for ra in guest_rooms if not ra.is_live]),
            'message': message,
        }

    # NB: `_render_room_detail` lives as a module-level function below.
    # If it were a Root method, `@all_renderable()` would wrap it like
    # any other handler and CherryPy would look for a template named
    # `hotel_lottery/_render_room_detail.html`.


    @requires_account(Attendee)
    @room_action
    def invite_email(self, session, ra, attendee_id='', email='', **params):
        if _open_seats(session, ra) <= 0:
            raise HTTPRedirect(_room_url(
                ra.id, attendee_id,
                message='Room is at capacity.'))
        email = (email or '').strip()
        if not email:
            raise HTTPRedirect(_room_url(
                ra.id, attendee_id,
                message='Please enter an email address.'))

        token = _generate_invite_token()
        invite = RoomAssignmentInvite(
            room_assignment_id=ra.id,
            invite_token=token,
            email=email,
        )
        session.add(invite)
        session.commit()

        inviter = ra.attendee.full_name if ra.attendee else f'A {c.EVENT_NAME} attendee'
        try:
            EmailService.queue_email(
                session, 'room_occupant_invite', invite,
                subject=f"{inviter} invited you to share a room at {c.EVENT_NAME}")
        except Exception:
            # Bad email or template missing - surface a soft message
            # but keep the invite row so the leader can still hand the
            # code over directly.
            log.exception("Failed to send room invite email")

        raise HTTPRedirect(_room_url(
            ra.id, attendee_id,
            message=f'Invite sent to {email}.'))

    @requires_account(Attendee)
    @room_action
    def invite_code(self, session, ra, attendee_id='', **params):
        if _open_seats(session, ra) <= 0:
            raise HTTPRedirect(_room_url(
                ra.id, attendee_id,
                message='Room is at capacity.'))

        token = _generate_invite_token()
        invite = RoomAssignmentInvite(
            room_assignment_id=ra.id,
            invite_token=token,
        )
        session.add(invite)
        session.commit()
        # Surface the code via the standard message-alert flow so the
        # editor's chrome doesn't sprout an extra inline alert.
        raise HTTPRedirect(_room_url(
            ra.id, attendee_id,
            message=f"New invite code generated: {token}. Share it with "
                    "one friend; they enter it on their own Hotel Rooms "
                    "page."))

    @requires_account(Attendee)
    def cancel_room_invite(self, session, invite_id, attendee_id='',
                           csrf_token=None):
        """Leader-side cancel of a pending RoomAssignmentInvite.

        Named distinctly from the existing application-level lottery-group
        `cancel_invite` handler below so the two routes don't shadow each
        other (Python keeps the last class-body definition; without the
        rename, this method would silently lose to the LotteryApplication
        one and POSTs from the room editor would 500 with a TypeError on
        the wrong-shape arg list).
        """
        if cherrypy.request.method != 'POST':
            raise HTTPRedirect('rooms')
        check_csrf(csrf_token)
        invite = session.query(RoomAssignmentInvite).get(invite_id)
        if not invite:
            raise HTTPRedirect('rooms')
        # Only the room's leader may cancel its invites.
        _require_unlocked(invite.room_assignment, attendee_id)
        _require_room_access(session, invite.room_assignment, attendee_id)
        assignment_id = invite.room_assignment_id
        session.delete(invite)
        session.commit()
        raise HTTPRedirect(_room_url(
            assignment_id, attendee_id,
            message='Invite cancelled.'))

    @requires_account(Attendee)
    def invite(self, session, token='', action='', attendee_id='',
               csrf_token=None):
        """Accept / reject landing page for a room invite token. A miss
        renders the same 'expired' template regardless of the actual
        reason (cancelled, redeemed, never existed) to avoid leaking
        whether a given token was ever real.

        When `attendee_id` is supplied (the view-as-attendee flow - an
        admin or a household account acting for one of its attendees),
        that attendee is the one who joins the room, not whoever's
        cookie is logged in. The id is gated by `_require_view_as_attendee`
        so it can't be used to add an arbitrary attendee.
        """
        invite = (session.query(RoomAssignmentInvite)
                  .filter_by(invite_token=(token or '').strip()).first()) if token else None
        # An invite to a released room reads as expired: the room it offers
        # no longer exists, and its inventory may belong to someone else.
        if invite and not (invite.room_assignment.is_live
                           and invite.room_assignment.is_released):
            invite = None

        if cherrypy.request.method == 'POST' and invite and action:
            check_csrf(csrf_token)

            # Resolve the accepting attendee. An explicit attendee_id
            # (view-as flow) wins, gated by the same access check the
            # rest of the rooms surface uses; otherwise fall back to
            # whoever's logged in.
            if attendee_id:
                _require_view_as_attendee(session, attendee_id)
                acceptor = session.attendee(attendee_id)
            else:
                acceptor = _viewer_attendee(session)
            if not acceptor:
                raise HTTPRedirect('/landing/index?message={}',
                                   'Please log in as an attendee to accept this invite.')

            ra = invite.room_assignment
            if ra.changes_locked:
                raise HTTPRedirect('rooms?message={}', _lock_message(ra))
            if action == 'accept' and not acceptor.can_hold_hotel_room:
                raise HTTPRedirect(
                    'rooms?attendee_id={}&message={}', acceptor.id,
                    f'{acceptor.full_name} does not have a badge that can be given a hotel room.')
            assignment_id = ra.id
            session.delete(invite)
            if action == 'accept' and ra and acceptor.id != ra.attendee_id:
                # Avoid duplicate occupant rows.
                if not any(o.id == acceptor.id for o in (ra.occupants or [])):
                    ra.occupants.append(acceptor)
                    session.add(ra)
            session.commit()
            if action == 'accept':
                raise HTTPRedirect(_room_url(
                    assignment_id, attendee_id or acceptor.id,
                    message='You have joined the room.'))
            raise HTTPRedirect(
                'rooms?attendee_id={}&message={}',
                attendee_id or acceptor.id, 'Invite declined.')

        return {
            'invite': invite,
            'assignment': invite.room_assignment if invite else None,
            'leader': invite.room_assignment.attendee if invite else None,
            'attendee_id': attendee_id,
        }

    @requires_account(Attendee)
    def redeem_code(self, session, code='', attendee_id='', csrf_token=None):
        if cherrypy.request.method != 'POST':
            raise HTTPRedirect('rooms')
        check_csrf(csrf_token)
        code = (code or '').strip()
        invite = (session.query(RoomAssignmentInvite)
                  .filter_by(invite_token=code).first()) if code else None
        if not invite or not invite.room_assignment.is_live \
                or not invite.room_assignment.is_released:
            if attendee_id:
                raise HTTPRedirect(
                    'rooms?attendee_id={}&message={}', attendee_id,
                    'That invite has expired or been cancelled.')
            raise HTTPRedirect(
                'rooms?message={}',
                'That invite has expired or been cancelled.')
        # Carry the view-as attendee_id onto the invite landing page so
        # the accept posts on behalf of the right attendee.
        if attendee_id:
            raise HTTPRedirect('invite?token={}&attendee_id={}', code, attendee_id)
        raise HTTPRedirect('invite?token={}', code)

    @requires_account(Attendee)
    @room_action
    def make_room_leader(self, session, ra, occupant_attendee_id=None,
                         attendee_id='', **params):
        """Transfer the room's booker (leader) role to another occupant.

        The new leader becomes the name on the reservation and gains the
        per-room controls (dates, occupants, securing); the old leader
        stays in the room as a regular occupant. Connector children
        follow the parent so the whole suite stays under one name, and
        the room's lottery application link is left untouched.

        Any card on file belongs to the outgoing leader, so it is removed
        (along with their billing address) and a SECURED room drops back
        to ASSIGNED - the new leader must re-secure with their own card.
        """
        from uber.hotel.perms import is_lottery_admin
        from uber.hotel.service import queue_new_leader_email
        viewer = _viewer_attendee(session)
        if not is_lottery_admin() and (not viewer or viewer.id != ra.attendee_id):
            raise HTTPRedirect(_room_url(
                ra.id, attendee_id,
                message='Only the current room leader may transfer the room.'))

        target = session.attendee(occupant_attendee_id)
        if not target or target not in (ra.occupants or []):
            raise HTTPRedirect(_room_url(
                ra.id, attendee_id,
                message='That person is not an occupant of this room.'))
        if target.id == ra.attendee_id:
            raise HTTPRedirect(_room_url(
                ra.id, attendee_id,
                message=f'{target.first_name} {target.last_name} is already '
                        'the room leader.'))
        if not target.can_hold_hotel_room:
            raise HTTPRedirect(_room_url(
                ra.id, attendee_id,
                message=f'{target.full_name} does not have a badge that can '
                        'be given a hotel room.'))
        new_deadline = None
        if ra.leader_change_blocked:
            if not is_lottery_admin():
                raise HTTPRedirect(_room_url(
                    ra.id, attendee_id,
                    message='The room leader cannot be changed after the credit '
                            'card deadline for this room.'))
            new_deadline = ra.extend_passed_card_deadlines()

        # Any card on file belongs to the outgoing leader, so it comes
        # off (with their billing address) and a SECURED room drops back
        # to ASSIGNED - the new leader re-secures with their own card.
        card_removed = ra.clear_card()
        # The relationship too, so the new leader's email renders with their name.
        ra.attendee = target
        ra.attendee_id = target.id
        session.add(ra)
        for child in ra.child_assignments:
            card_removed = child.clear_card() or card_removed
            child.attendee = target
            child.attendee_id = target.id
            session.add(child)
        queue_new_leader_email(session, ra)
        session.commit()

        message = (f'{target.first_name} {target.last_name} is now the '
                   'room leader.')
        if card_removed:
            message += (' The card on file was removed - they will need to '
                        're-secure the room with their own card.')
        if new_deadline:
            message += f' The card deadline was extended to {new_deadline.strftime("%A, %B %-d")}.'
        raise HTTPRedirect(_room_url(ra.id, attendee_id, message=message))

    @requires_account(Attendee)
    @room_action
    def remove_occupant(self, session, ra, occupant_attendee_id=None,
                        attendee_id='', **params):
        if occupant_attendee_id == ra.attendee_id:
            raise HTTPRedirect(_room_url(
                ra.id, attendee_id,
                message='The room booker cannot be removed.'))

        target = session.attendee(occupant_attendee_id)
        if target and target in (ra.occupants or []):
            ra.occupants.remove(target)
            session.add(ra)
            if ra.is_live and ra.is_released:
                email_room_change(session, 'hotel_room_cancelled_occupant', target, ra, reason='removed',
                                  booker_name=ra.attendee.full_name if ra.attendee else '',
                                  subject=f'You were removed from a {c.EVENT_NAME_AND_YEAR} hotel room')
            session.commit()
        raise HTTPRedirect(_room_url(
            ra.id, attendee_id,
            message='Occupant removed.'))

    @requires_account(Attendee)
    @room_action(allow='occupant', allow_inactive=True)
    def leave_room(self, session, ra, attendee_id='', **params):
        # Whoever's logged in removes themselves; refuse for the booker.
        viewer = _viewer_attendee(session)
        if not viewer:
            raise HTTPRedirect('/landing/index?message={}',
                               'Please log in as an attendee to leave a room.')
        if viewer.id == ra.attendee_id:
            raise HTTPRedirect(_room_url(
                ra.id, attendee_id,
                message='The room booker cannot leave; use Decline instead.'))
        if viewer in (ra.occupants or []):
            ra.occupants.remove(viewer)
            session.add(ra)
            if ra.is_live:
                email_room_change(session, 'hotel_room_occupant_left', ra.attendee, ra,
                                   occupant_name=viewer.full_name, transferred=False)
            session.commit()
        raise HTTPRedirect(
            'rooms?message={}', 'You have left the room.')

    # Each section of the room editor (hotel name, rewards #, special
    # requests) submits to its own POST so the editor doesn't need a
    # single mega-form. All gate on `changes_locked` first.

    @requires_account(Attendee)
    def save_hotel_name(self, session, attendee_id,
                        hotel_first_name='', hotel_last_name='',
                        return_to='rooms', csrf_token=None):
        if cherrypy.request.method != 'POST':
            raise HTTPRedirect(return_to or 'rooms')
        check_csrf(csrf_token)

        # Authorization for editing the attendee's hotel-legal-name:
        #   - Hotel Lottery Admins may edit any attendee on their
        #     behalf (support workflows).
        #   - Otherwise the attendee_id must belong to the logged-in
        #     attendee account - a room leader cannot edit a guest's
        #     legal name on the guest's behalf.
        from uber.hotel.perms import is_lottery_admin
        if not is_lottery_admin() and not _attendee_account_owns(
                session, attendee_id):
            raise HTTPRedirect('rooms?message={}', 'Permission denied.')

        target = session.attendee(attendee_id)
        if not target:
            raise HTTPRedirect('rooms?message={}', 'Attendee not found.')
        target.hotel_first_name = (hotel_first_name or '').strip()
        target.hotel_last_name = (hotel_last_name or '').strip()
        session.add(target)
        session.commit()

        # `return_to` already contains `?id=...&attendee_id=...`, so the
        # URL is built via redirect_with_params (HTTPRedirect's `{}`
        # substitution would percent-encode the `?` and `&`).
        raise HTTPRedirect(redirect_with_params(
            return_to or 'rooms', message='Hotel name updated.'))

    @requires_account(Attendee)
    @room_action
    def save_rewards_number(self, session, ra, attendee_id='',
                            hotel_rewards_number='', **params):
        ra.hotel_rewards_number = (hotel_rewards_number or '').strip()
        session.add(ra)
        session.commit()
        raise HTTPRedirect(_room_url(
            ra.id, attendee_id,
            message='Rewards number updated.'))

    @requires_account(Attendee)
    @room_action
    def save_special_requests(self, session, ra, attendee_id='',
                              special_requests='', **params):
        ra.special_requests = (special_requests or '').strip()
        session.add(ra)
        session.commit()
        raise HTTPRedirect(_room_url(
            ra.id, attendee_id,
            message='Special requests updated.'))

    @requires_account(Attendee)
    @room_action(card=True)
    def save_billing_address(self, session, ra, attendee_id='', **params):
        """Save the billing address for the card on this room. Same
        per-room write pattern as the other section saves; the address
        is captured during the secure flow but editable here too so
        attendees can correct it without re-entering their card."""
        ra.address1 = (params.get('address1', '') or '').strip()
        ra.address2 = (params.get('address2', '') or '').strip()
        ra.city = (params.get('city', '') or '').strip()
        ra.region = (params.get('region', '') or '').strip()
        ra.zip_code = (params.get('zip_code', '') or '').strip()
        ra.country = (params.get('country', '') or '').strip()
        session.add(ra)
        session.commit()
        raise HTTPRedirect(_room_url(
            ra.id, attendee_id,
            message='Billing address updated.'))

    @requires_account(Attendee)
    def copy_occupants(self, session, target_assignment_id, attendee_id='',
                       source_attendee_ids='', csrf_token=None):
        """Bulk-add occupants the leader already invited to a sibling
        room of theirs. No new invite is sent because they're already
        on file with one of the leader's other rooms."""
        if cherrypy.request.method != 'POST':
            raise HTTPRedirect(
                _room_url(target_assignment_id, attendee_id))
        check_csrf(csrf_token)
        ra = session.query(RoomAssignment).get(target_assignment_id)
        if not ra or not ra.is_released:
            raise HTTPRedirect('rooms?message={}', 'Room not found.')
        _require_unlocked(ra, attendee_id)
        _require_room_access(session, ra, attendee_id)
        _require_live(ra, attendee_id)

        ids = [i.strip() for i in (source_attendee_ids or '').split(',') if i.strip()]
        if not ids:
            raise HTTPRedirect(_room_url(
                target_assignment_id, attendee_id,
                message='Pick at least one guest to copy.'))

        # Only allow attendees who are occupants of another room booked
        # by the same leader.
        my_other_rooms = (session.query(RoomAssignment)
                          .filter(RoomAssignment.attendee_id == ra.attendee_id,
                                  RoomAssignment.id != ra.id,
                                  RoomAssignment.is_released).all())
        allowed = set()
        for other in my_other_rooms:
            for occ in (other.occupants or []):
                allowed.add(occ.id)

        existing = {o.id for o in (ra.occupants or [])}
        seats = _open_seats(session, ra)
        added = 0
        for aid in ids:
            if seats <= 0:
                break
            if aid not in allowed or aid in existing or aid == ra.attendee_id:
                continue
            a = session.attendee(aid)
            if not a or not a.can_hold_hotel_room:
                continue
            ra.occupants.append(a)
            existing.add(a.id)
            seats -= 1
            added += 1
        if added:
            session.add(ra)
            session.commit()
        raise HTTPRedirect(_room_url(
            target_assignment_id, attendee_id,
            message=f'Copied {added} guest(s) into this room.'))

    @requires_account(Attendee)
    def start(self, session, attendee_id, message="", **params):
        _require_view_as_attendee(session, attendee_id)
        attendee = session.attendee(attendee_id)
        if attendee.lottery_application and not attendee.lottery_application.can_reenter:
            raise HTTPRedirect('index?attendee_id={}', attendee.id)
        else:
            redirect = '../preregistration/homepage' if c.ATTENDEE_ACCOUNTS_ENABLED else '../landing/index'
            if not attendee.hotel_lottery_eligible:
                raise HTTPRedirect(redirect + '?message={}', attendee.hotel_lottery_ineligible_reason)
            elif not c.HOTEL_LOTTERY_OPEN and (not c.STAFF_HOTEL_LOTTERY_OPEN or not attendee.staff_hotel_lottery_eligible):
                raise HTTPRedirect(redirect + '?message={}', "The hotel lottery is not currently open.")

        return {
            'attendee': attendee,
            'message': message,
            'homepage_account': session.get_attendee_account_by_attendee(attendee),
        }

    @requires_account(Attendee)
    def terms(self, session, attendee_id, message="", **params):
        _require_view_as_attendee(session, attendee_id)
        attendee = session.attendee(attendee_id)
        if attendee.lottery_application:
            application = attendee.lottery_application
            if application.terms_accepted and not application.can_reenter:
                raise HTTPRedirect('index?attendee_id={}', attendee.id)
        else:
            redirect = '../preregistration/homepage' if c.ATTENDEE_ACCOUNTS_ENABLED else '../landing/index'
            if not attendee.hotel_lottery_eligible:
                raise HTTPRedirect(redirect + '?message={}', attendee.hotel_lottery_ineligible_reason)
            elif not c.HOTEL_LOTTERY_OPEN and (not c.STAFF_HOTEL_LOTTERY_OPEN or not attendee.staff_hotel_lottery_eligible):
                raise HTTPRedirect(redirect + '?message={}', "The hotel lottery is not currently open.")

            application = LotteryApplication()
            application.attendee = attendee

        forms_list = ["LotteryInfo"]
        forms = load_forms(params, application, forms_list, read_only=application.current_lottery_closed)

        if cherrypy.request.method == 'POST':
            check_csrf(params.get('csrf_token'))
            for form in forms.values():
                form.populate_obj(application)
            session.add(application)
            if application.can_reenter:
                application.status = c.PARTIAL
            session.commit()

            if params.get('group'):
                raise HTTPRedirect(f'room_group?id={application.id}')
            elif params.get('suite'):
                raise HTTPRedirect(f'suite_lottery?id={application.id}')
            elif params.get('room'):
                raise HTTPRedirect(f'room_lottery?id={application.id}')
            else:
                group_id = params.get('group_id')
                if application.status not in [c.PARTIAL, c.WITHDRAWN]:
                    message = "Application status has changed, please view your new options below."
                elif not group_id or str(group_id) not in {
                        str(a.lottery_application.id) for account in attendee.managers
                        for a in account.get_room_group_owners(staff=attendee.staff_hotel_lottery_eligible)}:
                    message = f'Group lookup failed. Please use the "Join {c.HOTEL_LOTTERY_GROUP_TERM}" button to try again.'
                else:
                    message, _ = _join_room_group(session, application, group_id)

                if not message:
                    room_group = session.lottery_application(group_id)
                    message = f'Successfully joined {c.HOTEL_LOTTERY_GROUP_TERM.lower()} "{room_group.room_group_name}"!'
                raise HTTPRedirect(f'index?id={application.id}&message={message}')

        return {
            'id': application.id,
            'attendee_id': attendee_id,
            'forms': forms,
            'message': message,
            'application': application,
            'attendee': attendee,
        }

    @requires_account([Attendee, LotteryApplication])
    def index(self, session, attendee_id=None, message="", **params):
        if 'id' in params:
            application = session.lottery_application(params['id'])
            attendee_id = application.attendee.id
        elif attendee_id:
            attendee = session.attendee(attendee_id)
            application = attendee.lottery_application
        elif c.ATTENDEE_ACCOUNTS_ENABLED:
            raise HTTPRedirect(f'../preregistration/homepage')
        else:
            raise HTTPRedirect(f'../landing/index')

        # Once we've resolved an attendee_id from either path, gate
        # cross-attendee access on Hotel Lottery Admin / same-account.
        if attendee_id:
            _require_view_as_attendee(session, attendee_id)

        if not application:
            # Attendees with no lottery application but with at least one
            # RoomAssignment (e.g. department-granted, partition grant,
            # manual) should land on their rooms page rather than the
            # lottery entry start screen. Everyone else goes to start.
            if attendee_id:
                attendee = session.attendee(attendee_id)
                if attendee.released_room_assignments:
                    raise HTTPRedirect(f'rooms?attendee_id={attendee_id}')
            raise HTTPRedirect(f'start?attendee_id={attendee_id}')
        elif application.locked:
            pass
        elif not application.terms_accepted:
            raise HTTPRedirect(f'terms?attendee_id={attendee_id}')
        elif application.entry_form_completed and not application.guarantee_policy_accepted:
            raise HTTPRedirect(f'guarantee_confirm?id={application.id}')

        forms_list = ["RoomLottery", "SuiteLottery"]
        if application.parent_application:
            forms = load_forms(params, application.parent_application, forms_list, read_only=True)
        else:
            forms = load_forms(params, application, forms_list, read_only=True)

        contact_form_dict = load_forms(params, application, ["LotteryInfo"],
                                       read_only=application.locked)

        # Room-status rollups for the awarded-state banner (previously
        # four selectattr passes in index.html). Live-room status comes
        # from the group leader's (app_or_parent's) attendee; the
        # needs-a-card warning and room-count CTA are about THIS
        # attendee's own rooms.
        app_or_parent = application.app_or_parent
        live_rooms = [
            ra for ra in (app_or_parent.attendee.released_room_assignments
                          if app_or_parent and app_or_parent.attendee else [])
            if ra.is_live]
        own_rooms = (application.attendee.released_room_assignments
                     if application.attendee else [])
        unsecured = [ra for ra in own_rooms if ra.needs_card]
        deadlines = [ra.card_deadline for ra in unsecured if ra.card_deadline]
        rooms_summary = {
            'all_secured': bool(live_rooms) and all(
                ra.status == c.SECURED for ra in live_rooms),
            'any_secured': any(ra.status == c.SECURED for ra in live_rooms),
            'any_pending': any(ra.status == c.ASSIGNED for ra in live_rooms),
            'unsecured_count': len(unsecured),
            'earliest_card_deadline': min(deadlines) if deadlines else None,
            # Expired and cancelled rows stay on file, but the CTA promises
            # rooms the attendee can still manage.
            'room_count': sum(1 for ra in own_rooms if ra.is_live),
        }

        return {
            'id': application.id,
            'attendee_id': attendee_id,
            'homepage_account': session.get_attendee_account_by_attendee(application.attendee),
            'forms': forms,
            'lottery_info': contact_form_dict['lottery_info'],
            'message': message,
            'confirm': params.get('confirm', ''),
            'action': params.get('action', ''),
            'application': application,
            'rooms_summary': rooms_summary,
        }
    
    @requires_account(LotteryApplication)
    def update_contact_info(self, session, id, **params):
        application = session.lottery_application(id)
        _require_post_csrf(params, f'index?id={application.id}')
        if application.locked:
            raise HTTPRedirect('index?id={}&message={}', application.id,
                               "You cannot edit your contact info at this time.")

        forms = load_forms(params, application, ["LotteryInfo"])
        for form in forms.values():
            form.populate_obj(application)
        raise HTTPRedirect('index?id={}&message={}',
                           application.id,
                           "Contact information updated!")

    @requires_account(LotteryApplication)
    def enter_attendee_lottery(self, session, id=None, **params):
        application = session.lottery_application(id)
        _require_post_csrf(params, f'index?id={application.id}')
        if not application.staff_rooms_awarded or application.app_or_parent.finalized:
            raise HTTPRedirect('index?id={}&message={}', application.id,
                               "You can opt into the attendee lottery after staff rooms are awarded.")
        application.is_staff_entry = False
        application.last_submitted = datetime.now()
        application.status = c.COMPLETE
        application.confirmation_num = ''
        application.attendee.hotel_eligible = False
        session.add(application)

        _queue_entry_confirmation(
            session, application,
            f"entering the {application.entry_type_label.lower()} attendee lottery")

        raise HTTPRedirect('index?id={}&message={}',
                           application.id,
                           "Your staff lottery entry has been entered into the attendee lottery.")

    @requires_account(LotteryApplication)
    def reenter_lottery(self, session, id=None, **params):
        application = session.lottery_application(id)
        _require_post_csrf(params, f'index?id={application.id}')
        application = _reset_group_member(application)
        session.add(application)
        if application.status != c.COMPLETE:
            raise HTTPRedirect('start?attendee_id={}&message={}',
                               application.attendee.id,
                               "Your lottery entry has been reset and you may now re-enter.")

        # Still COMPLETE: _reset_group_member kept the entry intact (the
        # attendee had accepted the guarantee policy and isn't finalized),
        # so there's nothing to re-fill in - confirm and send them back to
        # their status page.
        _queue_entry_confirmation(
            session, application,
            f"re-entering the {application.entry_type_label.lower()} lottery")
        raise HTTPRedirect('index?id={}&message={}',
                           application.id,
                           "You have been re-entered into the hotel lottery.")

    @requires_account(LotteryApplication)
    def withdraw_entry(self, session, id=None, **params):
        application = session.lottery_application(id)
        _require_post_csrf(params, f'index?id={application.id}')

        has_actually_entered = application.status in [c.COMPLETE, c.NEEDS_CONFIRMATION] or application.finalized
        was_room_group = application.room_group_name
        old_room_group = application.parent_application

        if was_room_group:
            _disband_room_group(session, application)

        application.release_invites(session)
        _clear_application(application)

        if old_room_group:
            EmailService.queue_email(
                session, 'hotel_lottery_group_member_left', old_room_group,
                subject=f'{application.attendee.first_name} has left your {c.EVENT_NAME} Lottery {c.HOTEL_LOTTERY_GROUP_TERM}',
                data={'member_name': application.attendee.full_name})
        if has_actually_entered:
            EmailService.queue_email(
                session, 'hotel_lottery_cancelled', application,
                subject=c.EVENT_NAME_AND_YEAR + f' Lottery Entry Cancelled',
                data={
                })

            raise HTTPRedirect('{}message={}'.format(_return_link(application.attendee.id),
                            f"You have been removed from the hotel lottery.{' Your group has been disbanded.' if was_room_group else ''}"))
        raise HTTPRedirect('{}message={}'.format(_return_link(application.attendee.id),
                            f"Your hotel lottery entry has been cancelled."))

    @requires_account(LotteryApplication)
    def room_lottery(self, session, id=None, message="", **params):
        application = session.lottery_application(id)
        forms_list = ["RoomLottery"] + (["SuiteLottery"] if application.current_lottery_closed else [])

        if application.parent_application:
            message = f"You cannot edit your {c.HOTEL_LOTTERY_GROUP_TERM.lower()}'s application."
            raise HTTPRedirect(f'index?id={application.id}&message={message}')
        elif application.locked:
            raise HTTPRedirect('index?id={}&message={}', application.id,
                               "You cannot edit your lottery entry at this time.")

        forms = load_forms(params, application, forms_list, read_only=application.current_lottery_closed)

        if cherrypy.request.method == 'POST':
            check_csrf(params.get('csrf_token'))
            for form in forms.values():
                form.populate_obj(application)

            update_group_members = application.update_group_members

            if application.status == c.COMPLETE and c.STAFF_HOTEL_LOTTERY_OPEN and application.qualifies_for_staff_lottery:
                application.is_staff_entry = True
            elif not application.can_edit:
                application.is_staff_entry = False

            application.current_step = 999
            session.commit()
            session.refresh(application)

            if not application.guarantee_policy_accepted:
                raise HTTPRedirect('guarantee_confirm?id={}', application.id)
            else:
                if application.status == c.NEEDS_CONFIRMATION:
                    # Resubmitting the entry answers the request.
                    application.last_confirmed_at = datetime.now(UTC)
                if application.status in [c.PARTIAL, c.NEEDS_CONFIRMATION]:
                    application.status = c.COMPLETE
                application.last_submitted = datetime.now()

                EmailService.queue_email(
                    session, 'hotel_lottery_updated', application,
                    data={
                    'post_cutoff': _is_post_cutoff(application),
                    'action_str': "updating your room lottery entry"},
                    replace_unsent=True)
                if update_group_members:
                    for member in application.valid_group_members:
                        EmailService.queue_email(
                            session, 'group_lottery_updated', application,
                            subject=c.EVENT_NAME_AND_YEAR + f' Room Lottery Updated',
                            data={
                            'app': member})

                raise HTTPRedirect('index?id={}&confirm=room&action=updated',
                                   application.id)

        return dict(
            _entry_form_context(session, application, include_suites=False),
            id=application.id,
            homepage_account=session.get_attendee_account_by_attendee(application.attendee),
            forms=forms,
            message=message,
            application=application,
        )

    @requires_account(LotteryApplication)
    def suite_lottery(self, session, id=None, message="", **params):
        application = session.lottery_application(id)
        forms_list = ["SuiteLottery"]

        if application.parent_application:
            message = f"You cannot edit your {c.HOTEL_LOTTERY_GROUP_TERM.lower()}'s application."
            raise HTTPRedirect(f'index?id={application.id}&message={message}')
        elif application.locked:
            raise HTTPRedirect('index?id={}&message={}', application.id,
                               "You cannot edit your lottery entry at this time.")

        forms = load_forms(params, application, forms_list, read_only=application.current_lottery_closed)

        if cherrypy.request.method == 'POST':
            check_csrf(params.get('csrf_token'))
            for form in forms.values():
                form.populate_obj(application)

            update_group_members = application.update_group_members

            if application.status == c.COMPLETE and c.STAFF_HOTEL_LOTTERY_OPEN and application.qualifies_for_staff_lottery:
                application.is_staff_entry = True
            elif not application.can_edit:
                application.is_staff_entry = False

            application.current_step = 999
            session.commit()
            session.refresh(application)

            if not application.guarantee_policy_accepted:
                raise HTTPRedirect('guarantee_confirm?id={}', application.id)
            else:
                if application.status == c.NEEDS_CONFIRMATION:
                    # Resubmitting the entry answers the request.
                    application.last_confirmed_at = datetime.now(UTC)
                if application.status in [c.PARTIAL, c.NEEDS_CONFIRMATION]:
                    application.status = c.COMPLETE
                application.last_submitted = datetime.now()

                EmailService.queue_email(
                    session, 'hotel_lottery_updated', application,
                    data={
                    'post_cutoff': _is_post_cutoff(application),
                    'action_str': "updating your suite lottery entry"},
                    replace_unsent=True)

                if update_group_members:
                    for member in application.valid_group_members:
                        EmailService.queue_email(
                            session, 'group_lottery_updated', application,
                            subject=c.EVENT_NAME_AND_YEAR + f' Suite Lottery Updated',
                            data={
                            'app': member})

                raise HTTPRedirect('index?id={}&confirm=suite&action=updated',
                                   application.id)

        return dict(
            _entry_form_context(session, application, include_suites=True),
            id=application.id,
            homepage_account=session.get_attendee_account_by_attendee(application.attendee),
            forms=forms,
            message=message,
            application=application,
            read_only=False,
        )

    @ajax
    def validate_hotel_lottery(self, session, attendee_id=None, form_list=[], **params):
        if params.get('id') in [None, '', 'None']:
            if attendee_id:
                attendee = session.attendee(attendee_id)
                application = attendee.lottery_application or LotteryApplication()
            else:
                return {"error": "There was an issue with the form. Please refresh and try again."}
        else:
            application = session.lottery_application(params.get('id'))
            attendee = application.attendee

        if not _can_view_as_attendee(session, attendee.id):
            return {"error": "You do not have permission to edit that entry."}

        if not application.is_new and application.locked:
            return {"error": "You cannot edit your lottery entry at this time."}

        if not form_list:
            form_list = ["LotteryInfo"]
        elif isinstance(form_list, str):
            form_list = [form_list]
        if not set(form_list) <= ATTENDEE_LOTTERY_FORMS:
            return {"error": "There was an issue with the form. Please refresh and try again."}
        forms = load_forms(params, application, form_list)

        all_errors = validate_model(session, forms, application)
        check_date = params.get('earliest_suite_checkin_date', params.get('earliest_room_checkin_date', ''))
        if attendee.birthdate and check_date and get_age_from_birthday(attendee.birthdate,
                                                                       check_date) < 21:
            all_errors[''].append("You must be at least 21 on your preferred check-in date.")
        if all_errors:
            return {"error": all_errors}
        current_step = params.get('current_step', 0)

        if current_step:
            # This is unusual for a validation function, but we want to save at each step of the form
            for form in forms.values():
                form.populate_obj(application)

            _stamp_entry_started(application)

            session.commit()

        return {"success": True, "step_completed": params.get('current_step', 0)}

    @requires_account(LotteryApplication)
    def guarantee_confirm(self, session, id=None, message="", **params):
        application = session.lottery_application(id)
        forms_list = ["LotteryConfirm"]
        forms = load_forms(params, application, forms_list, read_only=application.current_lottery_closed)

        if application.locked:
            raise HTTPRedirect('index?id={}&message={}', application.id,
                               "You cannot edit your lottery entry at this time.")

        if cherrypy.request.method == 'POST':
            check_csrf(params.get('csrf_token'))
            for form in forms.values():
                form.populate_obj(application)

            maybe_swapped = application.last_submitted != None
            application.last_submitted = datetime.now()
            application.status = c.COMPLETE
            application.attendee.hotel_eligible = False

            if c.STAFF_HOTEL_LOTTERY_OPEN and application.qualifies_for_staff_lottery:
                application.is_staff_entry = True

            session.commit()
            session.refresh(application)

            room_or_suite = "suite" if application.entry_type == c.SUITE_ENTRY else "room"
            EmailService.queue_email(
                session, 'hotel_lottery_confirmation', application,
                subject=c.EVENT_NAME_AND_YEAR + f' {application.entry_type_label} Lottery Confirmation',
                data={
                'maybe_swapped': maybe_swapped,
                'new_conf': False,
                'post_cutoff': _is_post_cutoff(application),
                'action_str': f"entering the {application.entry_type_label.lower()} lottery"})

            raise HTTPRedirect('index?id={}&confirm={}&action=confirmation',
                               application.id,
                               room_or_suite)
        return {
                'id': application.id,
                'homepage_account': session.get_attendee_account_by_attendee(application.attendee),
                'forms': forms,
                'message': message,
                'application': application,
            }

    @requires_account(LotteryApplication)
    def switch_entry_type(self, session, id, **params):
        application = session.lottery_application(id)
        _require_post_csrf(params, f'index?id={application.id}')

        if application.entry_type not in [c.ROOM_ENTRY, c.SUITE_ENTRY]:
            raise HTTPRedirect('index?id={}&message={}', application.id,
                               f"You cannot switch from a {application.entry_type_label} to a room or suite entry.")
        elif application.locked:
            raise HTTPRedirect('index?id={}&message={}', application.id,
                               "You cannot edit your lottery entry at this time.")

        application.status = c.PARTIAL
        application.current_step = 0
        application.guarantee_policy_accepted = False

        if application.entry_type == c.ROOM_ENTRY:
            application.entry_type = c.SUITE_ENTRY
            if 'suite_ada_info' not in c.HOTEL_LOTTERY_FORM_STEPS:
                application.wants_ada = False
                application.ada_requests = ''
        elif application.entry_type == c.SUITE_ENTRY:
            application.entry_type = c.ROOM_ENTRY
            application.suite_terms_accepted = False
            application.room_opt_out = False
            application.suite_type_preference = ''
        raise HTTPRedirect('{}_lottery?id={}&message={}', 'room' if application.entry_type == c.ROOM_ENTRY else 'suite',
                           application.id,
                           "Entry type switched! Please make sure to carefully review and confirm your new entry.")
        

    @requires_account(LotteryApplication)
    def room_group(self, session, id=None, message="", **params):
        if not c.SHOW_HOTEL_LOTTERY_GROUPS:
            raise HTTPRedirect('index?id={}', id)

        application = session.lottery_application(id)

        forms_list = ["LotteryRoomGroup"]
        forms = load_forms(params, application, forms_list, read_only=application.current_lottery_closed)

        # Query pending outbound invites sent by this leader
        pending_invites = []
        if application.room_group_name and not application.parent_application:
            pending_invites = session.query(LotteryApplication).filter(
                LotteryApplication.invited_by_id == application.id,
                LotteryApplication.invite_status == c.INVITE_PENDING,
            ).all()

        return {
            'id': application.id,
            'homepage_account': session.get_attendee_account_by_attendee(application.attendee),
            'forms': forms,
            'message': message,
            'application': application,
            'pending_invites': pending_invites,
            # The template gates member/invite UI on this instead of a
            # hardcoded count, so it always matches the server-side cap
            # in send_room_invite / _join_room_group.
            'max_group': _max_room_capacity_for_group(session, application),
            'create': params.get('create'),
            'action': params.get('action', ''),
            'new_conf': True if params.get('new_conf', "False") != "False" else False,
        }
    
    @requires_account(LotteryApplication)
    def save_group(self, session, id=None, **params):
        if not c.SHOW_HOTEL_LOTTERY_GROUPS:
            raise HTTPRedirect('index?id={}', id)

        application = session.lottery_application(id)
        _require_post_csrf(params, f'room_group?id={application.id}')

        if application.locked:
            raise HTTPRedirect('room_group?id={}&message={}', application.id,
                               f"You cannot edit or create a {c.HOTEL_LOTTERY_GROUP_TERM.lower()} at this time.")

        forms_list = ["LotteryRoomGroup"]
        forms = load_forms(params, application, forms_list)

        if not application.room_group_name or not application.invite_code:
            action = "created"
            application.invite_code = RegistrationCode.generate_random_code(LotteryApplication.invite_code)
        else:
            action = "updated"

        for form in forms.values():
            form.populate_obj(application)
        application.last_submitted = datetime.now()
        raise HTTPRedirect('room_group?id={}&action={}', application.id, action)

    @requires_account(LotteryApplication)
    def remove_group_member(self, session, id=None, member_id=None, message="", **params):
        application = session.lottery_application(id)
        _require_post_csrf(params, f'room_group?id={application.id}')
        if application.locked:
            raise HTTPRedirect('index?id={}&message={}', application.id,
                               "You cannot remove group members at this time.")

        member = session.lottery_application(member_id)
        if member.parent_application_id != application.id:
            raise HTTPRedirect('room_group?id={}&message={}', application.id,
                               f"That person is not a member of your {c.HOTEL_LOTTERY_GROUP_TERM.lower()}.")
        if application.status == c.PROCESSED or application.finalized:
            member = _clear_application(member)
        else:
            member = _reset_group_member(member)
        session.commit()
        session.refresh(member)
        EmailService.queue_email(
            session, 'hotel_lottery_group_removed', member,
            subject=f'Removed From {c.EVENT_NAME} Lottery {c.HOTEL_LOTTERY_GROUP_TERM} "{application.room_group_name}"',
            data={
            'parent': application, 'group_disbanded': False})
        raise HTTPRedirect('room_group?id={}&message={}', application.id,
                           f"{member.attendee.full_name} has been removed from your {c.HOTEL_LOTTERY_GROUP_TERM.lower()}.")

    @requires_account(LotteryApplication)
    def transfer_leadership(self, session, id=None, member_id=None, message="", **params):
        application = session.lottery_application(id)
        _require_post_csrf(params, f'index?id={application.id}')
        new_leader = session.lottery_application(member_id)

        if new_leader not in application.valid_group_members:
            raise HTTPRedirect('index?attendee_id={}&message={}', application.attendee.id,
                               f"{new_leader.attendee.full_name} is not a member of your {c.HOTEL_LOTTERY_GROUP_TERM.lower()}")
        elif application.locked:
            raise HTTPRedirect('index?id={}&message={}', application.id,
                               "You cannot transfer group leadership at this time.")

        all_group_members = _hand_over_group(session, application, new_leader)
        session.commit()

        for member in all_group_members:
            EmailService.queue_email(
                session, 'group_lottery_leader_changed', member,
                subject=f'{c.EVENT_NAME} Lottery {c.HOTEL_LOTTERY_GROUP_TERM} Leader Changed',
                data={'old_leader': application, 'old_leader_name': application.group_leader_name,
                      'new_leader': new_leader, 'new_leader_name': new_leader.group_leader_name})
        
        raise HTTPRedirect('index?id={}&message={}', application.id,
                           f"Group leadership successfully transferred to {new_leader.attendee.full_name}.")


    @requires_account(LotteryApplication)
    def delete_group(self, session, id=None, message="", **params):
        application = session.lottery_application(id)
        _require_post_csrf(params, f'room_group?id={application.id}')
        if application.locked:
            raise HTTPRedirect('index?id={}&message={}', application.id,
                               f"You cannot disband your {c.HOTEL_LOTTERY_GROUP_TERM.lower()} at this time.")

        old_room_group_name = application.room_group_name
        _disband_room_group(session, application)

        application.confirmation_num = ''

        raise HTTPRedirect('index?id={}&message={}', application.id,
                           f"{old_room_group_name} has been disbanded.")

    @ajax
    def room_group_search(self, session, member_id, **params):
        application = session.lottery_application(member_id)

        invite_code, leader_email = params.get('confirmation_num'), params.get('leader_email')
        errors = []
        if not invite_code:
            errors.append("a group confirmation number")
        if not leader_email:
            errors.append(f"the {c.HOTEL_LOTTERY_GROUP_TERM.lower()} leader's email address")
        if errors:
            return {'error': f"Please enter {readable_join(errors)}."}

        #room_group = session.lookup_registration_code(invite_code, LotteryApplication)
        room_group = session.query(LotteryApplication).filter(
            LotteryApplication.confirmation_num == invite_code,
            LotteryApplication.room_group_name != '').first()

        if not room_group or room_group.attendee.normalized_email != normalize_email_legacy(leader_email) or room_group.locked or \
                room_group.is_staff_entry and (not c.STAFF_HOTEL_LOTTERY_OPEN or not application.qualifies_for_staff_lottery):
            return {'error': f"No {c.HOTEL_LOTTERY_GROUP_TERM.lower()} found. Please check the confirmation number and email address, \
                    and make sure the group you're trying to join is valid, open, and not full."}

        return {
            'success': True,
            'invite_code': invite_code,
            'room_group_name': room_group.room_group_name,
            'leader_name': room_group.group_leader_name,
            'room_group_id': room_group.id
        }

    @requires_account(LotteryApplication)
    def join_group(self, session, id=None, message="", **params):
        if not c.SHOW_HOTEL_LOTTERY_GROUPS:
            raise HTTPRedirect('index?id={}', id)

        application = session.lottery_application(id)
        _require_post_csrf(params, f'room_group?id={application.id}')

        if application.locked:
            raise HTTPRedirect('index?id={}&message={}', application.id,
                               f"You cannot join a {c.HOTEL_LOTTERY_GROUP_TERM.lower()} at this time.")
        got_new_conf_num = False

        # Re-check the confirmation number room_group_search verified; the id alone isn't a secret.
        room_group = (session.query(LotteryApplication).filter_by(id=params['room_group_id']).first()
                      if params.get('room_group_id') else None)
        if not room_group or not params.get('confirmation_num') \
                or room_group.confirmation_num != params.get('confirmation_num'):
            message = "Group ID invalid!"
        elif application.valid_group_members or application.room_group_name:
            message = "Please disband your own group before joining another group."
        elif application.parent_application:
            message = f"You are already in a {c.HOTEL_LOTTERY_GROUP_TERM.lower()}."
        else:
            message, got_new_conf_num = _join_room_group(
                session, application, params.get('room_group_id'))

        # Single exit for every rejection - a validation failure used to
        # fall off the end of the handler into a template that isn't there.
        if message:
            raise HTTPRedirect('room_group?id={}&message={}', application.id, message)

        session.commit()
        session.refresh(application)

        EmailService.queue_email(
            session, 'group_lottery_member_joined', room_group,
            subject=f'{application.attendee.first_name} has joined your {c.EVENT_NAME} Lottery {c.HOTEL_LOTTERY_GROUP_TERM}',
            data={'member_name': application.attendee.full_name})

        EmailService.queue_email(
            session, 'hotel_lottery_confirmation', application,
            subject=c.EVENT_NAME_AND_YEAR + f' {application.entry_type_label} Lottery Confirmation',
            data={'new_conf': got_new_conf_num,
                  'post_cutoff': _is_post_cutoff(application),
                  'action_str': f"entering the lottery as a roommate"})

        raise HTTPRedirect('room_group?id={}&action={}&new_conf={}', application.id, "joined", got_new_conf_num)

    @requires_account(LotteryApplication)
    def leave_group(self, session, id=None, message="", **params):
        application = session.lottery_application(id)
        _require_post_csrf(params, f'index?id={application.id}')

        if application.locked:
            raise HTTPRedirect('index?id={}&message={}', application.id,
                               f"You cannot leave your {c.HOTEL_LOTTERY_GROUP_TERM.lower()} at this time.")

        # While the leader can still edit their entry, only the leader can remove an accepted guest.
        # Once the leader's entry is locked, usually because the group won a room, the guest may leave on their own.
        if application.parent_application and application.invite_status == c.INVITE_ACCEPTED \
                and not application.parent_application.locked:
            raise HTTPRedirect(
                'index?id={}&message={}', application.id,
                "Please contact your {} leader to be removed from this room.".format(
                    c.HOTEL_LOTTERY_GROUP_TERM.lower()))

        room_group = application.parent_application

        if room_group.status == c.PROCESSED or room_group.finalized:
            application = _clear_application(application)
        else:
            application = _reset_group_member(application)

        # Queued after the member is gone so the email's member count is right.
        if room_group.status in [c.COMPLETE, c.PROCESSED, c.AWARDED, c.SECURED]:
            EmailService.queue_email(
                session, 'hotel_lottery_group_member_left', room_group,
                subject=f'{application.attendee.first_name} has left your {c.EVENT_NAME} Lottery {c.HOTEL_LOTTERY_GROUP_TERM}',
                data={'member_name': application.attendee.full_name})

        if application.status == c.WITHDRAWN:
            raise HTTPRedirect('{}message={}'.format(_return_link(application.attendee.id),
                               f'You have left the {c.HOTEL_LOTTERY_GROUP_TERM.lower()} '
                               f'"{room_group.room_group_name}" and been removed from the hotel lottery.'))
        raise HTTPRedirect('index?id={}&message={}&confirm={}&action={}',
                           application.id,
                           f'Successfully left the {c.HOTEL_LOTTERY_GROUP_TERM.lower()} "{room_group.room_group_name}".',
                           "suite" if application.entry_type == c.SUITE_ENTRY else "room",
                           're-entered')

    @requires_account(LotteryApplication)
    def confirm(self, session, id, assignment_id=None, message='', **params):
        """Redirect to the hotel's booking URL for a specific RoomAssignment.

        `id` is the LotteryApplication id; `assignment_id` picks a specific
        RoomAssignment when the attendee holds more than one. Without it, we
        pick the earliest unsecured primary room.
        """
        application = session.lottery_application(id)
        if application.parent_application or application.valid_group_members:
            you_str = f"Your {c.HOTEL_LOTTERY_GROUP_TERM.lower()}'s"
        else:
            you_str = "Your"

        if application.parent_application:
            raise HTTPRedirect(
                'index?id={}&message={}', id,
                f"Only the leader of your {c.HOTEL_LOTTERY_GROUP_TERM.lower()} "
                "may confirm or edit your room or suite award.")

        ra = _resolve_assignment(session, assignment_id, application,
                                 match_application=True, statuses='live')

        if not ra:
            raise HTTPRedirect('index?id={}&message={}', id,
                               f"{you_str} entry does not have a room or suite award.")
        # make_room_leader moves the room without relinking its application.
        _require_room_access(session, ra, application.attendee_id)
        # Booking links are per-assignment (there is no hotel-wide link).
        booking_url = ra.booking_url
        if not booking_url:
            raise HTTPRedirect(
                'index?id={}&message={}', id,
                f"{you_str} entry is still being processed and the booking "
                "link is not available yet.")
        raise HTTPRedirect(booking_url)

    @requires_account()
    def decline(self, session, id=None, assignment_id=None, attendee_id='', message='', **params):
        """Cancel one of the viewer's rooms, along with its connector rooms.
        Given only `id` (a lottery entry, as award emails link it), cancels
        that entry's first room."""
        application = session.lottery_application(id) if id else None
        if application and application.parent_application:
            raise HTTPRedirect(
                'index?id={}&message={}', id,
                f"Only the leader of your {c.HOTEL_LOTTERY_GROUP_TERM.lower()} can cancel your room.")

        ra = _resolve_assignment(session, assignment_id, application)
        if not ra or not ra.is_released:
            raise HTTPRedirect('rooms?message={}', 'Room not found.')
        _require_room_access(session, ra, attendee_id)

        if ra.parent_assignment_id:
            raise HTTPRedirect(_room_url(
                ra.parent_assignment_id, attendee_id,
                message="This room is part of your suite. Cancel the suite to cancel both."))
        if ra.changes_locked:
            raise HTTPRedirect(_room_url(ra.id, attendee_id, message=_lock_message(ra)))
        if not ra.is_live:
            raise HTTPRedirect(_room_url(ra.id, attendee_id,
                                         message="This room has already been cancelled."))

        room_type = 'suite' if ra.inventory and ra.inventory.is_suite else 'room'
        cancelled_ids = {ra.id} | {child.id for child in ra.child_assignments}
        entry = ra.lottery_application
        # Cancelling the entry's last live room cancels the entry too.
        ends_entry = bool(entry) and entry.status in (c.AWARDED, c.PROCESSED) and not any(
            other.is_live and other.id not in cancelled_ids
            for other in session.query(RoomAssignment).filter_by(lottery_application_id=entry.id))

        if cherrypy.request.method == "POST":
            check_csrf(params.get('csrf_token'))
            if 'confirm' not in params:
                message = f"Please check the box to confirm you want to cancel your {room_type}."
            else:
                for room in session.query(RoomAssignment).filter(RoomAssignment.id.in_(cancelled_ids)):
                    room.cancelled_by_name = ra.attendee.full_name if ra.attendee else ''
                    room.status = c.CANCELLED
                    session.add(room)
                if ends_entry:
                    entry.status = c.CANCELLED
                    session.add(entry)
                session.commit()
                raise HTTPRedirect(redirect_with_params(
                    'rooms', attendee_id=attendee_id, message=f"Your {room_type} has been cancelled."))

        return {
            'assignment': ra,
            'application': entry,
            'ends_entry': ends_entry,
            'attendee_id': attendee_id,
            'room_type': room_type,
            'message': message,
        }

    @requires_account()
    def secure_room(self, session, id=None, assignment_id=None, attendee_id='',
                    message='', return_to='', **params):
        """Render the credit-card capture page for a specific RoomAssignment.

        `assignment_id` picks the room. `id` is the LotteryApplication
        id and is now optional - non-lottery rooms (partition grants,
        department assignments) reach this page too, and they have no
        application to drive the group-leader check off. When `id` is
        absent we resolve the application (if any) from the room itself.

        `attendee_id` is the view-as context, carried through so the
        page's "Back to room" link returns to the right editor.
        """
        if not c.VAULT_ENABLED:
            raise HTTPRedirect(
                'rooms?message={}',
                "Credit card collection is not currently available.")

        ra = _resolve_assignment(session, assignment_id)
        if not ra and id:
            # Legacy callers that only know the application id -
            # pick the earliest unsecured self-pay room on that app.
            ra = _resolve_assignment(
                session, None, session.lottery_application(id),
                statuses=[c.ASSIGNED], require_cc=True, without_card=True)
        if not ra:
            raise HTTPRedirect(
                'rooms?message={}',
                "Room not found or no longer needs a credit card.")
        if not ra.is_live:
            raise HTTPRedirect(
                'rooms?message={}',
                "This room is not in a state that can be secured.")

        # The assignment_id path has no application-ownership check of
        # its own, so gate on the room's booker like the other
        # attendee-facing room views.
        _require_view_as_attendee(session, ra.attendee_id)

        application = ra.lottery_application
        # Only block when this attendee is a *guest* in a lottery group -
        # the booker themselves is always allowed. For non-lottery rooms
        # `application` is None and there's no group concept to enforce.
        if application and application.parent_application:
            raise HTTPRedirect(
                'rooms?message={}',
                f"Only the leader of your {c.HOTEL_LOTTERY_GROUP_TERM.lower()} "
                "may secure the room.")

        # Billing-detail copy sources: the booker's OTHER rooms in the
        # same vault scope (same hotel's payment system) that already
        # have both a card on file and a billing address. Selecting one
        # reuses its card and address via copy_booking_info and secures
        # this room without re-entering the card. Raw RoomAssignment
        # rows - the card_reuse_picker macro builds the labels.
        billing_source_rooms = [
            other for other in _card_reuse_sources(session, ra)
            if other.address1 and other.address1.strip()]

        return {
            'application': application,
            'assignment': ra,
            'attendee_id': attendee_id,
            'billing_source_rooms': billing_source_rooms,
            'message': message,
            # Where the post-secure redirect lands: the per-room editor
            # when the user came from there, else the rooms list.
            'return_to': 'room' if return_to == 'room' else 'rooms',
        }

    @ajax
    def create_vault_session(self, session, assignment_id=None, id=None):
        """Create a PCI Vault capture session and return the iframe URL.

        Vault reference is scoped to the assignment's inventory's hotel
        (via `vault_reference`), so cards captured for room A at hotel X
        can't be reused at hotel Y.
        """
        ra, error = _secure_flow_assignment(session, assignment_id)
        if error:
            return error

        vault_reference = _effective_vault_reference(ra)

        from uber.vault import create_capture_session, get_capture_iframe_url
        capture = create_capture_session(
            reference=vault_reference,
            webhook_metadata={'assignment_id': ra.id,
                              'capture_started_at': datetime.now(UTC).isoformat()},
        )
        iframe_url = get_capture_iframe_url(
            endpoint_id=capture['unique_id'],
            secret=capture['secret'],
            reference=vault_reference,
        )
        return {'success': True, 'iframe_url': iframe_url,
                'captured_at': _captured_at(ra)}

    @ajax
    def save_card_token(self, session, token, assignment_id=None, id=None,
                        last_four='', card_type='', **params):
        """Save just the card token without requiring address or changing status."""
        ra, error = _secure_flow_assignment(session, assignment_id,
                                            token=token, require_token=True)
        if error:
            return error

        ra.cc_token = token
        # Only overwrite metadata when actually provided - the browser
        # usually sends none, and the vault webhook may already have
        # filled these in.
        if last_four:
            ra.cc_last_four = last_four
        if card_type:
            ra.cc_card_type = card_type
        ra.cc_captured_at = datetime.now(UTC)

        session.add(ra)
        session.commit()
        return {'success': True}

    @ajax_gettable
    def card_status(self, session, assignment_id=None, **params):
        """Lightweight poll target for the secure-room wizard: reports
        whether a card token has landed on this assignment (via the
        browser callback or the vault webhook), so the page can advance
        even when the capture iframe's postMessage never reaches us."""
        ra, error = _secure_flow_assignment(session, assignment_id)
        if error:
            return error
        return {
            'success': True,
            'has_card': bool(ra.cc_token),
            'token': ra.cc_token or '',
            'last_four': ra.cc_last_four or '',
            'card_type': ra.cc_card_type or '',
            'captured_at': _captured_at(ra),
        }

    @ajax
    def secure_room_callback(self, session, token, assignment_id=None, id=None,
                             last_four='', card_type='', **params):
        ra, error = _secure_flow_assignment(session, assignment_id,
                                            token=token, require_token=True)
        if error:
            return error

        # Require billing address
        address1 = params.get('address1', '').strip()
        city = params.get('city', '').strip()
        region = params.get('region', '').strip()
        zip_code = params.get('zip_code', '').strip()
        country = params.get('country', '').strip()

        if not all([address1, city, region, zip_code, country]):
            return {'error': 'Please fill in all required billing address fields.'}

        was_secured = ra.status == c.SECURED
        if ra.cc_token != token:
            # A changed card: drop the old card's metadata so the webhook
            # for the new one starts from a clean slate.
            for field in RoomAssignment.CC_FIELDS:
                setattr(ra, field, None)
        ra.cc_token = token
        # Only overwrite metadata when actually provided: the browser
        # sends none, and clobbering here is how webhook-delivered last
        # four / card type used to vanish when the room was secured.
        if last_four:
            ra.cc_last_four = last_four
        if card_type:
            ra.cc_card_type = card_type
        ra.cc_captured_at = datetime.now(UTC)
        ra.status = c.SECURED

        ra.address1 = address1
        ra.address2 = params.get('address2', '').strip()
        ra.city = city
        ra.region = region
        ra.zip_code = zip_code
        ra.country = country

        # Rewards numbers are per-room (each room is its own booking);
        # the application-level field only reflects the original entry.
        ra.hotel_rewards_number = params.get('hotel_rewards_number', '').strip()

        application = ra.lottery_application
        if application:
            session.add(application)

        # Handle date choice: accept assigned dates or request waitlist
        from dateutil import parser as dateparser
        date_choice = params.get('date_choice', 'accept')
        if date_choice == 'waitlist' and application:
            requested_ci = params.get('requested_checkin', '')
            requested_co = params.get('requested_checkout', '')
            try:
                if requested_ci and ra.assigned_check_in_date:
                    new_ci = dateparser.parse(requested_ci).date()
                    if new_ci <= ra.assigned_check_in_date:
                        application.earliest_checkin_date = new_ci
                if requested_co and ra.assigned_check_out_date:
                    new_co = dateparser.parse(requested_co).date()
                    if new_co >= ra.assigned_check_out_date:
                        application.latest_checkout_date = new_co
            except (ValueError, OverflowError):
                return {'error': 'Invalid date format.'}
        elif application:
            # Accept: set requested dates to match assigned - no waitlist
            if ra.assigned_check_in_date:
                application.earliest_checkin_date = ra.assigned_check_in_date
            if ra.assigned_check_out_date:
                application.latest_checkout_date = ra.assigned_check_out_date

        # Connector children are NOT cascade-secured here. Each room - suite
        # and every connector - carries its own card on file and is secured
        # independently from its own row in the attendee rooms view, so each
        # is a separate booking end to end.
        session.add(ra)
        session.commit()

        # Only send the confirmation email when the room is initially secured.
        # If the card is being changed we don't need to send it again.
        if not was_secured:
            _queue_room_secured_email(session, ra)
            session.commit()
        return {'success': True}

    @ajax_gettable
    def vault_webhook(self, session, **params):
        """Webhook called by PCI Vault after a card is captured.

        Updates card metadata from the webhook payload. Structure:
        {
          "metadata": {"application_id": "..."},
          "token_info": {
            "token": "...",
            "safe_data": "{\"card_holder\": ..., \"last_four\": ..., \"card_type\": ...}",
            "card_metadata": {"issuer": [{"brand": ..., "issuing_bank": ..., ...}]},
            ...
          }
        }
        """
        # No CSRF gate on this handler, on purpose: it's an inbound
        # server-to-server call, not a browser form, so there is no session
        # to mint a token from. The shared webhook secret below is what
        # establishes authenticity.
        import hmac
        webhook_secret = cherrypy.request.headers.get('X-PCIVault-Webhook-Secret', '')
        if not c.VAULT_WEBHOOK_SECRET or not hmac.compare_digest(webhook_secret, c.VAULT_WEBHOOK_SECRET):
            cherrypy.response.status = 403
            return {'error': 'Invalid webhook secret'}

        # Parse JSON body
        try:
            body = json.loads(cherrypy.request.body.read())
        except Exception:
            cherrypy.response.status = 400
            return {'error': 'Invalid JSON body'}

        metadata = body.get('metadata', {})
        assignment_id = metadata.get('assignment_id', '')
        token_info = body.get('token_info', {})
        token = token_info.get('token', '')

        if not token or not assignment_id:
            cherrypy.response.status = 400
            return {'error': 'Missing token or assignment_id'}

        ra = session.query(RoomAssignment).get(assignment_id)
        if not ra:
            cherrypy.response.status = 404
            return {'error': 'Assignment not found'}

        # A webhook for an assignment with no stored token bootstraps the
        # card (the capture iframe's postMessage to the parent page can be
        # lost - the wizard polls card_status to recover). A different
        # token from a capture session opened AFTER the stored card was
        # captured means the attendee changed their card: adopt it and
        # drop the old card's metadata. A different token from an older
        # (or undated) session is a late retry for a card that has since
        # been replaced, and must not clobber the newer one.
        started = None
        if metadata.get('capture_started_at'):
            try:
                started = dateparser.parse(metadata['capture_started_at'])
            except (ValueError, OverflowError, TypeError):
                started = None
            if started is not None and started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
        is_newer_capture = started is not None and (
            not ra.cc_captured_at or started > ra.cc_captured_at)

        if not ra.cc_token:
            log.info("vault_webhook: bootstrapping card token onto assignment %s "
                     "(browser postMessage never saved one)", assignment_id)
            ra.cc_token = token
            ra.cc_captured_at = datetime.now(UTC)
        elif ra.cc_token == token:
            if is_newer_capture:
                log.info("vault_webhook: same card re-captured on assignment %s "
                         "(newer capture session)", assignment_id)
                ra.cc_captured_at = datetime.now(UTC)
        else:
            if not is_newer_capture:
                log.info("vault_webhook: ignoring stale token for assignment %s "
                         "(a different token is already stored)", assignment_id)
                return {'success': True}
            log.info("vault_webhook: replacing card token on assignment %s "
                     "(newer capture session)", assignment_id)
            for field in RoomAssignment.CC_FIELDS:
                setattr(ra, field, None)
            ra.cc_token = token
            ra.cc_captured_at = datetime.now(UTC)

        # Parse safe_data - documented as a JSON string with the card
        # holder, last four, etc., but tolerate it arriving as a plain
        # object (json.loads on a dict raises TypeError, which the old
        # code swallowed - metadata then silently never landed).
        safe_data = token_info.get('safe_data', '{}')
        if isinstance(safe_data, str):
            try:
                safe_data = json.loads(safe_data or '{}')
            except json.JSONDecodeError:
                log.warning("vault_webhook: unparseable safe_data for assignment %s: %r",
                            assignment_id, safe_data[:200])
                safe_data = {}
        if not isinstance(safe_data, dict):
            log.warning("vault_webhook: unexpected safe_data type %s for assignment %s",
                        type(safe_data).__name__, assignment_id)
            safe_data = {}

        def _first_of(mapping, *keys):
            for key in keys:
                if mapping.get(key):
                    return mapping[key]
            return ''

        updated = []
        for attr, keys in [('cc_last_four', ('last_four', 'last4')),
                           ('cc_card_type', ('card_type', 'scheme')),
                           ('cc_card_holder', ('card_holder', 'cardholder', 'name')),
                           ('cc_card_expiry', ('expiry', 'expiry_date'))]:
            value = _first_of(safe_data, *keys)
            if value:
                setattr(ra, attr, value)
                updated.append(attr)

        if not ra.cc_last_four:
            # safe_data may carry only a masked card number rather than a
            # separate last-four field - derive it from the trailing digits.
            masked = _first_of(safe_data, 'masked_card', 'masked_pan',
                               'masked_number', 'card_number', 'number', 'pan')
            match = re.search(r'(\d{4})\s*$', str(masked)) if masked else None
            if match:
                ra.cc_last_four = match.group(1)
                updated.append('cc_last_four(masked)')

        # Parse issuer metadata
        card_metadata = token_info.get('card_metadata') or {}
        issuers = card_metadata.get('issuer', []) if isinstance(card_metadata, dict) else []
        if issuers and isinstance(issuers, list):
            issuer = issuers[0]
            for attr, key in [('cc_issuer_brand', 'brand'),
                              ('cc_issuer_bank', 'issuing_bank'),
                              ('cc_issuer_country', 'country_name'),
                              ('cc_issuer_card_type', 'card_type'),
                              ('cc_issuer_card_level', 'card_level')]:
                if issuer.get(key):
                    setattr(ra, attr, issuer[key])
                    updated.append(attr)

        # The shape summary is the first thing to check when card metadata
        # doesn't show up in the admin UI: it reports what PCI Vault
        # actually sent versus which fields we managed to extract.
        log.info("vault_webhook: assignment %s body keys=%s token_info keys=%s "
                 "safe_data keys=%s issuers=%s updated=%s",
                 assignment_id, sorted(body), sorted(token_info),
                 sorted(safe_data), len(issuers) if isinstance(issuers, list) else 0,
                 updated or 'nothing')
        if not updated:
            redacted = {k: ('<redacted>' if k == 'token' else v)
                        for k, v in token_info.items()}
            log.warning("vault_webhook: no card metadata extracted for assignment %s; "
                        "token_info: %s", assignment_id, redacted)

        session.add(ra)
        session.commit()

        return {'success': True}

    @requires_account(LotteryApplication)
    def edit_room(self, session, id=None, assignment_id=None, attendee_id='',
                  message='', **params):
        """Edit a specific RoomAssignment's check-in/out dates and special
        requests. Connector rooms inherit their dates from the parent.

        `id` is the LotteryApplication id. Partition grants and other
        non-lottery rooms have no application, so room.html omits it and
        this handler finds the room from `assignment_id` alone.

        `attendee_id` is forwarded on the redirect back to the per-room
        editor so admin view-as-attendee context survives the round-trip.
        """
        application = session.lottery_application(id) if id else None

        if application:
            if application.parent_application:
                raise HTTPRedirect(
                    'index?attendee_id={}&message={}', application.attendee.id,
                    f"Only the leader of your {c.HOTEL_LOTTERY_GROUP_TERM.lower()} "
                    "may edit the room.")

            ra = _resolve_assignment(session, assignment_id, application,
                                     statuses='live')
            if not ra or ra.lottery_application_id != application.id:
                raise HTTPRedirect(
                    'index?attendee_id={}&message={}', application.attendee.id,
                    "Your entry does not have a room award to edit.")
        else:
            ra = _resolve_assignment(session, assignment_id)
            if not ra:
                raise HTTPRedirect('rooms?message={}', 'Room not found.')
        # requires_account only vouches for `id`/`attendee_id`, and make_room_leader
        # moves a room without relinking its application, so check the room's leader.
        _require_room_access(session, ra, attendee_id or (application.attendee_id if application else ''))

        viewer_id = attendee_id or ra.attendee_id

        if ra.parent_assignment_id:
            # Connector rooms follow the parent's dates - redirect to it.
            raise HTTPRedirect(_room_url(
                ra.parent_assignment_id, viewer_id,
                message="Connector rooms inherit their dates from the parent room."))

        # _resolve_assignment applies `statuses` only when it falls back to
        # the application's first room; an explicit assignment_id skips it.
        _require_live(ra, viewer_id)

        if cherrypy.request.method == "POST":
            check_csrf(params.get('csrf_token'))
            if ra.changes_locked:
                raise HTTPRedirect(_room_url(
                    ra.id, viewer_id,
                    message=_lock_message(ra)))

            from dateutil import parser as dateparser

            new_check_in = params.get('assigned_check_in_date')
            new_check_out = params.get('assigned_check_out_date')

            inv = ra.inventory

            # Availability check with partial confirmation + waitlist.
            # The engine (uber.hotel.waitlist.resize_assignment) confirms
            # whatever contiguous extension nights have capacity and
            # aren't already claimed by someone else's queue position,
            # stashes the wider request on the row's waitlisted_* columns
            # otherwise, and cascades everything to connector children.
            if new_check_in and new_check_out and inv:
                try:
                    new_ci = dateparser.parse(new_check_in).date()
                    new_co = dateparser.parse(new_check_out).date()
                except (ValueError, OverflowError):
                    raise HTTPRedirect(_room_url(
                        ra.id, viewer_id,
                        message='Please enter valid check-in and check-out dates.'))

                date_error = _check_stay_window(new_ci, new_co)
                if date_error:
                    raise HTTPRedirect(_room_url(
                        ra.id, viewer_id,
                        message=date_error))

                # Extension nights someone else is already queued for
                # are waitlisted behind them even when the block shows
                # open slots - the queue is served in FIFO order by the
                # admin Process Waitlist sweep, never from here.
                try:
                    result = resize_assignment(session, ra, new_ci, new_co)
                except WaitlistError as e:
                    raise HTTPRedirect(_room_url(
                        ra.id, viewer_id,
                        message=e.message))

                released_nights = result.released_nights
                if result.waitlisted_nights:
                    wl_strs = [d.strftime('%a %-m/%-d')
                               for d in result.waitlisted_nights]
                    message = (
                        f"Confirmed: {result.confirmed_ci.strftime('%a %-m/%-d')} - "
                        f"{result.confirmed_co.strftime('%a %-m/%-d')}. "
                        f"Waitlisted: {', '.join(wl_strs)}. "
                        f"You'll be notified if availability opens up.")
                elif released_nights:
                    rel_strs = [d.strftime('%a %-m/%-d') for d in released_nights]
                    message = (
                        f"Room dates updated: "
                        f"{result.confirmed_ci.strftime('%a %-m/%-d')} - "
                        f"{result.confirmed_co.strftime('%a %-m/%-d')}. "
                        f"Released: {', '.join(rel_strs)}.")
                else:
                    message = 'Room details updated.'
            else:
                if new_check_in:
                    ra.assigned_check_in_date = dateparser.parse(new_check_in).date()
                if new_check_out:
                    ra.assigned_check_out_date = dateparser.parse(new_check_out).date()

            # Only update fields the submitted form actually included -
            # room.html saves dates, requests, and billing address from
            # separate forms, and a dates-only POST must not blank the
            # other sections. Rewards numbers are per-room; the
            # application-level field only reflects the original entry.
            if 'special_requests' in params:
                ra.special_requests = params.get('special_requests', '')
            if 'hotel_rewards_number' in params:
                ra.hotel_rewards_number = params.get('hotel_rewards_number', '').strip()

            # Address fields live on the RoomAssignment.
            for field in ('address1', 'address2', 'city', 'region',
                          'zip_code', 'country'):
                if field in params:
                    setattr(ra, field, params.get(field, '').strip())

            session.add(ra)
            session.commit()
            if not message:
                message = 'Room details updated.'

        # No standalone edit page anymore - the per-room editor (`room`)
        # is the one place room details are viewed and changed, so GETs
        # land there too.
        raise HTTPRedirect(_room_url(
            ra.id,
            viewer_id,
            message=message))

    @requires_account(LotteryApplication)
    def send_room_invite(self, session, id, email='', **params):
        application = session.lottery_application(id)
        _require_post_csrf(params, f'room_group?id={application.id}')
        message = ''

        if application.parent_application:
            message = f"Only the leader of a {c.HOTEL_LOTTERY_GROUP_TERM.lower()} may send invites."
        elif not application.room_group_name:
            message = f"You must create a {c.HOTEL_LOTTERY_GROUP_TERM.lower()} before sending invites."
        else:
            max_group = _max_room_capacity_for_group(session, application)
            if len(application.valid_group_members) >= max_group:
                message = f"Your {c.HOTEL_LOTTERY_GROUP_TERM.lower()} is full."
            elif not email:
                message = "Please enter an email address."
            else:
                normalized = normalize_email_legacy(email)
                guest_attendee = session.query(Attendee).filter(
                    Attendee.normalized_email == normalized
                ).first()

                message = "If that email address is in our database they will receive an invite."
                if guest_attendee:
                    guest_app = getattr(guest_attendee, 'lottery_application', None)
                    if not guest_app:
                        guest_app = LotteryApplication(
                            attendee_id=guest_attendee.id,
                            status=c.PARTIAL,
                            entry_type=c.GROUP_ENTRY,
                            cellphone=guest_attendee.cellphone,
                        )
                        session.add(guest_app)
                        session.flush()
                    if guest_app.id == application.id:
                        message = "You cannot invite yourself."
                    elif not guest_app.parent_application_id and guest_app.invite_status != c.INVITE_PENDING:
                        token = str(uuid.uuid4())
                        guest_app.invite_token = token
                        guest_app.invited_by_id = application.id
                        guest_app.invite_status = c.INVITE_PENDING
                        guest_app.invite_expires_at = datetime.now() + timedelta(days=7)
                        session.add(guest_app)
                        session.commit()

                        # Send invite email
                        EmailService.queue_email(
                            session, 'room_guest_invite', guest_app,
                            subject=f'{c.EVENT_NAME} Hotel {c.HOTEL_LOTTERY_GROUP_TERM} Invite from {application.group_leader_name}',
                            data={
                            'leader': application,
                            'token': token,
                        })

                        raise HTTPRedirect('room_group?id={}&message={}', id, message)

        raise HTTPRedirect('room_group?id={}&message={}', id, message)

    @requires_account(Attendee)
    def accept_invite(self, session, token, attendee_id=None, **params):
        if not token:
            raise HTTPRedirect('../preregistration/homepage?message={}', 'Invalid invite link.')

        guest_app = session.query(LotteryApplication).filter_by(invite_token=token).first()
        if not guest_app:
            raise HTTPRedirect('../preregistration/homepage?message={}', 'Invite not found or already used.')

        if guest_app.invite_status != c.INVITE_PENDING:
            raise HTTPRedirect('../preregistration/homepage?message={}',
                               f'This invite has been {guest_app.invite_status_label.lower()}.')

        if guest_app.invite_expires_at and guest_app.invite_expires_at < datetime.now(UTC):
            guest_app.invite_status = c.INVITE_EXPIRED
            session.add(guest_app)
            session.commit()
            raise HTTPRedirect('../preregistration/homepage?message={}', 'This invite has expired.')

        leader_app = session.lottery_application(guest_app.invited_by_id)

        if cherrypy.request.method == 'POST':
            check_csrf(params.get('csrf_token'))
            if guest_app.parent_application_id:
                raise HTTPRedirect('../preregistration/homepage?message={}',
                                   f'You are already in a {c.HOTEL_LOTTERY_GROUP_TERM.lower()}.')

            msg, _ = _join_room_group(session, guest_app, leader_app.id)
            if msg:
                raise HTTPRedirect('accept_invite?token={}&message={}', token, msg)

            guest_app.invite_status = c.INVITE_ACCEPTED
            guest_app.invite_token = ''
            session.add(guest_app)
            session.commit()
            raise HTTPRedirect('index?attendee_id={}&message={}', guest_app.attendee.id,
                               f'You have joined {leader_app.room_group_name}!')

        return {
            'guest_app': guest_app,
            'leader_app': leader_app,
            'token': token,
        }

    def decline_invite(self, session, token, csrf_token=None, **params):
        """Decline a pending group invite. Clears the pending state so the
        invite stops showing on the leader's group page (a bare link home
        used to leave it pending forever)."""
        if cherrypy.request.method != 'POST':
            raise HTTPRedirect('accept_invite?token={}', token)
        check_csrf(csrf_token)

        guest_app = session.query(LotteryApplication).filter_by(invite_token=token).first()
        if not guest_app or guest_app.invite_status != c.INVITE_PENDING:
            raise HTTPRedirect('../preregistration/homepage?message={}',
                               'Invite not found or already handled.')

        guest_app.invite_status = c.INVITE_DECLINED
        guest_app.invite_token = ''
        guest_app.invited_by_id = None
        session.add(guest_app)
        session.commit()
        raise HTTPRedirect('../preregistration/homepage?message={}',
                           'You have declined the invitation.')

    @requires_account(LotteryApplication)
    def cancel_invite(self, session, id, invite_app_id, **params):
        application = session.lottery_application(id)
        _require_post_csrf(params, f'room_group?id={application.id}')
        invite_app = session.lottery_application(invite_app_id)

        if str(invite_app.invited_by_id) != str(application.id):
            raise HTTPRedirect('room_group?id={}&message={}', id, 'That invite does not belong to your group.')

        invite_app.invite_status = c.INVITE_CANCELLED
        invite_app.invite_token = ''
        invite_app.invited_by_id = None
        session.add(invite_app)
        session.commit()
        raise HTTPRedirect('room_group?id={}&message={}', id, 'Invite cancelled.')

