"""Room-data audit behind the hotel lottery admin's Room Issues report.

Cross-checks every live RoomAssignment (and the inventory / room-type
configuration) and produces two lists of issue dicts: room-level issues
(each tied to an assignment or application) and inventory-level issues
(configuration and capacity problems). The scan is intentionally all in
Python - no SQL view - so it's easy to add new checks: write a function
that takes the prebuilt audit context and returns issue dicts, then
register it in ROOM_CHECKS or INVENTORY_CHECKS.

Issues are recomputed on every page load, so admin hide-flags and notes
persist in HotelRoomIssueNote rows keyed to each issue's STABLE identity
(kind, target_type, target_id); the identity/annotate/filter/group
helpers here are shared by the report handler and the hide/unhide/note
POST handlers in uber.site_sections.hotel_lottery_admin.
"""
from collections import defaultdict
from datetime import timedelta

import sqlalchemy as sa
from sqlalchemy.orm import lazyload, selectinload
from sqlalchemy.orm.attributes import set_committed_value

from uber.config import c
from uber.hotel.queries import occupancy_by_block_night, overlaps
from uber.models import Attendee, LotteryApplication
from uber.models.hotel import (HotelRoomInventory, HotelRoomIssueNote,
                               InventoryPartition, InventoryPartitionBlock,
                               LotteryRoomType, RoomAssignment,
                               room_assignment_occupant)

# Listed only when the report is filtered to them: true of most rooms, rarely a problem.
QUIET_KINDS = frozenset({'under_capacity'})


def _room_issue(severity, kind, label, assignment, fix_url=None, extra=None):
    return {
        'severity': severity,
        'kind': kind,
        'label': label,
        'assignment': assignment,
        'fix_url': fix_url,
        'extra': extra or {},
    }


def _inv_issue(severity, kind, label, inventory=None, partition=None,
               room_type=None, fix_url=None, extra=None):
    return {
        'severity': severity,
        'kind': kind,
        'label': label,
        'inventory': inventory,
        'partition': partition,
        'room_type': room_type,
        'fix_url': fix_url,
        'extra': extra or {},
    }


def _type_id(inv):
    return (inv.suite_type_id if inv.is_suite else inv.room_type_id) if inv else None


def _peak_quantity(inv, nights):
    """The most rooms the block has on any night; per-night rows override
    the flat quantity, so the flat number alone can be 0 on a live block."""
    by_night = inv.night_quantity_map
    flat = inv.quantity or 0
    values = [by_night.get(night, flat) for night in nights] + list(by_night.values())
    if not nights:
        values.append(flat)
    return max(values)


def _stay_nights(ra):
    first, last = ra.assigned_check_in_date, ra.assigned_check_out_date
    if not first or not last:
        return []
    return [first + timedelta(days=i) for i in range((last - first).days)]


