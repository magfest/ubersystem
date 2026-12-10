"""What the Room Issues checks say, pinned against production data shapes
that used to produce false alarms or nothing at all."""

from datetime import date, datetime

import pytest

from uber.config import c
from uber.hotel.audit import collect_issues

from tests.hotel.factories import (make_application, make_assignment, make_attendee,
                                   make_hotel, make_inventory, make_partition,
                                   make_partition_block, make_room_type,
                                   set_night_quantity)

THU, FRI, SAT, SUN = date(2027, 1, 7), date(2027, 1, 8), date(2027, 1, 9), date(2027, 1, 10)


@pytest.fixture(autouse=True)
def event_window(monkeypatch, no_cherrypy_session):
    monkeypatch.setattr(c, 'HOTEL_LOTTERY_CHECKIN_START', c.EVENT_TIMEZONE.localize(datetime(2027, 1, 5)))
    monkeypatch.setattr(c, 'HOTEL_LOTTERY_CHECKOUT_END', c.EVENT_TIMEZONE.localize(datetime(2027, 1, 11)))


def _kinds(issues, kind, **where):
    found = [i for i in issues if i['kind'] == kind]
    for key, value in where.items():
        found = [i for i in found if i.get(key) is not None and i[key].id == value.id]
    return found


def test_zero_quantity_reads_the_nightly_quantities(session):
    hotel = make_hotel(session)
    nightly = make_inventory(session, hotel, quantity=0)
    set_night_quantity(session, nightly, FRI, 5)
    empty = make_inventory(session, hotel, quantity=0)

    _, inv_issues = collect_issues(session)
    assert not _kinds(inv_issues, 'zero_quantity', inventory=nightly)
    assert _kinds(inv_issues, 'zero_quantity', inventory=empty)


def test_partition_overallocation_is_judged_night_by_night(session):
    hotel = make_hotel(session)
    inv = make_inventory(session, hotel, quantity=10)
    set_night_quantity(session, inv, THU, 2)
    set_night_quantity(session, inv, date(2027, 1, 5), 0)  # closed: nothing to over-allocate
    make_partition_block(session, make_partition(session), inv, quantity=3)
    make_partition_block(session, make_partition(session), inv, quantity=3)

    _, inv_issues = collect_issues(session)
    issue, = _kinds(inv_issues, 'partition_overallocated', inventory=inv)
    assert [night for night, _, _ in issue['extra']['short_nights']] == [THU]
    assert issue['extra']['inventory_quantity'] == 2
    assert str(THU) in issue['label']


def test_oversubscription_leads_with_the_worst_night(session):
    hotel = make_hotel(session)
    inv = make_inventory(session, hotel, quantity=1)
    set_night_quantity(session, inv, SAT, 0)
    for _ in range(2):
        make_assignment(session, make_attendee(session), inv, check_in=THU, check_out=SUN)

    _, inv_issues = collect_issues(session)
    issue, = _kinds(inv_issues, 'oversubscribed_inventory', inventory=inv)
    assert issue['extra']['bad_nights'][0] == (SAT, 2, 0)
    assert f'Worst: {SAT}' in issue['label']


def test_partition_oversubscription_respects_a_short_night(session):
    hotel = make_hotel(session)
    inv = make_inventory(session, hotel, quantity=10)
    set_night_quantity(session, inv, THU, 1)
    partition = make_partition(session)
    make_partition_block(session, partition, inv, quantity=5)
    for _ in range(2):
        make_assignment(session, make_attendee(session), inv, check_in=THU, check_out=FRI,
                        partition_id=partition.id)

    _, inv_issues = collect_issues(session)
    issue, = [i for i in _kinds(inv_issues, 'oversubscribed_partition', inventory=inv)]
    assert issue['extra']['bad_nights'] == [(THU, 2, 1)]


def _suite_setup(session, connector_active=True, connector_quantity=1):
    hotel = make_hotel(session)
    suite_type = make_room_type(session, is_suite=True)
    connector_type = make_room_type(session, connects_to_type_id=suite_type.id, connector_quantity=1)
    suite = make_inventory(session, hotel, suite_type, quantity=1, is_suite=True)
    connector = make_inventory(session, hotel, connector_type, quantity=connector_quantity,
                               active=connector_active)
    return suite, connector, connector_type


