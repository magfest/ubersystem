from collections import defaultdict
from datetime import datetime, timedelta
from itertools import chain

import stripe
import time
import logging
import pytz
import math
from celery.schedules import crontab
from sqlalchemy import and_, not_, or_, insert, update, bindparam
from sqlalchemy.orm import joinedload, raiseload, subqueryload
from sqlalchemy.orm.exc import NoResultFound

from uber.auth import OIDC
from uber.email import EmailService
from uber.config import c
from uber.custom_tags import readable_join
from uber.decorators import render
from uber.models import (ApiJob, Attendee, AttendeeAccount, BadgeInfo, BadgePickupGroup, BadgeWaitlistSignup, Email,
                         ReceiptInfo, ReceiptItem, ReceiptTransaction, Session, TerminalSettlement)
from uber.tasks import celery
from uber.utils import localized_now, TaskUtils, normalize_email, groupify
from uber.payments import ReceiptManager, TransactionRequest

log = logging.getLogger(__name__)


if c.AUTHORIZENET_LOGIN_ID:
    from authorizenet import apicontractsv1, apicontrollers


__all__ = ['check_duplicate_registrations', 'check_placeholder_registrations', 'check_pending_badges', 'create_sso_accounts',
           'check_unassigned_volunteers', 'check_near_cap', 'check_missed_stripe_payments', 'process_api_queue',
           'set_waitlist_positions', 'update_badge_waitlist', 'nonpending_badges_available', 'process_badge_waitlist', 'refund_badge_from_waitlist',
           'process_terminal_sale', 'send_receipt_email', 'create_badge_nums', 'create_badge_pickup_groups', 'update_receipt']


@celery.schedule(timedelta(days=1))
def create_badge_nums():
    """
    Takes the configuration for badge ranges and creates BadgeInfo objects
    that can be assigned to attendees as needed. This allows us to rely on
    database-level locking to prevent badge number collisions.

    We take only the smallest and largest number from all badge ranges, ignoring
    any potential gaps -- this allows us to much more easily handle potential config
    changes by checking the min and max badge numbers that already exist.
    """

    if not c.NUMBERED_BADGES:
        return
    
    starts_ends = list(zip(*c.BADGE_RANGES.values()))
    first_badge_num = min(starts_ends[0])
    last_badge_num = max(starts_ends[1])

    with Session() as session:
        any_badge = session.query(BadgeInfo).first()
        if not any_badge:
            new_badge_list = [{"ident": x} for x in range(first_badge_num, last_badge_num + 1)]
        else:
            new_badge_list = []
            first_badge = session.query(BadgeInfo).filter(BadgeInfo.ident == first_badge_num).first()
            last_badge = session.query(BadgeInfo).filter(BadgeInfo.ident == last_badge_num).first()
            if not first_badge:
                min_badge_num = session.query(BadgeInfo.ident).order_by(BadgeInfo.ident).limit(1).first()
                new_badge_list.extend([{"ident": x} for x in range(first_badge_num, min_badge_num[0])])
            if not last_badge:
                max_badge_num = session.query(BadgeInfo.ident).order_by(BadgeInfo.ident.desc()).limit(1).first()
                new_badge_list.extend([{"ident": x} for x in range(max_badge_num[0] + 1, last_badge_num + 1)])
        session.execute(insert(BadgeInfo), new_badge_list)
        session.commit()


@celery.task
def update_receipt(attendee_id, params, session=None):
    session = session or Session()
    attendee = session.get(Attendee, attendee_id)
    receipt = session.get_receipt_by_model(attendee)
    if receipt:
        ReceiptManager.auto_update_receipt(session, attendee, receipt, params)
        session.commit()


@celery.schedule(crontab(minute=0, hour='*/6'))
def check_duplicate_registrations():
    """
    This function looks through registered attendees for attendees with the
    same names and email addresses. It first deletes any unpaid duplicates,
    then sets paid duplicates from "Completed" to "New" and sends an email to
    the registration email address. This allows us to see new duplicate
    attendees without repetitive emails.
    """
    if c.PRE_CON and (c.DEV_BOX or c.SEND_EMAILS) and c.REPORTS_EMAIL:
        subject = c.EVENT_NAME + ' Duplicates Report for ' + localized_now().strftime('%Y-%m-%d')
        with Session() as session:
            if session.no_email(subject):
                grouped = defaultdict(list)
                for a in session.query(Attendee).filter(Attendee.first_name != '') \
                        .filter(Attendee.badge_status == c.COMPLETED_STATUS).options(joinedload(Attendee.group)) \
                        .order_by(Attendee.registered):
                    if not a.group or (not a.group.is_dealer or a.group.status not in [c.WAITLISTED, c.UNAPPROVED]):
                        attendee_dict = a.to_dict(Attendee.to_dict_default_attrs + ['badge_type_label', 'paid_label'])
                        attendee_dict['group'] = a.group.to_dict(['id', 'name', 'amount_unpaid']) if a.group else {}
                        grouped[a.full_name, a.email.lower()].append(attendee_dict)

                dupes = {k: v for k, v in grouped.items() if len(v) > 1}

                for who, attendees in dupes.items():
                    paid = [a for a in attendees if a['paid'] == c.HAS_PAID]
                    unpaid = [a for a in attendees if a['paid'] == c.NOT_PAID]
                    if len(paid) == 1 and len(attendees) == 1 + len(unpaid):
                        for a in unpaid:
                            session.delete(a)
                        del dupes[who]

                if dupes and session.no_email(subject):
                    EmailService.queue_email(session, 'daily_duplicates_report', to=c.REGDESK_EMAIL,
                                             subject=subject, data={'dupes': sorted(dupes.items())})