def build_audit_context(session):
    """Prefetch everything the issue checks share into one lookup dict.

    Keys:
      session - kept for the check that resolves a rare id lazily
        (partition_unconfigured).
      live - all live assignments; these are what we audit.
      by_id - {assignment_id: RoomAssignment} over the live set.
      occupant_ids - {assignment_id: {attendee_id}} from the occupant M2M.
      children_of - group-by-parent for childless-parent detection.
      room_type_parents / room_type_children_needed - connector config:
        room_type_id -> (parent_type_id, qty) it must follow, and the
        reverse (parent -> [(child_id, qty, child_name), ...]). With the
        current single-parent model that's at most one entry per child,
        but we model the reverse as a list so the same code handles any
        future multi-parent extension.
      all_types_by_id - every LotteryRoomType.
      all_inventory - all active inventory.
      inactive_inventory_in_use - inactive blocks that still hold live rooms.
      nights - every night of the event window ([] when it isn't configured).
      unroomable - {attendee_id: Attendee} for people on a live room who
        can no longer hold one.
      ended_confirmed - cancelled/expired rooms the hotel confirmed and has
        not confirmed cancelling.
      unroomed_members - [(member application, leader's room)].
      partition_blocks_by_inv - partition-block index keyed by
        inventory_id so the per-partition oversubscription check is a
        constant-time lookup per row.
      live_by_inv - live RAs grouped by inventory for the
        oversubscription scans.
      app_ids_with_rooms - application ids with at least one live room.
      mismatched_apps / awarded_apps - the status_mismatch populations.
      ci_start / co_end - the event window bounds (dates or None).
    """
    live = (session.query(RoomAssignment)
            .filter(RoomAssignment.is_live)
            .options(lazyload(RoomAssignment.attendee),
                     lazyload(RoomAssignment.occupants))
            .all())

    by_id = {ra.id: ra for ra in live}

    occupant_ids = defaultdict(set)
    for ra_id, attendee_id in session.execute(
            sa.select(room_assignment_occupant.c.room_assignment_id,
                      room_assignment_occupant.c.attendee_id)
            .join(RoomAssignment,
                  RoomAssignment.id == room_assignment_occupant.c.room_assignment_id)
            .where(RoomAssignment.is_live)):
        occupant_ids[ra_id].add(attendee_id)

    # Build group-by-parent for childless-parent detection.
    children_of = defaultdict(list)
    for ra in live:
        if ra.parent_assignment_id:
            children_of[ra.parent_assignment_id].append(ra)

    # Lookup: room_type_id -> list of (parent_type_id, qty) it must
    # follow. With the current single-parent model that's at most
    # one entry, but we model it as a list so the same code handles
    # any future multi-parent extension.
    room_type_parents = {}
    room_type_children_needed = defaultdict(list)
    all_types_by_id = {}
    for rt in session.query(LotteryRoomType).all():
        all_types_by_id[rt.id] = rt
        if rt.connects_to_type_id:
            room_type_parents[rt.id] = (rt.connects_to_type_id,
                                        rt.connector_quantity)
            room_type_children_needed[rt.connects_to_type_id].append(
                (rt.id, rt.connector_quantity, rt.name))

    # All active inventory, plus the partition-block index keyed by
    # inventory_id so the per-partition oversubscription check is a
    # constant-time lookup per row.
    all_inventory = (session.query(HotelRoomInventory)
                     .filter_by(active=True)
                     .options(selectinload(HotelRoomInventory.night_quantities))
                     .all())
    partition_blocks_by_inv = defaultdict(list)
    for pb in session.query(InventoryPartitionBlock).all():
        partition_blocks_by_inv[str(pb.inventory_id)].append(pb)

    # Live RAs grouped by inventory for the oversubscription scans.
    live_by_inv = defaultdict(list)
    for ra in live:
        if ra.inventory_id:
            live_by_inv[str(ra.inventory_id)].append(ra)

    # Apps with rooms should be AWARDED; apps without any live rooms
    # should NOT be AWARDED. The listener flips these in real time,
    # so any hit here means data was edited around the listener. Rooms
    # from a pending run don't count: their entries stay COMPLETE until
    # Award Winners.
    app_ids_with_rooms = {ra.lottery_application_id for ra in live
                          if ra.lottery_application_id and ra.is_released}
    mismatched_apps = []
    if app_ids_with_rooms:
        mismatched_apps = (session.query(LotteryApplication)
                           .filter(LotteryApplication.id.in_(app_ids_with_rooms))
                           .filter(LotteryApplication.status != c.AWARDED)
                           .filter(LotteryApplication.status != c.PROCESSED)
                           .all())
    awarded_apps = (session.query(LotteryApplication)
                    .filter(LotteryApplication.status == c.AWARDED)
                    .filter(~sa.exists().where(
                        RoomAssignment.lottery_application_id == LotteryApplication.id,
                        RoomAssignment.is_live, RoomAssignment.is_released))
                    .all())

    ci_start = c.HOTEL_LOTTERY_CHECKIN_START.date() if c.HOTEL_LOTTERY_CHECKIN_START else None
    co_end = c.HOTEL_LOTTERY_CHECKOUT_END.date() if c.HOTEL_LOTTERY_CHECKOUT_END else None
    nights = ([ci_start + timedelta(days=i) for i in range((co_end - ci_start).days)]
              if ci_start and co_end else [])

    inactive_inventory_in_use = list({
        ra.inventory.id: ra.inventory for ra in live
        if ra.inventory and not ra.inventory.active}.values())

    # An IN over a union, not OR-ed EXISTS: the latter runs a subplan per attendee.
    on_live_room = sa.union(
        sa.select(RoomAssignment.attendee_id).where(RoomAssignment.is_live),
        sa.select(room_assignment_occupant.c.attendee_id).join(
            RoomAssignment, RoomAssignment.id == room_assignment_occupant.c.room_assignment_id)
        .where(RoomAssignment.is_live))
    unroomable = {a.id: a for a in session.query(Attendee).filter(
        Attendee.id.in_(on_live_room), sa.not_(Attendee.can_hold_hotel_room))}

    ended_confirmed = (session.query(RoomAssignment)
                       .filter(~RoomAssignment.is_live,
                               sa.func.coalesce(RoomAssignment.hotel_confirmation_number, '') != '',
                               sa.func.coalesce(RoomAssignment.cancellation_confirmation_number, '') == '')
                       .options(lazyload(RoomAssignment.attendee), lazyload(RoomAssignment.occupants))
                       .all())

    # Members who joined a group after its room was awarded are not added to the room.
    roomed = set().union(*occupant_ids.values()) | {ra.attendee_id for ra in live}
    leader_rooms = defaultdict(list)
    for ra in live:
        if ra.lottery_application_id and ra.is_released and not ra.parent_assignment_id:
            leader_rooms[ra.lottery_application_id].append(ra)
    unroomed_members = []
    if leader_rooms:
        # Same people as LotteryApplication.valid_group_members. Ids first:
        # nearly every member is on a room, so few rows need loading.
        member_ids = [app_id for app_id, attendee_id in (
            session.query(LotteryApplication.id, LotteryApplication.attendee_id)
            .join(Attendee, Attendee.id == LotteryApplication.attendee_id)
            .filter(LotteryApplication.parent_application_id.in_(list(leader_rooms)),
                    LotteryApplication.status.in_([c.COMPLETE, c.REJECTED] + c.HOTEL_LOTTERY_AWARD_STATUSES),
                    Attendee.hotel_lottery_eligible)) if attendee_id not in roomed]
        if member_ids:
            unroomed_members = [
                (member, leader_rooms[member.parent_application_id][0])
                for member in session.query(LotteryApplication).filter(LotteryApplication.id.in_(member_ids))]

    # Physical-room catalog: rooms by id, and live assignments grouped by
    # physical room for the double-booking scan.
    from uber.models.hotel import PhysicalRoom
    physical_rooms = {r.id: r for r in session.query(PhysicalRoom).all()}
    live_by_physical = defaultdict(list)
    for ra in live:
        if ra.physical_room_id:
            live_by_physical[ra.physical_room_id].append(ra)

    return {
        'session': session,
        'live': live,
        'by_id': by_id,
        'occupant_ids': occupant_ids,
        'children_of': children_of,
        'room_type_parents': room_type_parents,
        'room_type_children_needed': room_type_children_needed,
        'all_types_by_id': all_types_by_id,
        'all_inventory': all_inventory,
        'partition_blocks_by_inv': partition_blocks_by_inv,
        'live_by_inv': live_by_inv,
        'app_ids_with_rooms': app_ids_with_rooms,
        'mismatched_apps': mismatched_apps,
        'awarded_apps': awarded_apps,
        'ci_start': ci_start,
        'co_end': co_end,
        'nights': nights,
        'inactive_inventory_in_use': inactive_inventory_in_use,
        'unroomable': unroomable,
        'ended_confirmed': ended_confirmed,
        'unroomed_members': unroomed_members,
        'physical_rooms': physical_rooms,
        'live_by_physical': live_by_physical,
    }


def _fix_url_for(ra):
    """Where to send an admin to fix a room issue.

    Falls back to the assignment editor when there is no application, which
    is the case for every manual and partition-grant room; those used to get
    no link at all.
    """
    app_id = ra.lottery_application_id
    if app_id:
        return f'form?id={app_id}'
    return f'edit_room_assignment?id={ra.id}'


def _fixes_for_ra(ra, primary='room'):
    """Ordered [{label, url}] for one assignment, built from what the row
    actually has. `primary` names which target goes first, since the most
    useful lever differs by issue: capacity problems are usually fixed on the
    inventory block, connector problems on the application.
    """
    options = {}
    options['room'] = {'label': 'Edit room', 'url': f'edit_room_assignment?id={ra.id}'}
    if ra.lottery_application_id:
        options['application'] = {'label': 'Open application',
                                  'url': f'form?id={ra.lottery_application_id}'}
    if ra.inventory_id:
        options['inventory'] = {'label': 'Edit inventory block',
                                'url': f'edit_inventory_item?id={ra.inventory_id}'}
    if ra.partition_id:
        options['partition'] = {'label': 'Edit partition',
                                'url': f'edit_partition?id={ra.partition_id}'}
    if ra.physical_room_id:
        options['physical'] = {'label': 'Edit physical room',
                               'url': f'edit_physical_room?id={ra.physical_room_id}'}

    order = [primary] + [k for k in ('room', 'application', 'inventory',
                                     'partition', 'physical') if k != primary]
    return [options[key] for key in order if key in options]