def test_connector_inventory_counts_nightly_and_deactivated_blocks(session):
    suite, connector, connector_type = _suite_setup(session, connector_quantity=0)
    set_night_quantity(session, connector, FRI, 1)
    _, inv_issues = collect_issues(session)
    assert not _kinds(inv_issues, 'insufficient_connectors', room_type=connector_type)

    # Deactivated after its room was awarded.
    suite, connector, connector_type = _suite_setup(session, connector_active=False)
    booker = make_attendee(session)
    parent = make_assignment(session, booker, suite, check_in=THU, check_out=SUN)
    make_assignment(session, booker, connector, check_in=THU, check_out=SUN,
                    parent_assignment_id=parent.id, assignment_reason=c.SUITE_CONNECTOR)
    _, inv_issues = collect_issues(session)
    assert not _kinds(inv_issues, 'insufficient_connectors', room_type=connector_type)

    suite, connector, connector_type = _suite_setup(session, connector_quantity=0)
    _, inv_issues = collect_issues(session)
    assert len(_kinds(inv_issues, 'insufficient_connectors', room_type=connector_type)) == 1
    assert not [i for i in inv_issues if i['kind'] == 'insufficient_connectors_at_hotel']


def test_a_connector_booked_separately_is_only_a_warning(session):
    suite, connector, _ = _suite_setup(session, connector_quantity=2)
    booker = make_attendee(session)
    parent = make_assignment(session, booker, suite, check_in=THU, check_out=SUN)
    room_issues, _ = collect_issues(session)
    assert [i['severity'] for i in _kinds(room_issues, 'childless_parent', assignment=parent)] == ['error']

    make_assignment(session, booker, connector, check_in=THU, check_out=SUN)
    room_issues, _ = collect_issues(session)
    issue, = _kinds(room_issues, 'childless_parent', assignment=parent)
    assert issue['severity'] == 'warning'
    assert 'separate room' in issue['label']


def test_double_booking_skips_department_rooms_and_suites(session):
    hotel = make_hotel(session)
    inv = make_inventory(session, hotel, quantity=10)
    head = make_attendee(session)
    rooms = [make_assignment(session, head, inv, check_in=THU, check_out=SUN,
                             assignment_reason=c.PARTITION_GRANT) for _ in range(3)]
    room_issues, _ = collect_issues(session)
    assert not [i for room in rooms for i in _kinds(room_issues, 'double_booked', assignment=room)]

    # Two connectors of one suite carry the same people by design.
    suite, connector, _ = _suite_setup(session, connector_quantity=2)
    booker = make_attendee(session)
    parent = make_assignment(session, booker, suite, check_in=THU, check_out=SUN,
                             assignment_reason=c.LOTTERY_AWARD)
    kids = [make_assignment(session, booker, connector, check_in=THU, check_out=SUN,
                            parent_assignment_id=parent.id, assignment_reason=c.SUITE_CONNECTOR)
            for _ in range(2)]
    room_issues, _ = collect_issues(session)
    assert not [i for room in [parent] + kids for i in _kinds(room_issues, 'double_booked', assignment=room)]

    # A lottery room on top of a department room is worth a look.
    winner = make_attendee(session)
    award = make_assignment(session, winner, inv, check_in=THU, check_out=SUN,
                            assignment_reason=c.LOTTERY_AWARD)
    make_assignment(session, winner, inv, check_in=FRI, check_out=SUN,
                    assignment_reason=c.PARTITION_GRANT)
    room_issues, _ = collect_issues(session)
    assert len(_kinds(room_issues, 'double_booked', assignment=award)) == 1


def test_invalid_badges_on_live_rooms(session):
    hotel = make_hotel(session)
    inv = make_inventory(session, hotel)
    refunded = make_attendee(session, badge_status=c.REFUNDED_STATUS)
    as_booker = make_assignment(session, refunded, inv, check_in=THU, check_out=SUN)
    host = make_attendee(session)
    as_roommate = make_assignment(session, host, inv, check_in=THU, check_out=SUN)
    as_roommate.occupants.append(make_attendee(session, badge_status=c.DEFERRED_STATUS))
    fine = make_assignment(session, make_attendee(session), inv, check_in=THU, check_out=SUN)
    session.flush()

    room_issues, _ = collect_issues(session)
    assert [i['severity'] for i in _kinds(room_issues, 'invalid_badge', assignment=as_booker)] == ['error']
    assert [i['severity'] for i in _kinds(room_issues, 'invalid_badge', assignment=as_roommate)] == ['warning']
    assert not _kinds(room_issues, 'invalid_badge', assignment=fine)