@celery.schedule(crontab(minute=0, hour='*/6'))
def check_placeholder_registrations():
    if c.PRE_CON and (c.DEV_BOX or c.SEND_EMAILS) and c.REPORTS_EMAIL:
        emails = [[
            'Panelist',
            c.PANELS_EMAIL,
            (or_(Attendee.badge_type == c.GUEST_BADGE, Attendee.ribbon.contains(c.PANELIST_RIBBON)),
            Attendee.is_valid == True)  # noqa: E712
        ], [
            'Attendee',
            c.REGDESK_EMAIL,
            (not_(or_(
                Attendee.staffing == True,  # noqa: E712
                Attendee.badge_type == c.GUEST_BADGE,
                Attendee.ribbon.contains(c.PANELIST_RIBBON))),
            Attendee.is_valid == True)  # noqa: E712
        ]]

        if c.STAFF_EMAIL == c.VOLUNTEER_EMAIL:
            emails.append([
                'Staff/Volunteers',
                c.STAFF_EMAIL,
                (Attendee.staffing == True, Attendee.is_valid == True)  # noqa: E712
            ])
        else:
            emails.append([
                'Staff',
                c.STAFF_EMAIL,
                (Attendee.badge_type.in_([c.STAFF_BADGE, c.CONTRACTOR_BADGE]), Attendee.is_valid == True)  # noqa: E712
            ])
            emails.append([
                'Volunteers',
                c.VOLUNTEER_EMAIL,
                (Attendee.ribbon.contains(c.VOLUNTEER_RIBBON), Attendee.is_valid == True)  # noqa: E712
            ])

        with Session() as session:
            for badge_type, to, per_email_filter in emails:
                weeks_until = (c.EPOCH - localized_now()).days // 7
                subject = '{} {} Placeholder Badge Report ({} weeks to go)'.format(
                    c.EVENT_NAME, badge_type, weeks_until)

                if session.no_email(subject):
                    placeholders = (session.query(Attendee)
                                           .filter(Attendee.placeholder == True,  # noqa: E712
                                                   Attendee.registered < localized_now() - timedelta(days=3),
                                                   Attendee.badge_status.in_([c.NEW_STATUS, c.COMPLETED_STATUS]),
                                                   *per_email_filter)
                                           .options(joinedload(Attendee.group))
                                           .order_by(Attendee.registered, Attendee.full_name).all())
                    if placeholders:
                        EmailService.queue_email(session, 'daily_placeholder_report', to=to,
                                                 subject=subject, data={'placeholders': placeholders},
                                                 replace_unsent=True)


@celery.schedule(crontab(minute=0, hour='*/6'))
def check_pending_badges():
    if c.PRE_CON and (c.DEV_BOX or c.SEND_EMAILS) and c.REPORTS_EMAIL:
        subject = c.EVENT_NAME + ' Pending Badges Report for ' + localized_now().strftime('%Y-%m-%d')
        with Session() as session:
            pending = session.query(Attendee).filter(Attendee.badge_status == c.PENDING_STATUS,
                                                     Attendee.paid != c.PENDING).all()
            if pending and session.no_email(subject):
                EmailService.queue_email(session, 'daily_pending_report', to=c.REPORTS_CC_EMAIL,
                                         subject=subject, data={'pending': pending})


@celery.schedule(crontab(minute=0, hour='*/6'))
def check_unassigned_volunteers():
    if c.PRE_CON and (c.DEV_BOX or c.SEND_EMAILS) and c.REPORTS_EMAIL:
        with Session() as session:
            unassigned = session.query(Attendee).filter(
                Attendee.is_valid == True,  # noqa: E712
                Attendee.staffing == True,  # noqa: E712
                Attendee.is_unassigned == False,  # noqa: E712
                not_(Attendee.dept_memberships.any())).order_by(Attendee.full_name) # noqa: E712
            unassigned_dict = [attendee.to_dict(Attendee.to_dict_default_attrs + ['full_name', 'badge', 'group']) for attendee in unassigned]
            subject = c.EVENT_NAME + ' Unassigned Volunteer Report for ' + localized_now().strftime('%Y-%m-%d')
            if unassigned and session.no_email(subject):
                EmailService.queue_email(session, 'daily_unassigned_report', to=c.VOLUNTEER_EMAIL,
                                         subject=subject, data={'unassigned': unassigned_dict})