def check_orphan_connectors(ctx):
    """orphan_connector: connector's parent_assignment_id doesn't resolve
    to a live assignment for the same attendee (or the parent's room type
    no longer requires this connector)."""
    issues = []
    by_id = ctx['by_id']
    room_type_parents = ctx['room_type_parents']
    for ra in ctx['live']:
        if not ra.parent_assignment_id:
            continue
        fix = _fix_url_for(ra)
        parent = by_id.get(ra.parent_assignment_id)
        if not parent or parent.attendee_id != ra.attendee_id:
            issues.append(_room_issue(
                'error', 'orphan_connector',
                "Connector room without a matching parent suite "
                "assigned to the same attendee.",
                ra, fix))
        elif not parent.is_live:
            issues.append(_room_issue(
                'error', 'orphan_connector',
                f"Connector's parent suite is in status "
                f"{parent.status_label}, not live.",
                ra, fix))
        else:
            # Parent exists and is live - but does it actually
            # require a connector of THIS type? If an admin edited
            # the parent's inventory to a different room type, the
            # connector is now hanging off something that doesn't
            # need it.
            child_inv = ra.inventory
            child_type_id = _type_id(child_inv)
            parent_inv = parent.inventory
            parent_type_id = _type_id(parent_inv)
            expected_parent_type_id = None
            if child_type_id and child_type_id in room_type_parents:
                expected_parent_type_id = room_type_parents[child_type_id][0]
            if not expected_parent_type_id:
                # This child's room type isn't configured as a
                # connector at all anymore - somebody removed the
                # `connects_to_type_id` mapping after the room
                # was awarded.
                issues.append(_room_issue(
                    'error', 'orphan_connector',
                    "Connector's room type is no longer "
                    "configured to follow any parent.",
                    ra, fix))
            elif expected_parent_type_id != parent_type_id:
                issues.append(_room_issue(
                    'error', 'orphan_connector',
                    "Connector's parent assignment is no longer "
                    "the correct room type to require this "
                    "connector.",
                    ra, fix))
    return issues


def check_assignment_dates(ctx):
    """missing_dates / inverted_dates / out_of_range."""
    issues = []
    ci_start = ctx['ci_start']
    co_end = ctx['co_end']
    for ra in ctx['live']:
        fix = _fix_url_for(ra)
        if not ra.assigned_check_in_date or not ra.assigned_check_out_date:
            issues.append(_room_issue(
                'error', 'missing_dates',
                "Assignment is missing check-in and/or check-out date.",
                ra, fix))
        else:
            if ra.assigned_check_in_date >= ra.assigned_check_out_date:
                issues.append(_room_issue(
                    'error', 'inverted_dates',
                    "Check-out date is on or before the check-in date.",
                    ra, fix))
            if ci_start and ra.assigned_check_in_date < ci_start:
                issues.append(_room_issue(
                    'warning', 'out_of_range',
                    f"Check-in {ra.assigned_check_in_date} is before "
                    f"the event window opens ({ci_start}).",
                    ra, fix))
            if co_end and ra.assigned_check_out_date > co_end:
                issues.append(_room_issue(
                    'warning', 'out_of_range',
                    f"Check-out {ra.assigned_check_out_date} is after "
                    f"the event window closes ({co_end}).",
                    ra, fix))
    return issues


def check_occupancy(ctx):
    """over_capacity / under_capacity.

    Occupants vs inventory capacity. The booker (attendee_id) is ALWAYS
    implicitly an occupant - they're the name on the reservation - even
    when the room_assignment_occupant M2M row is missing (the
    ensure_booker_is_occupant presave keeps it in sync, but
    older/imported rows may lack it), so the booker counts toward capacity.
    """
    issues = []
    for ra in ctx['live']:
        inv = ra.inventory
        if not inv:
            continue
        fix = _fix_url_for(ra)
        occupant_ids = set(ctx['occupant_ids'].get(ra.id, ()))
        if ra.attendee_id:
            occupant_ids.add(ra.attendee_id)
        occupant_count = len(occupant_ids)
        cap = inv.capacity or 0
        min_cap = inv.min_capacity or 0
        if cap and occupant_count > cap:
            issues.append(_room_issue(
                'error', 'over_capacity',
                f"{occupant_count} occupants in a room with "
                f"capacity {cap}.",
                ra, fix))
        elif min_cap and occupant_count < min_cap:
            issues.append(_room_issue(
                'warning', 'under_capacity',
                f"{occupant_count} occupants in a room with "
                f"minimum {min_cap}.",
                ra, fix))
    return issues


def check_secured_without_payment(ctx):
    """secured_without_payment: status flipped to SECURED on a self-pay
    room but no CC vault token was ever captured. The secure flow
    normally requires the token before flipping, so this means the row
    was edited around the flow (admin override, imported state, etc.).
    Master-bill rooms (require_cc=False) are exempt - they have no
    payment info by design."""
    issues = []
    for ra in ctx['live']:
        if ra.status == c.SECURED and ra.require_cc and not ra.cc_token:
            issues.append(_room_issue(
                'error', 'secured_without_payment',
                "Room is marked Secured but has no credit card on "
                "file - the hotel will treat the reservation as "
                "unguaranteed.",
                ra, _fix_url_for(ra)))
    return issues


def check_childless_parents(ctx):
    """childless_parent: for each live primary whose room type is a
    connector parent, tally the live children by type and flag any
    required type that is short. Only a warning when the booker holds the
    connector as a separate room: the hotel still gets both."""
    issues = []
    children_of = ctx['children_of']
    room_type_children_needed = ctx['room_type_children_needed']
    standalone = defaultdict(list)
    for ra in ctx['live']:
        if not ra.parent_assignment_id and ra.inventory:
            standalone[(ra.attendee_id, _type_id(ra.inventory))].append(ra)
    for parent_ra in ctx['live']:
        if parent_ra.parent_assignment_id:
            continue  # only check primaries
        inv = parent_ra.inventory
        if not inv:
            continue
        parent_type_id = _type_id(inv)
        specs = room_type_children_needed.get(parent_type_id, [])
        if not specs:
            continue
        kids_by_type = defaultdict(int)
        for child in children_of.get(parent_ra.id, []):
            ci = child.inventory
            if ci:
                kids_by_type[_type_id(ci)] += 1
        for child_type_id, needed_qty, child_type_name in specs:
            got = kids_by_type.get(child_type_id, 0)
            if got < needed_qty:
                fix = f'form?id={parent_ra.lottery_application_id}' if parent_ra.lottery_application_id else None
                separate = [ra for ra in standalone.get((parent_ra.attendee_id, child_type_id), [])
                            if overlaps(ra.assigned_check_in_date, ra.assigned_check_out_date,
                                        parent_ra.assigned_check_in_date, parent_ra.assigned_check_out_date)]
                if got + len(separate) >= needed_qty:
                    issues.append(_room_issue(
                        'warning', 'childless_parent',
                        f"Connector '{child_type_name}' is booked as a separate "
                        f"room, not linked to this suite: {got} linked, needs "
                        f"{needed_qty}.",
                        parent_ra, fix))
                    continue
                issues.append(_room_issue(
                    'error', 'childless_parent',
                    f"Suite is missing required connector "
                    f"'{child_type_name}': has {got}, needs "
                    f"{needed_qty}.",
                    parent_ra, fix))
    return issues