def test_card_needed_with_no_deadline(session):
    hotel = make_hotel(session)
    inv = make_inventory(session, hotel)
    stuck = make_assignment(session, make_attendee(session), inv, check_in=THU, check_out=SUN)
    dated = make_assignment(session, make_attendee(session), inv, check_in=THU, check_out=SUN,
                            deposit_cutoff_date=date(2026, 12, 20))
    billed = make_assignment(session, make_attendee(session), inv, check_in=THU, check_out=SUN,
                             payment_type='masterbill')

    room_issues, _ = collect_issues(session)
    assert _kinds(room_issues, 'card_no_deadline', assignment=stuck)
    assert not _kinds(room_issues, 'card_no_deadline', assignment=dated)
    assert not _kinds(room_issues, 'card_no_deadline', assignment=billed)


def test_stay_over_a_closed_night(session):
    hotel = make_hotel(session)
    inv = make_inventory(session, hotel)
    set_night_quantity(session, inv, THU, 0)
    early = make_assignment(session, make_attendee(session), inv, check_in=THU, check_out=SUN)
    late = make_assignment(session, make_attendee(session), inv, check_in=FRI, check_out=SUN)

    room_issues, _ = collect_issues(session)
    issue, = _kinds(room_issues, 'closed_night', assignment=early)
    assert str(THU) in issue['label'] and str(FRI) not in issue['label']
    assert not _kinds(room_issues, 'closed_night', assignment=late)


def test_cancelled_room_the_hotel_still_holds(session):
    hotel = make_hotel(session)
    inv = make_inventory(session, hotel)
    held = make_assignment(session, make_attendee(session), inv, status=c.CANCELLED,
                           check_in=THU, check_out=SUN, hotel_confirmation_number='H123')
    released = make_assignment(session, make_attendee(session), inv, status=c.CANCELLED,
                               check_in=THU, check_out=SUN, hotel_confirmation_number='H124',
                               cancellation_confirmation_number='X1')
    never_sent = make_assignment(session, make_attendee(session), inv, status=c.CANCELLED,
                                 check_in=THU, check_out=SUN)

    room_issues, _ = collect_issues(session)
    assert _kinds(room_issues, 'cancel_unconfirmed', assignment=held)
    assert not _kinds(room_issues, 'cancel_unconfirmed', assignment=released)
    assert not _kinds(room_issues, 'cancel_unconfirmed', assignment=never_sent)


def test_group_member_who_joined_after_the_award(session):
    hotel = make_hotel(session)
    inv = make_inventory(session, hotel)
    leader = make_attendee(session)
    leader_app = make_application(session, leader, status=c.AWARDED, room_group_name='Late Joiners')
    room = make_assignment(session, leader, inv, check_in=THU, check_out=SUN,
                           lottery_application_id=leader_app.id, assignment_reason=c.LOTTERY_AWARD)
    roomed, missing = make_attendee(session), make_attendee(session)
    make_application(session, roomed, parent_application_id=leader_app.id)
    late = make_application(session, missing, parent_application_id=leader_app.id)
    room.occupants.append(roomed)
    session.flush()

    room_issues, _ = collect_issues(session)
    issue, = _kinds(room_issues, 'member_not_roomed', assignment=room)
    assert issue['extra']['member_application'].id == late.id
    assert missing.full_name in issue['label']


def test_under_capacity_is_listed_only_when_asked_for(session):
    import inspect
    from uber.site_sections import hotel_lottery_admin

    hotel = make_hotel(session)
    inv = make_inventory(session, hotel, capacity=4, min_capacity=2)
    room = make_assignment(session, make_attendee(session), inv, check_in=THU, check_out=SUN)
    page = inspect.unwrap(hotel_lottery_admin.Root.room_issues)

    def listed(**params):
        result = page(hotel_lottery_admin.Root(), session, **params)
        return [i['kind'] for g in result['groups'] if g['assignment'] is not None
                and g['assignment'].id == room.id for i in g['issues']], result

    kinds, result = listed()
    assert 'under_capacity' not in kinds
    assert dict(result['quiet_counts']).get('under_capacity', 0) >= 1
    assert 'under_capacity' in dict(result['kind_options'])

    kinds, result = listed(kind='under_capacity')
    assert 'under_capacity' in kinds
    assert not result['quiet_counts']