@celery.schedule(timedelta(minutes=5))
def check_near_cap():
    if c.REPORTS_EMAIL:
        actual_badges_left = c.ATTENDEE_BADGE_STOCK - c.ATTENDEE_BADGE_COUNT
        for badges_left in [int(num) for num in c.BADGES_LEFT_ALERTS]:
            subject = "BADGES SOLD ALERT: {} BADGES LEFT!".format(badges_left)
            with Session() as session:
                if not session.query(Email).filter_by(subject=subject).first() and actual_badges_left <= badges_left:
                    EmailService.queue_email(session, 'badges_sold_alert', to=[c.REGDESK_EMAIL, c.ADMIN_EMAIL],
                                             subject=subject, data={'badges_left': actual_badges_left})


@celery.schedule(timedelta(days=1))
def invalidate_at_door_badges():
    if not c.POST_CON:
        return

    with Session() as session:
        pending_badges = session.query(Attendee).filter(Attendee.paid == c.PENDING,
                                                        Attendee.badge_status == c.NEW_STATUS)
        for badge in pending_badges:
            badge.badge_status = c.INVALID_STATUS
            session.add(badge)

        session.commit()


@celery.schedule(timedelta(days=1))
def invalidate_dealer_badges():
    if not c.DEALER_BADGE_DEADLINE or not c.AFTER_DEALER_BADGE_DEADLINE:
        return

    with Session() as session:
        pending_badges = session.query(Attendee).filter(Attendee.admin_notes.contains('Converted badge'),
                                                        Attendee.placeholder,
                                                        Attendee.paid == c.NOT_PAID,
                                                        Attendee.badge_status != c.INVALID_STATUS)
        for badge in pending_badges:
            badge.badge_status = c.INVALID_STATUS
            session.add(badge)

        session.commit()


@celery.task
def create_sso_accounts(id_list):
    if not c.LOCAL_ACCOUNTS_DISABLED:
        return
    
    with Session() as session:
        accountless_attendees = session.query(Attendee).filter(Attendee.id.in_(id_list),
                                                               Attendee.email != '',
                                                               Attendee.managers == None)
        for attendee in accountless_attendees:
            new_account = session.create_attendee_account(attendee.email)
            session.add(new_account)
            session.add_attendee_to_account(attendee, new_account)
            if attendee.group and attendee.id == attendee.group.leader_id:
                for group_member in attendee.group.attendees:
                    if not group_member.is_unassigned and group_member != attendee:
                        session.add_attendee_to_account(group_member, new_account)
            session.commit()
            OIDC.send_claim_token(session, new_account)
        session.commit()


@celery.schedule(timedelta(days=1))
def email_pending_attendees():
    if c.REMAINING_BADGES < int(c.BADGES_LEFT_ALERTS[0]) or not c.PRE_CON:
        return

    already_emailed_accounts = []

    with Session() as session:
        four_days_old = datetime.now(pytz.UTC) - timedelta(hours=96)
        pending_badges = session.query(Attendee).filter(
            Attendee.paid == c.PENDING,
            Attendee.badge_status == c.PENDING_STATUS,
            Attendee.transfer_code == '',
            Attendee.registered < datetime.now(pytz.UTC) - timedelta(hours=24)).order_by(Attendee.registered)
        for badge in pending_badges:
            # Update `compare_date` to prevent early deletion of badges registered before a certain date
            # Implemented for MFF 2023 but let's be honest, we'll probably need it again
            compare_date = max(badge.registered, datetime(2023, 9, 25, tzinfo=pytz.UTC))
            if compare_date < four_days_old:
                badge.badge_status = c.INVALID_STATUS
                session.commit()
            else:
                if c.ATTENDEE_ACCOUNTS_ENABLED:
                    email_to = badge.managers[0].email
                    if email_to in already_emailed_accounts:
                        continue
                else:
                    email_to = badge.email

                email_ident = 'pending_badge_' + badge.id
                already_emailed = session.query(Email.ident).filter(Email.ident == email_ident).first()

                if already_emailed:
                    if c.ATTENDEE_ACCOUNTS_ENABLED:
                        already_emailed_accounts.append(email_to)
                    continue

                EmailService.queue_email(session, 'incomplete_reg_notification', badge,
                                         data={'account': badge.managers[0] if badge.managers else None, 'compare_date': compare_date},
                                         limit_one=True)

                if c.ATTENDEE_ACCOUNTS_ENABLED:
                    already_emailed_accounts.append(email_to)