def check_status_mismatch(ctx):
    """status_mismatch: app.status doesn't match its rooms (e.g. has
    rooms but status==COMPLETE; no rooms but status==AWARDED). Caught by
    the model listener under normal use; this is the audit backstop."""
    issues = []
    for app in ctx['mismatched_apps']:
        issues.append(_room_issue(
            'warning', 'status_mismatch',
            f"Application has live rooms but status is "
            f"{app.status_label}.",
            None,
            fix_url=f'form?id={app.id}',
            extra={'application': app}))

    # Apps marked AWARDED with zero live rooms - same story, other side.
    app_ids_with_rooms = ctx['app_ids_with_rooms']
    for app in ctx['awarded_apps']:
        if app.id not in app_ids_with_rooms:
            issues.append(_room_issue(
                'warning', 'status_mismatch',
                "Application is marked AWARDED but has no live rooms.",
                None,
                fix_url=f'form?id={app.id}',
                extra={'application': app}))
    return issues


def _same_suite(a, b):
    return (a.parent_assignment_id == b.id or b.parent_assignment_id == a.id
            or (a.parent_assignment_id and a.parent_assignment_id == b.parent_assignment_id))


def check_double_booked(ctx):
    """double_booked: two rooms share a person on overlapping nights; one
    issue per pair of rooms. The rooms of one suite don't count, and
    neither does a booker holding several non-lottery rooms in their own
    name, which is how department rooms are booked."""
    issues = []
    lottery_reasons = (c.LOTTERY_AWARD, c.SUITE_CONNECTOR)
    person_rooms = defaultdict(list)
    for ra in ctx['live']:
        if not ra.assigned_check_in_date or not ra.assigned_check_out_date:
            continue
        people = set(ctx['occupant_ids'].get(ra.id, ()))
        if ra.attendee_id:
            people.add(ra.attendee_id)
        for person_id in people:
            person_rooms[person_id].append(ra)

    # Rooms keep ctx['live'] order for every person, so a pair has one key.
    pairs = {}
    for person_id, ras in person_rooms.items():
        for i, a in enumerate(ras):
            for b in ras[i+1:]:
                if _same_suite(a, b):
                    continue
                if overlaps(a.assigned_check_in_date, a.assigned_check_out_date,
                            b.assigned_check_in_date, b.assigned_check_out_date):
                    pairs.setdefault((a.id, b.id), (a, b, set()))[2].add(person_id)

    for a, b, people in pairs.values():
        if (people == {a.attendee_id} and a.attendee_id == b.attendee_id
                and a.assignment_reason not in lottery_reasons
                and b.assignment_reason not in lottery_reasons):
            continue
        who = 'Occupant is' if len(people) == 1 else f'{len(people)} occupants are'
        fix = f'form?id={a.lottery_application_id}' if a.lottery_application_id else None
        issues.append(_room_issue(
            'warning', 'double_booked',
            f"{who} on two overlapping rooms "
            f"({a.assigned_check_in_date}->{a.assigned_check_out_date} and "
            f"{b.assigned_check_in_date}->{b.assigned_check_out_date}).",
            a, fix,
            extra={'other_assignment': b, 'shared_attendee_ids': people}))
    return issues


def check_inventory_blocks(ctx):
    """Per-inventory configuration and capacity checks: zero_quantity,
    inactive_parent, type_mismatch, partition_overallocated,
    oversubscribed_inventory, partition_unconfigured, and
    oversubscribed_partition."""
    session = ctx['session']
    partition_blocks_by_inv = ctx['partition_blocks_by_inv']
    live_by_inv = ctx['live_by_inv']
    nights = ctx['nights']
    inv_issues = []

    for inv in ctx['all_inventory']:
        inv_id = str(inv.id)
        ras = live_by_inv.get(inv_id, [])
        fix = f'edit_inventory_item?id={inv.id}'

        # Static config sanity:
        #   - active inventory with no rooms on any night = mistake
        #   - active inventory whose hotel/type is inactive = stranded
        if _peak_quantity(inv, nights) == 0:
            inv_issues.append(_inv_issue(
                'warning', 'zero_quantity',
                "Active inventory has no rooms on any night - "
                "either deactivate it or set a non-zero quantity.",
                inventory=inv, fix_url=fix))
        if inv.hotel and not inv.hotel.active:
            inv_issues.append(_inv_issue(
                'warning', 'inactive_parent',
                f"Inventory points at inactive hotel "
                f"'{inv.hotel.name}'.",
                inventory=inv, fix_url=fix,
                extra={'parent_kind': 'hotel', 'parent_id': str(inv.hotel.id)}))
        rt = inv.suite_type if inv.is_suite else inv.room_type
        if rt and not rt.active:
            inv_issues.append(_inv_issue(
                'warning', 'inactive_parent',
                f"Inventory points at inactive room type "
                f"'{rt.name}'.",
                inventory=inv, fix_url=fix,
                extra={'parent_kind': 'room_type', 'parent_id': str(rt.id)}))
        if inv.is_suite and not inv.suite_type:
            inv_issues.append(_inv_issue(
                'warning', 'type_mismatch',
                "Inventory is flagged as a suite but has no "
                "suite_type set.",
                inventory=inv, fix_url=fix))
        if not inv.is_suite and not inv.room_type:
            inv_issues.append(_inv_issue(
                'warning', 'type_mismatch',
                "Inventory is flagged as a standard room but has "
                "no room_type set.",
                inventory=inv, fix_url=fix))

        # Partition blocks that can together take more rooms than the
        # inventory has on a night: a configuration bug, not a runtime
        # overlap. Each partition is limited to the night's quantity, so a
        # closed night can't be over-allocated.
        blocks = partition_blocks_by_inv.get(inv_id, [])
        partition_total = sum(pb.quantity for pb in blocks)
        short_nights = []
        for night in nights or [None]:
            qty = inv.quantity_for_night(night) if night else (inv.quantity or 0)
            reachable = sum(min(pb.quantity, qty) for pb in blocks)
            if reachable > qty:
                short_nights.append((night, reachable, qty))
        short_nights.sort(key=lambda n: n[2] - n[1])
        if short_nights:
            worst_night, _reachable, worst_qty = short_nights[0]
            # Largest allocator first.
            breakdown = sorted(
                ({'id': str(pb.partition_id),
                  'name': (pb.partition.name if pb.partition
                           else f'id {pb.partition_id}'),
                  'quantity': pb.quantity}
                 for pb in blocks),
                key=lambda p: p['quantity'], reverse=True)
            when = (f" on {worst_night} ({len(short_nights)} night(s) affected)"
                    if worst_night else "")
            inv_issues.append(_inv_issue(
                'error', 'partition_overallocated',
                f"Partition blocks sum to {partition_total} rooms "
                f"but this inventory only has {worst_qty}{when}.",
                inventory=inv, fix_url=fix,
                extra={'partition_total': partition_total,
                       'inventory_quantity': worst_qty,
                       'partitions': breakdown,
                       'short_nights': short_nights}))

        # Night-level oversubscription: walk every night in the
        # event window covered by an assignment and tally occupancy
        # vs. inv.quantity_for_night (per-night rows override the flat
        # quantity; an explicit 0 row closes the night).
        if not ras:
            continue
        hist = occupancy_by_block_night(ras, by_partition=True)
        night_occupancy = defaultdict(int)
        night_partition_occupancy = {}
        for (_iid, pid), nights in hist.items():
            for night, n in nights.items():
                night_occupancy[night] += n
            if pid:
                night_partition_occupancy[pid] = nights

        # Inventory-wide oversubscription.
        bad_nights = []
        for night, used in sorted(night_occupancy.items()):
            cap = inv.quantity_for_night(night)
            if used > cap:
                bad_nights.append((night, used, cap))
        # Worst night first: the label and the report lead with it.
        bad_nights.sort(key=lambda n: n[2] - n[1])
        if bad_nights:
            inv_issues.append(_inv_issue(
                'error', 'oversubscribed_inventory',
                f"Inventory is oversubscribed on "
                f"{len(bad_nights)} night(s). Worst: "
                f"{bad_nights[0][0]} ({bad_nights[0][1]} "
                f"assigned vs cap {bad_nights[0][2]}).",
                inventory=inv, fix_url=fix,
                extra={'bad_nights': bad_nights}))

        # Per-partition oversubscription. Each partition block has a
        # carve-out quantity, so an inventory can be fine in aggregate
        # but still exceed a single partition's slice.
        blocks_by_partition = {str(pb.partition_id): pb for pb in blocks}
        for part_id, by_night in night_partition_occupancy.items():
            pb = blocks_by_partition.get(str(part_id))
            if not pb:
                # Live RAs assigned to a partition that has no block
                # on this inventory - also a configuration issue.
                bad_partition = session.query(InventoryPartition).get(part_id)
                part_name = (bad_partition.name
                             if bad_partition else f"id {part_id}")
                inv_issues.append(_inv_issue(
                    'error', 'partition_unconfigured',
                    f"Partition '{part_name}' has live "
                    f"assignments on this inventory but no "
                    f"matching partition block. Add a block "
                    f"(or move the assignments).",
                    inventory=inv,
                    partition=bad_partition,
                    fix_url=(f'edit_partition?id={part_id}'
                             if bad_partition else fix)))
                continue
            bad = []
            for night, used in sorted(by_night.items()):
                cap = min(pb.quantity, inv.quantity_for_night(night))
                if used > cap:
                    bad.append((night, used, cap))
            bad.sort(key=lambda n: n[2] - n[1])
            if bad:
                inv_issues.append(_inv_issue(
                    'error', 'oversubscribed_partition',
                    f"Partition '{pb.partition.name}' is "
                    f"oversubscribed on {len(bad)} night(s). "
                    f"Worst: {bad[0][0]} ({bad[0][1]} "
                    f"assigned vs cap {bad[0][2]}).",
                    inventory=inv, partition=pb.partition,
                    fix_url=fix, extra={'bad_nights': bad}))

    return inv_issues