if c.BADGE_WAITLIST_ENABLED:
    @celery.task
    def set_waitlist_positions(session, badge_type):
        # When setting a waitlist position, we need to add a buffer based on c.WAITLIST_RESERVE_MINUTES
        # Otherwise, someone with a reserved time who has not submitted yet will end up
        # behind people with older signup times who have already submitted
        minimum_signup_time = datetime.now(pytz.UTC) - timedelta(minutes=c.WAITLIST_RESERVE_MINUTES + 2)

        positionless = session.query(BadgeWaitlistSignup.id).filter(
            BadgeWaitlistSignup.waitlist_type == badge_type,
            BadgeWaitlistSignup.waitlist_position == 0,
            BadgeWaitlistSignup.signup_time < minimum_signup_time).order_by(BadgeWaitlistSignup.signup_time, BadgeWaitlistSignup.signup_order)
        highest_queue_signup = session.query(BadgeWaitlistSignup.waitlist_position).filter(
            BadgeWaitlistSignup.waitlist_type == badge_type).order_by(
            BadgeWaitlistSignup.waitlist_position.desc()).limit(1).first()

        highest_queue_pos = highest_queue_signup[0] if highest_queue_signup else 0
    
        update_list = []
        for signup_id in positionless:
            highest_queue_pos += 1
            update_list.append({'id': signup_id[0], 'waitlist_position': highest_queue_pos})
        
        session.execute(update(BadgeWaitlistSignup), update_list)


    @celery.schedule(timedelta(minutes=5))
    def update_badge_waitlist():
        from uber.tasks import redis

        if c.AFTER_BADGE_WAITLIST_CLOSED:
            return

        # This is skipped if we're in the middle of processing the badge waitlist, as that also calls `set_waitlist_positions`
        task_in_progress = redis.check_task_progress('badge_waitlist_processing', 'process_badge_waitlist')
        if task_in_progress:
            return

        with Session() as session:
            for badge_type in c.WAITLIST_BADGE_TYPES:
                set_waitlist_positions(session, badge_type)
            session.commit()


    def nonpending_badges_available(session, badge_type_name):
        badge_type = getattr(c, badge_type_name.upper())
        badge_stock = getattr(c, badge_type_name.upper() + '_STOCK')

        # We only count pending offers without a refund pending badge attached
        # If counting pending badges you need to also exclude badges with `waitlist_refund_id` set
        pending_offer_count = session.query(BadgeWaitlistSignup).filter(
                            BadgeWaitlistSignup.refund_badge_id == None, BadgeWaitlistSignup.waitlist_type == badge_type,
                            BadgeWaitlistSignup.attendee_id == None, BadgeWaitlistSignup.offered_badge != None,
                            BadgeWaitlistSignup.status == c.PENDING).count()
        return badge_stock - c.get_stock_count(badge_type_name.upper(), badge_stock) - pending_offer_count


    @celery.schedule(crontab(hour=0, minute=30))
    def process_badge_waitlist():
        """
        Processes and offers badge to people on the badge waitlist according to our remaining
        badge stock and the number of people requesting a refund.
        
        We run this process as a single nightly task and use `check_task_progress` to ensure that
        no other processes -- including someone cancelling their refund request -- change the data
        while this task is running. New refund requests are not blocked and will be processed the next night.
        
        The timing of this task also gives everyone with pending offered badges a generous
        30-minute grace period from their purchase deadline (11:59pm in the event's timezone).
        This relies on the `timezone` setting under [celery] being set correctly, which should be default.

        For the badge waitlist, we consider pending refund badges (badge status `WAITLIST_REFUND_STATUS`)
        as ALWAYS available, even if the overall # of remaining badges for a badge type is over cap.
        So we match pending refund badges to waitlist signups first, then if we are under cap we offer
        additional badges. We don't fulfill pending refund requests outside of processing the waitlist;
        this is by design.
        """
        from uber.tasks import redis

        if c.AFTER_BADGE_WAITLIST_CLOSED:
            with Session() as session:
                refund_pending = session.query(Attendee).filter(Attendee.badge_status == c.WAITLIST_REFUND_STATUS)
                for badge in refund_pending:
                    badge.waitlist_refund = None
                    badge.badge_status = c.NEW_STATUS
                    session.add(badge)
            return
        
        task_in_progress = redis.check_task_progress('badge_waitlist_processing', 'process_badge_waitlist')
        if task_in_progress:
            log.warning("Skipping process_badge_waitlist because the badge_waitlist_processing lock is held.")
            return

        c.REDIS_STORE.hset(c.REDIS_PREFIX + 'badge_waitlist_processing', 'started_timestamp', datetime.now(pytz.UTC).timestamp())

        c.REDIS_STORE.expire(c.REDIS_PREFIX + 'badge_waitlist_processing', timedelta(hours=2))

        try:
            with Session() as session:
                # First, expire offered badges past their expiry date
                will_have_expired = datetime.now(pytz.UTC) - timedelta(hours=c.WAITLIST_OFFER_HOURS)
                pending_offers = session.query(BadgeWaitlistSignup).filter(
                    BadgeWaitlistSignup.attendee_id == None, BadgeWaitlistSignup.offered_badge != None,
                    BadgeWaitlistSignup.offered_badge < will_have_expired, BadgeWaitlistSignup.status == c.PENDING)
            
                for signup in pending_offers:
                    signup.status = c.EXPIRED
                    signup.refund_badge_id = None
                    session.add(signup)

                accounts_to_email = defaultdict(list)

                for badge_type_name in c.WAITLIST_BADGE_TYPE_NAMES:
                    # Update everyone's waitlist position one last time so we don't skip fulfilling anyone's entry
                    badge_type = getattr(c, badge_type_name.upper())
                    set_waitlist_positions(session, badge_type)

                    session.commit()
                    session.expire_all()

                    refund_pending = session.query(Attendee).filter(Attendee.waitlist_refund == None,
                                                                    Attendee.badge_status == c.WAITLIST_REFUND_STATUS,
                                                                    Attendee.badge_type == badge_type).all()
                    refund_pending_count = len(refund_pending)

                    available_badges = max(nonpending_badges_available(session, badge_type_name), 0) + refund_pending_count
                    if available_badges > 0:
                        next_on_waitlist = session.query(BadgeWaitlistSignup).filter(BadgeWaitlistSignup.waitlist_position != 0,
                                                                                     BadgeWaitlistSignup.waitlist_type == badge_type,
                                                                                     BadgeWaitlistSignup.offered_badge == None,
                                                                                     BadgeWaitlistSignup.status == c.PENDING)
                        if badge_type == c.CHILD_BADGE:
                            next_on_waitlist = next_on_waitlist.join(BadgeWaitlistSignup.attendee_account).filter(
                                or_(BadgeWaitlistSignup.offer_without_adult,
                                    or_(AttendeeAccount.attendees.any(and_(Attendee.has_or_will_have_badge, Attendee.badge_type != c.CHILD_BADGE)),
                                        AttendeeAccount.waitlist_signups.any(and_(BadgeWaitlistSignup.offered_badge != None,
                                                                                  BadgeWaitlistSignup.status == c.PENDING,
                                                                                  BadgeWaitlistSignup.waitlist_type != c.CHILD_BADGE)))))
                        next_on_waitlist = next_on_waitlist.options(joinedload(BadgeWaitlistSignup.attendee_account)).order_by(
                            BadgeWaitlistSignup.waitlist_position).limit(available_badges)

                        for index, next_badge in enumerate(next_on_waitlist):
                            next_badge.offered_badge = datetime.now(pytz.UTC)
                            session.add(next_badge)
                            accounts_to_email[next_badge.attendee_account].append(next_badge.id)
                            if index < refund_pending_count:
                                next_badge.refund_badge = refund_pending[index]

                        session.commit()

                for account, signups_ids in accounts_to_email.items():
                    signups_count = len(signups_ids)
                    custom_subject = f'You Have {signups_count} {c.EVENT_NAME} Waitlist Badges Available!' if signups_count > 1 else ''
                    EmailService.queue_email(session, 'badge_waitlist_offer', account, subject=custom_subject,
                                                data={'signups_ids': signups_ids})
                session.commit()
            log.info(f"Badge waitlist processed: offered {sum(len(ids) for ids in accounts_to_email.values())} badges.")
        finally:
            c.REDIS_STORE.delete(c.REDIS_PREFIX + 'badge_waitlist_processing')


    @celery.task
    def refund_badge_from_waitlist(attendee_id):
        from uber.site_sections.hotel_lottery import _disband_room_group, _clear_application

        with Session() as session:
            attendee = session.get(Attendee, attendee_id)
            if not attendee:
                log.error(f"Tried to refund {attendee_id} via a waitlist signup but could not find anyone with that ID.")
                return
            elif not attendee.badge_status == c.WAITLIST_REFUND_STATUS:
                log.error(f"Tried to refund {attendee_id} via a waitlist signup but they were not marked as pending a refund.")
                return

            if attendee.amount_paid:
                receipt = session.get_receipt_by_model(attendee)
                refund_total, error = receipt.process_full_refund(
                    session, attendee, who='non-admin',
                    exclude_fees=c.EXCLUDE_FEES_FROM_REFUNDS and not c.AUTHORIZENET_LOGIN_ID)
                if error:
                    log.error(f"Error processing pending refund for badge {attendee.id} "
                              f"after refunding {refund_total} cents: {error}")
                    session.commit()
                    return
                receipt.closed = datetime.now()
                session.add(receipt)

                if attendee.paid == c.HAS_PAID:
                    attendee.paid = c.REFUNDED

                EmailService.queue_email(session, 'waitlist_refund_processed', attendee,
                                         data={'refund_total': (refund_total / 100)})

            attendee.badge_status = c.REFUNDED_STATUS
            session.add(attendee)

            if attendee.group and attendee.group.is_valid:
                badge_type = c.ATTENDEE_BADGE if attendee.badge_type in c.BADGE_TYPE_PRICES and attendee.group.cost else attendee.badge_type
                session.assign_badges(
                    attendee.group,
                    attendee.group.badges + 1,
                    new_badge_type=badge_type,
                    new_ribbon_type=attendee.ribbon,
                    registered=attendee.registered,
                    paid=attendee.paid)

                attendee.group.attendees.remove(attendee)

            for assignment in attendee.room_assignments:
                session.delete(assignment)

            if attendee.lottery_application:
                was_room_group = attendee.lottery_application.room_group_name
                if was_room_group:
                    _disband_room_group(session, attendee.lottery_application)
        
                _clear_application(attendee.lottery_application)

            for shift in attendee.shifts:
                session.delete(shift)
            session.commit()


@celery.task
def send_receipt_email(receipt_id):
    with Session() as session:
        receipt = session.get(ReceiptInfo, receipt_id)
        if not receipt:
            log.error(f"Could not send receipt {receipt_id} to model {receipt.fk_email_model} {receipt.fk_email_id}: "
                      "receipt info not found!")
            return

        if not receipt.receipt_txns:
            log.error(f"Could not send receipt {receipt_id} to model {receipt.fk_email_model} {receipt.fk_email_id}: "
                      "receipt transactions not found!")
            return

        model = Session.resolve_model(receipt.fk_email_model)
        email_to = session.get(model, receipt.fk_email_id)
        if not email_to:
            log.error(f"Could not send receipt {receipt_id} to model {receipt.fk_email_model} "
                      f"{receipt.fk_email_id}: model not found!")
            return

        to = getattr(email_to, 'email', getattr(email_to, 'email_address', ''))

        EmailService.queue_email(session, 'receipt_info', to=to, subject=f'Your {c.EVENT_NAME_AND_YEAR} receipt [#{receipt.reference_id}]',
                                 data={'receiptinfo': receipt.to_dict(ReceiptInfo.to_dict_default_attrs + ['receipt_txns'])})


@celery.task
def close_out_terminals(workstation_and_terminal_ids, who):
    from uber.payments import SpinTerminalRequest

    request_timestamp = datetime.now().timestamp()

    with Session() as session:
        for workstation_num, terminal_id in workstation_and_terminal_ids:
            settlement = TerminalSettlement(
                batch_timestamp=request_timestamp,
                batch_who=who,
                workstation_num=workstation_num,
                terminal_id=terminal_id,
            )
            session.add(settlement)
            session.commit()

            settle_request = SpinTerminalRequest(session, terminal_id)
            settle_response = settle_request.close_out_terminal()
            if settle_response:
                settle_response_json = settle_response.json()
                settlement.response = settle_response_json
                if not settle_request.api_response_successful(settle_response_json):
                    settlement.error = settle_request.error_message_from_response(settle_response_json)
            else:
                settlement.error = "No response!"
            session.add(settlement)
            session.commit()