def check_connector_capacity(ctx):
    """broken_connector_config / insufficient_connectors.

    If a room type follows another, the lottery (when it awards a full
    parent inventory) needs enough child inventory to satisfy the
    coupling. Checked per hotel, since connectors are physical neighbors
    and can't follow across properties. Quantities are each block's
    busiest night, and a deactivated block still counts while it holds
    live rooms."""
    all_types_by_id = ctx['all_types_by_id']
    nights = ctx['nights']
    inv_issues = []

    hotels = {}
    qty_by_hotel_type = defaultdict(lambda: defaultdict(int))
    for inv in ctx['all_inventory'] + ctx['inactive_inventory_in_use']:
        tid = _type_id(inv)
        if not tid:
            continue
        hotels[inv.hotel_id] = inv.hotel
        qty_by_hotel_type[inv.hotel_id][tid] += _peak_quantity(inv, nights)

    for rt in all_types_by_id.values():
        if not rt.connects_to_type_id or rt.connector_quantity <= 0:
            continue
        parent = all_types_by_id.get(rt.connects_to_type_id)
        if not parent:
            inv_issues.append(_inv_issue(
                'error', 'broken_connector_config',
                f"Room type '{rt.name}' follows a parent that "
                "no longer exists.",
                room_type=rt,
                fix_url=f'edit_room_type?id={rt.id}'))
            continue

        for hotel_id, types_at_hotel in qty_by_hotel_type.items():
            p_here = types_at_hotel.get(parent.id, 0)
            if p_here <= 0:
                continue
            c_here = types_at_hotel.get(rt.id, 0)
            local_needed = p_here * rt.connector_quantity
            if c_here < local_needed:
                hotel = hotels.get(hotel_id)
                inv_issues.append(_inv_issue(
                    'error', 'insufficient_connectors',
                    f"Hotel '{hotel.name if hotel else hotel_id}' "
                    f"offers {p_here} '{parent.name}' rooms but "
                    f"only has {c_here} '{rt.name}' connector "
                    f"rooms (needs {local_needed}).",
                    room_type=rt,
                    fix_url=f'edit_room_type?id={rt.id}',
                    extra={'hotel': hotel,
                           'parent_total_here': p_here,
                           'child_total_here': c_here,
                           'needed_here': local_needed}))

    return inv_issues


# The registries the collector iterates. Room checks attach to a
# RoomAssignment (or an application, for status_mismatch); inventory
# checks describe a mismatch between configured inventory and the
# lottery's load (or static configuration mistakes) and are collected
# into a separate list so the template can put them on their own tab.
# Order matters only for display: per-assignment groups list their
# issues in registry order.

def check_physical_double_booked(ctx):
    """physical_double_booked: two live assignments on the same physical
    room with overlapping nights (checkout day exclusive, so back-to-back
    turnover is fine)."""
    issues = []
    for room_id, ras in ctx['live_by_physical'].items():
        if len(ras) < 2:
            continue
        room = ctx['physical_rooms'].get(room_id)
        number = room.room_number if room else '?'
        dated = [ra for ra in ras
                 if ra.assigned_check_in_date and ra.assigned_check_out_date]
        for i, a in enumerate(dated):
            for b in dated[i + 1:]:
                if overlaps(a.assigned_check_in_date, a.assigned_check_out_date,
                            b.assigned_check_in_date, b.assigned_check_out_date):
                    issues.append(_room_issue(
                        'error', 'physical_double_booked',
                        f"Physical room {number} is double-booked "
                        f"({a.assigned_check_in_date}->{a.assigned_check_out_date} "
                        f"overlaps {b.assigned_check_in_date}->"
                        f"{b.assigned_check_out_date}).",
                        a, fix_url=_fix_url_for(a),
                        extra={'other_assignment': b, 'physical_room': ctx['physical_rooms'].get(room_id)}))
    return issues