@celery.task
def process_terminal_sale(workstation_num, terminal_id, model_id=None, pickup_group_id=None, **kwargs):
    from uber.payments import SpinTerminalRequest
    from uber.models import TxnRequestTracking, AdminAccount, ArtShowApplication, Group

    message = ''
    c.REDIS_STORE.hset(c.REDIS_PREFIX + 'spin_terminal_txns:' + terminal_id, 'last_request_timestamp',
                       datetime.now().timestamp())

    with Session() as session:
        txn_tracker = TxnRequestTracking(workstation_num=workstation_num, terminal_id=terminal_id,
                                         fk_id=pickup_group_id or model_id,
                                         who=AdminAccount.admin_name())
        session.add(txn_tracker)
        session.commit()

        c.REDIS_STORE.hset(c.REDIS_PREFIX + 'spin_terminal_txns:' + terminal_id, 'tracking_id', txn_tracker.id)
        intent_id = SpinTerminalRequest.intent_id_from_txn_tracker(txn_tracker)

        if pickup_group_id:
            try:
                pickup_group = session.get(BadgePickupGroup, pickup_group_id)
            except NoResultFound:
                txn_tracker.internal_error = f"Badge pickup group {pickup_group_id} not found!"
                session.commit()
                return

            txn_total = 0
            attendee_names_list = []
            receipts = []
            account_email = ''
            try:
                for attendee in pickup_group.pending_paid_attendees:
                    if attendee.managers and not account_email:
                        account_email = attendee.primary_account_email
                    receipt = session.get_receipt_by_model(attendee)
                    if receipt:
                        incomplete_txn = receipt.get_last_incomplete_txn()
                        if incomplete_txn:
                            incomplete_txn.cancelled = datetime.now()
                            session.add(incomplete_txn)
                    else:
                        receipt = session.get_receipt_by_model(attendee, create_if_none="DEFAULT")
                        session.add(receipt)

                    if receipt.current_amount_owed:
                        receipts.append(receipt)
                        txn_total += receipt.current_amount_owed
                        attendee_names_list.append(attendee.full_name +
                                                   (f" ({attendee.badge_printed_name})"
                                                    if attendee.badge_printed_name else ""))
            except Exception as e:
                txn_tracker.internal_error = f"Exception while building at-door group payment: {str(e)}"
                session.commit()
                return

            # Pickup groups get a custom payment description defined here, so get rid of whatever was passed in
            kwargs.pop("description", None)

            payment_request = SpinTerminalRequest(session, terminal_id=terminal_id,
                                                  receipt_email=account_email,
                                                  description="At-door registration for "
                                                  f"{readable_join(attendee_names_list)}",
                                                  amount=txn_total,
                                                  tracker=txn_tracker,
                                                  **kwargs)
            message = payment_request.create_payment_intent(intent_id)
            if message:
                txn_tracker.internal_error = message
                session.commit()
                return
            for receipt in receipts:
                receipt_manager = ReceiptManager(receipt)
                error = receipt_manager.create_payment_transaction(payment_request.description,
                                                                   payment_request.intent,
                                                                   receipt.current_amount_owed,
                                                                   method=c.SQUARE)
                if error:
                    session.rollback()
                    txn_tracker.internal_error = error
                    session.commit()
                    return
                session.add_all(receipt_manager.items_to_add)
        elif model_id:
            model = session.get(Attendee, model_id) or session.get(Group, model_id) or session.get(ArtShowApplication, model_id)
            if not model:
                txn_tracker.internal_error = f"Could not find model {model_id}!"
                session.commit()
                return
            receipt = session.get_receipt_by_model(model, create_if_none="DEFAULT")
            payment_request = SpinTerminalRequest(session, terminal_id=terminal_id,
                                                  receipt=receipt,
                                                  tracker=txn_tracker,
                                                  **kwargs)
            message = payment_request.prepare_payment(intent_id=intent_id, payment_method=c.SQUARE)
            if message:
                txn_tracker.internal_error = message
                session.commit()
                return
        c.REDIS_STORE.hset(c.REDIS_PREFIX + 'spin_terminal_txns:' + terminal_id, 'intent_id', payment_request.intent.id)

        # Saved before the sale goes out so a lost response can be reconciled by check_terminal_payment
        session.add_all(payment_request.get_receipt_items_to_add())
        session.commit()

        response = payment_request.send_sale_txn()

        if response:
            payment_request.process_sale_response(session, response)
        else:
            error = payment_request.error_message or 'Terminal request timed out or was interrupted'
            c.REDIS_STORE.hset(c.REDIS_PREFIX + 'spin_terminal_txns:' + terminal_id,
                               'last_error', error)
            txn_tracker.internal_error = error


@celery.schedule(timedelta(minutes=30))
def check_missed_stripe_payments():
    if c.AUTHORIZENET_LOGIN_ID:
        return

    pending_ids = []
    paid_ids = []
    with Session() as session:
        pending_payments = session.query(ReceiptTransaction).filter(ReceiptTransaction.intent_id != '',
                                                                    ReceiptTransaction.charge_id == '')
        for payment in pending_payments:
            pending_ids.append(payment.intent_id)

        events = stripe.Event.list(type='payment_intent.succeeded', created={
            # Check for events created in the last hour.
            'gte': int(time.time() - 60 * 60),
        })

        for event in events.auto_paging_iter():
            payment_intent = event.data.object
            if payment_intent.id in pending_ids:
                paid_ids.append(payment_intent.id)
                ReceiptManager.mark_paid_from_stripe_intent(session, payment_intent)
    return paid_ids


@celery.schedule(timedelta(hours=3))
def check_authnet_held_txns():
    if not c.AUTHORIZENET_LOGIN_ID:
        return

    held_ids = []
    
    merchantAuth = apicontractsv1.merchantAuthenticationType(
        name=c.AUTHORIZENET_LOGIN_ID,
        transactionKey=c.AUTHORIZENET_LOGIN_KEY
        )

    heldTransactionListRequest = apicontractsv1.getUnsettledTransactionListRequest()
    heldTransactionListRequest.merchantAuthentication = merchantAuth
    heldTransactionListRequest.status = 'pendingApproval'
    heldTransactionListController = apicontrollers.getUnsettledTransactionListController(heldTransactionListRequest)
    heldTransactionListController.setenvironment(c.AUTHORIZENET_ENDPOINT)
    heldTransactionListController.execute()
    heldTransactionListResponse = heldTransactionListController.getresponse()

    if heldTransactionListResponse is not None:
        if heldTransactionListResponse.messages.resultCode == apicontractsv1.messageTypeEnum.Ok:
            if heldTransactionListResponse.totalNumInResultSet > 0:
                for transaction in heldTransactionListResponse.transactions.transaction:
                    held_ids.append(str(transaction.transId))
        else:
            if heldTransactionListResponse.messages:
                log.debug('Failed to get unsettled transaction list.\nCode:%s \nText:%s' % (heldTransactionListResponse.messages.message[0]['code'].text,
                                                                                            heldTransactionListResponse.messages.message[0]['text'].text))

    with Session() as session:
        hold_txns = session.query(ReceiptTransaction).filter(ReceiptTransaction.charge_id.in_(held_ids),
                                                             ReceiptTransaction.on_hold == False)
        release_txns = session.query(ReceiptTransaction).filter(~ReceiptTransaction.charge_id.in_(held_ids),
                                                                ReceiptTransaction.on_hold == True)

        for txn in hold_txns:
            txn.on_hold = True
            session.add(txn)

        release_txns_by_charge_id = groupify(release_txns, 'charge_id')

        for charge_id, txns in release_txns_by_charge_id.items():
            txn_status = TransactionRequest(session)
            error = txn_status.get_authorizenet_txn(charge_id)

            if error:
                log.error(f"Tried to check status of transaction {charge_id} but got the error: {error}")
            else:
                if txn_status.response.transactionStatus in ["declined", "expired", "failedReview", "voided"]:
                    subject = f"AuthNet Held Transaction(s) Declined: {charge_id}"
                    EmailService.queue_email(session, 'authnet_held_txn_admin', to=c.REGDESK_EMAIL,
                                             subject=subject, data={'txns': txns, 'status': str(txn_status.response.transactionStatus)})
                    
                for txn in txns:
                    if txn_status.response.transactionStatus in ["declined", "expired", "failedReview", "voided"]:
                        txn.cancelled = datetime.now()
                        session.add(txn)
                    elif txn_status.response.transactionStatus in ["settledSuccessfully", "capturedPendingSettlement"]:
                        txn.on_hold = False
                        session.add(txn)
                    else:
                        log.error(f"Unexpected transaction status when checking txn {charge_id}: {txn_status.response.transactionStatus}")