def check_physical_block_mismatch(ctx):
    """physical_block_mismatch: an assignment whose physical room belongs
    to a different inventory block than the assignment itself - the guest
    would get a different room category than they were awarded."""
    issues = []
    for ra in ctx['live']:
        if not ra.physical_room_id:
            continue
        room = ctx['physical_rooms'].get(ra.physical_room_id)
        if room and room.inventory_id and ra.inventory_id \
                and room.inventory_id != ra.inventory_id:
            issues.append(_room_issue(
                'warning', 'physical_block_mismatch',
                f"Physical room {room.room_number} is in a different "
                f"inventory block than this booking.",
                ra, fix_url=_fix_url_for(ra)))
    return issues


def check_physical_catalog_counts(ctx):
    """catalog_count_mismatch: for blocks that HAVE a physical-room
    catalog, the in-service room count differs from the block's quantity
    on its busiest night. Quantities are deliberately independent of the
    catalog - this is an advisory warning, not an enforcement."""
    issues = []
    per_block = defaultdict(int)
    for room in ctx['physical_rooms'].values():
        if room.inventory_id and not room.out_of_service:
            per_block[room.inventory_id] += 1
    for inv in ctx['all_inventory']:
        count = per_block.get(inv.id)
        quantity = _peak_quantity(inv, ctx['nights'])
        if count is not None and count != quantity:
            issues.append(_inv_issue(
                'warning', 'catalog_count_mismatch',
                f"Block quantity is {quantity} on its busiest night but the "
                f"physical-room catalog has {count} in-service room(s).",
                inventory=inv,
                fix_url=f'physical_rooms?hotel_id={inv.hotel_id}'))
    return issues


def check_physical_room_wrong_hotel(ctx):
    """physical_room_wrong_hotel: a physical room categorized into an
    inventory block that belongs to a different hotel."""
    issues = []
    inv_by_id = {inv.id: inv for inv in ctx['all_inventory']}
    for room in ctx['physical_rooms'].values():
        inv = inv_by_id.get(room.inventory_id) if room.inventory_id else None
        if inv and inv.hotel_id and inv.hotel_id != room.hotel_id:
            issues.append(_inv_issue(
                'error', 'physical_room_wrong_hotel',
                f"Physical room {room.room_number} belongs to a block at a "
                f"different hotel.",
                inventory=inv,
                fix_url=f'edit_physical_room?id={room.id}',
                extra={'physical_room': room}))
    return issues


def check_invalid_badges(ctx):
    """invalid_badge: the booker or a roommate can no longer hold a room
    (badge refunded, deferred, invalid...). An error for the booker, whose
    name is on the reservation."""
    issues = []
    unroomable = ctx['unroomable']
    if not unroomable:
        return issues
    for ra in ctx['live']:
        people = set(ctx['occupant_ids'].get(ra.id, ())) | {ra.attendee_id}
        gone = sorted((unroomable[pid] for pid in people if pid in unroomable),
                      key=lambda a: a.id != ra.attendee_id)
        if not gone:
            continue
        names = ', '.join(f"{a.full_name} ({a.badge_status_label})" for a in gone)
        is_booker = gone[0].id == ra.attendee_id
        issues.append(_room_issue(
            'error' if is_booker else 'warning', 'invalid_badge',
            f"{'Booker' if is_booker else 'Roommate'} no longer has a badge "
            f"that can hold a room: {names}.",
            ra, _fix_url_for(ra)))
    return issues


def check_card_deadline(ctx):
    """card_no_deadline: waiting on a card with no deadline, so the room
    never expires and holds its inventory indefinitely."""
    issues = []
    for ra in ctx['live']:
        if (ra.status == c.ASSIGNED and ra.require_cc and not ra.cc_token
                and not ra.deposit_cutoff_date and ra.is_released):
            issues.append(_room_issue(
                'warning', 'card_no_deadline',
                "Room needs a credit card but has no deadline, so it "
                "will never expire.",
                ra, _fix_url_for(ra)))
    return issues


def check_closed_nights(ctx):
    """closed_night: the stay includes a night on which its block has no
    rooms at all."""
    issues = []
    for ra in ctx['live']:
        inv = ra.inventory
        if not inv:
            continue
        closed = [night for night in _stay_nights(ra) if inv.quantity_for_night(night) == 0]
        if closed:
            issues.append(_room_issue(
                'error', 'closed_night',
                f"Block has no rooms on {', '.join(str(n) for n in closed)}, "
                f"which this stay includes.",
                ra, _fix_url_for(ra)))
    return issues


def check_unconfirmed_cancellations(ctx):
    """cancel_unconfirmed: the hotel confirmed the room, we since cancelled
    or expired it, and no cancellation number has come back."""
    return [_room_issue(
        'warning', 'cancel_unconfirmed',
        f"Room is {ra.status_label} but the hotel confirmed it "
        f"({ra.hotel_confirmation_number}) and has not confirmed cancelling it.",
        ra, _fix_url_for(ra)) for ra in ctx['ended_confirmed']]


def check_unroomed_members(ctx):
    """member_not_roomed: a member of an awarded group is on no room. The
    award copies the group onto the room once; later joiners are missed."""
    issues = []
    for member, ra in ctx['unroomed_members']:
        name = member.attendee.full_name if member.attendee else 'A group member'
        issues.append(_room_issue(
            'warning', 'member_not_roomed',
            f"{name} is in this room group but is not on any room.",
            ra, _fix_url_for(ra), extra={'member_application': member}))
    return issues


ROOM_CHECKS = [
    check_orphan_connectors,
    check_assignment_dates,
    check_closed_nights,
    check_occupancy,
    check_invalid_badges,
    check_secured_without_payment,
    check_card_deadline,
    check_childless_parents,
    check_status_mismatch,
    check_double_booked,
    check_unroomed_members,
    check_unconfirmed_cancellations,
    check_physical_double_booked,
    check_physical_block_mismatch,
]

INVENTORY_CHECKS = [
    check_inventory_blocks,
    check_connector_capacity,
    check_physical_catalog_counts,
    check_physical_room_wrong_hotel,
]


def collect_issues(session):
    """Run every registered check. Returns (room_issues, inv_issues)."""
    ctx = build_audit_context(session)
    issues = []
    for check in ROOM_CHECKS:
        issues.extend(check(ctx))
    inv_issues = []
    for check in INVENTORY_CHECKS:
        inv_issues.extend(check(ctx))
    return issues, inv_issues


def load_issue_notes(session):
    """Admin hide-flags + notes, keyed by each issue's stable identity
    (kind, target_type, target_id)."""
    return {
        (n.issue_kind, n.target_type, n.target_id): n
        for n in session.query(HotelRoomIssueNote).all()
    }


def purge_issue_notes(session, target_type, target_id):
    """Drop the hide flags and notes keyed to a row that is being deleted.

    Inventory issues that are partition-scoped key as "inv_id|partition_id"
    (see issue_identity), so deleting an inventory block has to match that
    prefix and deleting a partition has to match that suffix. Exact-match-only
    would leave orphaned notes that reappear against a recycled id.
    """
    from uber.models.hotel import HotelRoomIssueNote

    target_id = str(target_id)
    query = session.query(HotelRoomIssueNote)
    if target_type == 'partition':
        # Both the partition's own notes and the inventory notes scoped to it.
        query = query.filter(sa.or_(
            sa.and_(HotelRoomIssueNote.target_type == 'partition',
                    HotelRoomIssueNote.target_id == target_id),
            sa.and_(HotelRoomIssueNote.target_type == 'inventory',
                    HotelRoomIssueNote.target_id.like('%|' + target_id))))
    elif target_type == 'inventory':
        query = query.filter(
            HotelRoomIssueNote.target_type == 'inventory',
            sa.or_(HotelRoomIssueNote.target_id == target_id,
                   HotelRoomIssueNote.target_id.like(target_id + '|%')))
    else:
        query = query.filter(HotelRoomIssueNote.target_type == target_type,
                             HotelRoomIssueNote.target_id == target_id)

    removed = query.count()
    query.delete(synchronize_session=False)
    return removed


def issue_identity(iss):
    """The stable (target_type, target_id) identity for an issue dict,
    used to key HotelRoomIssueNote rows across recomputes."""
    ra = iss.get('assignment')
    inv = iss.get('inventory')
    rt = iss.get('room_type')
    part = iss.get('partition')
    extra_app = (iss.get('extra') or {}).get('application')
    if ra is not None:
        return ('room_assignment', str(ra.id))
    if inv is not None:
        # Pair inventory + partition for partition-scoped issues so
        # hiding one partition's oversubscription doesn't hide the
        # whole block's.
        tid = str(inv.id)
        if part is not None:
            tid += '|' + str(part.id)
        return ('inventory', tid)
    if rt is not None:
        return ('room_type', str(rt.id))
    if part is not None:
        return ('partition', str(part.id))
    if extra_app is not None:
        return ('lottery_application', str(extra_app.id))
    return ('other', iss.get('kind') or 'unknown')


# Which target an admin should reach for first, per issue kind. Anything not
# listed leads with the room (for room issues) or the block (for inventory
# issues), which is the right default for most.
_PRIMARY_FIX = {
    'over_capacity': 'inventory',
    'under_capacity': 'inventory',
    'childless_parent': 'application',
    'status_mismatch': 'application',
    'physical_block_mismatch': 'physical',
    'oversubscribed_partition': 'partition',
    'partition_unconfigured': 'partition',
    'partition_overallocated': 'partition',
    'physical_room_wrong_hotel': 'physical',
}


def _inventory_fixes(iss):
    """Ordered fix targets for an inventory-scoped issue, best first per
    _PRIMARY_FIX (defaulting to the inventory block)."""
    inv = iss.get('inventory')
    partition = iss.get('partition')
    room_type = iss.get('room_type')
    extra = iss.get('extra') or {}
    kind = iss.get('kind') or ''

    options = {}
    if inv is not None:
        options['inventory'] = {'label': 'Edit inventory block',
                                'url': f'edit_inventory_item?id={inv.id}'}
    if partition is not None:
        options['partition'] = {'label': 'Edit partition',
                                'url': f'edit_partition?id={partition.id}'}
    elif extra.get('partitions'):
        # partition_overallocated carries a per-partition breakdown
        # rather than a single partition; lead with the largest allocator.
        options['partition'] = {
            'label': 'Edit partition',
            'url': f"edit_partition?id={extra['partitions'][0]['id']}"}
    if room_type is not None:
        options['room_type'] = {'label': 'Edit room type',
                                'url': f'edit_room_type?id={room_type.id}'}
    physical_room = extra.get('physical_room')
    if physical_room is not None:
        options['physical'] = {'label': 'Edit physical room',
                               'url': f'edit_physical_room?id={physical_room.id}'}

    primary = _PRIMARY_FIX.get(kind, 'inventory')
    if primary not in options:
        primary = 'inventory'
    order = [primary] + [k for k in ('inventory', 'partition', 'room_type',
                                     'physical') if k != primary]
    fixes = [options[key] for key in order if key in options]

    # inactive_parent covers two different broken parents, so point at
    # whichever one is actually inactive.
    if extra.get('parent_kind') == 'hotel' and extra.get('parent_id'):
        fixes.append({'label': 'Edit hotel', 'url': f"edit_hotel?id={extra['parent_id']}"})
    elif extra.get('parent_kind') == 'room_type' and extra.get('parent_id'):
        fixes.append({'label': 'Edit room type',
                      'url': f"edit_room_type?id={extra['parent_id']}"})

    if kind in ('catalog_count_mismatch', 'physical_room_wrong_hotel'):
        url = 'physical_rooms'
        if inv is not None and inv.hotel_id:
            url = f'physical_rooms?hotel_id={inv.hotel_id}'
        fixes.append({'label': 'Physical rooms', 'url': url})

    if kind == 'insufficient_connectors':
        fixes.append({'label': 'Manage inventory', 'url': 'manage_inventory'})

    return fixes


def _issue_fixes(iss):
    """Every place an admin could go to resolve this issue, best first."""
    if iss.get('fixes'):
        return iss['fixes']

    ra = iss.get('assignment')
    if ra is not None:
        primary = _PRIMARY_FIX.get(iss.get('kind'), 'room')
        # An inventory-led fix is only reachable when the row has a block.
        if primary == 'inventory' and not ra.inventory_id:
            primary = 'room'
        if primary == 'partition' and not ra.partition_id:
            primary = 'room'
        if primary == 'physical' and not ra.physical_room_id:
            primary = 'room'
        if primary == 'application' and not ra.lottery_application_id:
            primary = 'room'
        fixes = _fixes_for_ra(ra, primary=primary)

        # Double-booking needs both rooms, not just the one the issue is filed
        # against.
        other = (iss.get('extra') or {}).get('other_assignment')
        if other is not None:
            fixes.append({'label': 'Edit the conflicting room',
                          'url': f'edit_room_assignment?id={other.id}'})
        member = (iss.get('extra') or {}).get('member_application')
        if member is not None:
            fixes.append({'label': "Open member's entry", 'url': f'form?id={member.id}'})
        return fixes

    fixes = _inventory_fixes(iss)
    if not fixes:
        app = (iss.get('extra') or {}).get('application')
        if app is not None:
            fixes = [{'label': 'Open application', 'url': f'form?id={app.id}'}]
        elif iss.get('fix_url'):
            fixes = [{'label': 'Fix', 'url': iss['fix_url']}]
    return fixes