@celery.schedule(timedelta(days=1))
def create_badge_pickup_groups():
    if c.ATTENDEE_ACCOUNTS_ENABLED and c.BADGE_PICKUP_GROUPS_ENABLED and (c.AFTER_PREREG_TAKEDOWN or c.DEV_BOX):
        with Session() as session:
            skip_account_ids = set(s for (s,) in session.query(BadgePickupGroup.account_id).all())
            for account in session.query(AttendeeAccount).filter(~AttendeeAccount.id.in_(skip_account_ids)):
                pickup_group = BadgePickupGroup(account_id=account.id)
                pickup_group.build_from_account(account)
                if pickup_group.attendees:
                    session.add(pickup_group)
            session.commit()


@celery.schedule(timedelta(days=60))
def sunset_empty_accounts():
    with Session() as session:
        empty_accounts = session.query(AttendeeAccount).filter(AttendeeAccount.unused_years > 2)
        for account in empty_accounts:
            session.delete(account)
        session.commit()


@celery.task
def import_attendee_accounts(admin_id, admin_name, target_server, api_token, models=[], model_count=0):
    from uber.utils import get_api_service_from_server

    already_queued = 0

    with Session() as session:
        def process_accounts(accounts):
            accounts_by_email = groupify(accounts, lambda a: normalize_email(a['email']))

            existing_accounts = session.query(AttendeeAccount).filter(
                AttendeeAccount.email.in_(accounts_by_email.keys())) \
                .options(subqueryload(AttendeeAccount.attendees)).all()
            for account in existing_accounts:
                existing_key = account.email
                accounts_by_email.pop(existing_key, {})
            accounts = list(chain(*accounts_by_email.values()))

            for account in accounts:
                id = account['id']
                existing_import = session.query(ApiJob).filter(ApiJob.job_name == "attendee_account_import",
                                                               ApiJob.query == id,
                                                               ApiJob.completed == None,  # noqa: E711
                                                               ApiJob.cancelled == None,  # noqa: E711
                                                               ApiJob.errors == '').count()
                if existing_import:
                    already_queued += 1
                else:
                    import_job = ApiJob(
                        admin_id=admin_id,
                        admin_name=admin_name,
                        job_name="attendee_account_import",
                        target_server=target_server,
                        api_token=api_token,
                        query=id,
                        json_data={'all': False}
                )
                    if len(accounts) < 25:
                        TaskUtils.attendee_account_import(import_job)
                    else:
                        session.add(import_job)
            session.commit()

            if models:
                process_accounts(models)
                account_count = len(models)
            elif model_count:
                service, service_message, _ = get_api_service_from_server(target_server, api_token)
                if not service:
                    log.error(f"Error when trying to get accounts in import_attendee_accounts: {service_message}")
                    return
                account_count = model_count
                page_size = 5000
                total_pages = math.ceil(model_count / page_size)
                for page in range(total_pages):
                    results = service.attendee_account.export(query='', all=True, page=page, page_size=page_size)
                    if results.get('accounts', []):
                        process_accounts(results['accounts'])
            else:
                log.error("import_attendee_accounts was called with no models to import")
                return

    count = account_count - already_queued
    return f"{count} account(s) queued for import. {already_queued} jobs were already in the queue."
    


@celery.schedule(timedelta(minutes=30))
def process_api_queue():
    known_job_names = ['attendee_account_import', 'attendee_import', 'group_import']
    completed_jobs = {}
    safety_limit = 500
    jobs_processed = 0

    with Session() as session:
        for job_name in known_job_names:
            jobs_to_run = session.query(ApiJob).filter(ApiJob.job_name == job_name,
                                                       ApiJob.queued == None).limit(safety_limit)  # noqa: E711
            completed_jobs[job_name] = 0

            for job in jobs_to_run:
                getattr(TaskUtils, job_name)(job)
                session.commit()
                completed_jobs[job_name] += 1
                jobs_processed += 1

            if jobs_processed >= safety_limit:
                return completed_jobs
    return completed_jobs