def annotate_issues(issue_list, notes_by_key):
    """Annotate every issue in place with its stable identity, its fix
    targets, and its note + hidden flag (so the caller can split shown vs
    hidden)."""
    for iss in issue_list:
        ttype, tid = issue_identity(iss)
        iss['target_type'] = ttype
        iss['target_id'] = tid
        iss['fixes'] = _issue_fixes(iss)
        # Kept for anything still reading the single-URL form, and pointed at
        # the same place the list leads with so the two cannot disagree.
        if iss['fixes']:
            iss['fix_url'] = iss['fixes'][0]['url']
        note = notes_by_key.get((iss.get('kind'), ttype, tid))
        iss['note'] = note
        iss['admin_notes'] = note.admin_notes if note else ''
        iss['hidden'] = bool(note and note.hidden)


def prefetch_issue_relations(session, issue_list, attendees=False):
    """Bulk-load the applications (and, for search, the bookers) that
    grouping and display read off each issue's assignment, so those
    many-to-one lookups don't issue one query per row."""
    ras = [iss['assignment'] for iss in issue_list if iss.get('assignment') is not None]
    relations = [('lottery_application', 'lottery_application_id', LotteryApplication)]
    if attendees:
        relations.append(('attendee', 'attendee_id', Attendee))
    for attr, fk, model in relations:
        ids = {getattr(ra, fk) for ra in ras if getattr(ra, fk)}
        if not ids:
            continue
        by_id = {row.id: row for row in session.query(model).filter(model.id.in_(ids))}
        for ra in ras:
            if getattr(ra, fk) in by_id:
                set_committed_value(ra, attr, by_id[getattr(ra, fk)])


def issue_haystack(iss):
    """Free-text search matches a lowercase haystack per issue built
    from the human-relevant context (hotel, room type, attendee, conf #,
    partition) plus the issue kind/label, so admins can search by any of
    them."""
    parts = [iss.get('kind') or '', iss.get('label') or '',
             iss.get('severity') or '']
    ra = iss.get('assignment')
    if ra is not None:
        inv = ra.inventory
        if inv:
            parts.append(inv.name or '')
            if inv.hotel:
                parts.append(inv.hotel.name or '')
            rt = inv.suite_type if inv.is_suite else inv.room_type
            if rt:
                parts.append(rt.name or '')
        if ra.attendee:
            parts.append(ra.attendee.full_name or '')
            parts.append(ra.attendee.email or '')
        app = ra.lottery_application
        if app and app.confirmation_num:
            parts.append(app.confirmation_num)
    # Inventory-level issue context.
    inv2 = iss.get('inventory')
    if inv2 is not None:
        parts.append(inv2.name or '')
        if inv2.hotel:
            parts.append(inv2.hotel.name or '')
    rt2 = iss.get('room_type')
    if rt2 is not None:
        parts.append(rt2.name or '')
    part = iss.get('partition')
    if part is not None:
        parts.append(part.name or '')
    # status_mismatch and friends stash the application in extra.
    extra_app = (iss.get('extra') or {}).get('application')
    if extra_app is not None:
        if extra_app.confirmation_num:
            parts.append(extra_app.confirmation_num)
        if extra_app.attendee:
            parts.append(extra_app.attendee.full_name or '')
    return ' '.join(parts).lower()


def filter_issues(issue_list, severity, kind, needle):
    """Apply the report's severity / kind / free-text filters. `needle`
    is the already-lowercased search term ('' for no search)."""
    def _passes(iss):
        if severity in ('error', 'warning') and iss['severity'] != severity:
            return False
        if kind not in ('all', '', None) and iss.get('kind') != kind:
            return False
        if needle and needle not in issue_haystack(iss):
            return False
        return True

    return [i for i in issue_list if _passes(i)]


# Room issues group by RA id (or `app:<id>` for application-level
# issues); inventory issues group by inventory (or room type).
# Each group inherits the worst severity of its issues. The same
# helpers group the shown and hidden lists.
def _group_sort_key(g):
    sev = 0 if g['severity'] == 'error' else 1
    ra = g['assignment']
    hotel_name = (ra.inventory.hotel.name
                  if ra and ra.inventory and ra.inventory.hotel else '~')
    conf = (g['application'].confirmation_num
            if g['application'] else '~')
    return (sev, hotel_name, conf or '~')


def _inv_group_sort_key(g):
    sev = 0 if g['severity'] == 'error' else 1
    inv = g['inventory']
    rt = g['room_type']
    hotel_name = (inv.hotel.name if inv and inv.hotel else '~')
    inv_name = (inv.name if inv else (rt.name if rt else '~'))
    return (sev, hotel_name, inv_name)


def group_room_issues(issue_list):
    by_key = {}
    order = []
    for iss in issue_list:
        ra = iss.get('assignment')
        app = (iss.get('extra') or {}).get('application')
        if ra:
            key = ra.id
            group_app = app or ra.lottery_application
        elif app:
            key = f'app:{app.id}'
            group_app = app
        else:
            key = f'orphaned-issue-{len(order)}'
            group_app = None
        if key not in by_key:
            by_key[key] = {
                'key': key, 'assignment': ra, 'application': group_app,
                'issues': [], 'severity': 'warning',
            }
            order.append(key)
        by_key[key]['issues'].append(iss)
        if iss['severity'] == 'error':
            by_key[key]['severity'] = 'error'
    return sorted([by_key[k] for k in order], key=_group_sort_key)


def group_inventory_issues(issue_list):
    by_key = {}
    order = []
    for iss in issue_list:
        inv = iss.get('inventory')
        rt = iss.get('room_type')
        if inv:
            key = f'inv:{inv.id}'
        elif rt:
            key = f'rt:{rt.id}'
        else:
            key = f'other:{len(order)}'
        if key not in by_key:
            by_key[key] = {
                'key': key, 'inventory': inv, 'room_type': rt,
                'issues': [], 'severity': 'warning',
            }
            order.append(key)
        by_key[key]['issues'].append(iss)
        if iss['severity'] == 'error':
            by_key[key]['severity'] = 'error'
    return sorted([by_key[k] for k in order], key=_inv_group_sort_key)


def get_or_make_issue_note(session, issue_kind, target_type, target_id):
    """Fetch (or create, unsaved) the HotelRoomIssueNote for an
    issue's stable identity. Stamps the acting admin so we know who
    last touched it."""
    from uber.hotel.perms import _current_admin_account
    note = (session.query(HotelRoomIssueNote)
            .filter_by(issue_kind=issue_kind, target_type=target_type,
                       target_id=str(target_id))
            .one_or_none())
    if not note:
        note = HotelRoomIssueNote(
            issue_kind=issue_kind, target_type=target_type,
            target_id=str(target_id))
    admin = _current_admin_account(session)
    if admin:
        note.admin_account_id = admin.id
    return note
