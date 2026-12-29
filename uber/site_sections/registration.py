import json
import logging
import math
import os
import secrets
import re
import shutil
from datetime import datetime, timedelta
from functools import wraps
from io import BytesIO

import cherrypy
from cherrypy.lib.static import serve_file
from aztec_code_generator import AztecCode
from pytz import UTC
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.orm.exc import NoResultFound

from uber.auth import OIDC
from uber.email import EmailService
from uber.config import c
from uber.custom_tags import format_currency, readable_join
from uber.decorators import ajax, ajax_gettable, any_admin_access, all_renderable, attendee_view, \
    check_for_encrypted_badge_num, credit_card, csrf_protected, log_pageview, not_site_mappable, render, \
    requires_account, site_mappable, public
from uber.errors import HTTPRedirect
from uber.forms import load_forms
from uber.models import (AccessTracking, Attendee, AttendeeAccount, AdminAccount, BadgeInfo, Email, EscalationTicket, Group, Job,
                         PageViewTracking, TxnRequestTracking, PasswordReset, PrintJob, PromoCode, PromoCodeGroup, ReportTracking,
                         Sale, Session, Shift, Tracking, ReceiptTransaction, WorkstationAssignment)
from uber.site_sections.badge_printing import pre_print_check
from uber.site_sections.preregistration import check_if_can_reg
from uber.utils import add_opt, check, check_pii_consent, get_page, hour_day_format, \
    localized_now, Order, validate_model, normalize_email_legacy, SignNowRequest
from uber.payments import TransactionRequest, ReceiptManager, SpinTerminalRequest

log = logging.getLogger(__name__)


def check_atd(func):
    @wraps(func)
    def checking_at_the_door(self, *args, **kwargs):
        if c.AT_THE_CON or c.DEV_BOX:
            return func(self, *args, **kwargs)
        else:
            raise HTTPRedirect('index')
    return checking_at_the_door


def check_volunteering_doc(session, attendee):
    volunteer_signnow_last_emailed = None
    volunteer_signnow_signed = False
    volunteer_signnow_link = None
    if c.SIGNNOW_VOLUNTEER_TEMPLATE_ID and attendee.needs_volunteer_doc:
        signnow_request = SignNowRequest(session=session, model=attendee)

        if not signnow_request.error_message and signnow_request.document:
            session.add(signnow_request.document)

            volunteer_signnow_signed = signnow_request.document.signed
            if not volunteer_signnow_signed:
                volunteer_signnow_signed = signnow_request.get_doc_signed_timestamp()
                if volunteer_signnow_signed:
                    volunteer_signnow_signed = datetime.fromtimestamp(int(signnow_signed))
                    signnow_request.document.signed = signnow_signed
                    volunteer_signnow_link = ''
                    signnow_request.document.link = volunteer_signnow_link

            volunteer_signnow_last_emailed = signnow_request.document.last_emailed
            volunteer_signnow_link = signnow_request.document.link
            if not volunteer_signnow_link:
                volunteer_signnow_link = signnow_request.create_signing_link()
                if not signnow_request.error_message:
                    signnow_request.document.link = volunteer_signnow_link
            session.commit()
    return volunteer_signnow_last_emailed, volunteer_signnow_signed, volunteer_signnow_link


def load_attendee(session, params):
    id = params.get('id', None)

    if id in [None, '', 'None']:
        attendee = Attendee()
    else:
        attendee = session.get(Attendee, id, options=[
            selectinload(Attendee.promo_code_groups),
            selectinload(Attendee.allocated_badges),
            selectinload(Attendee.escalation_tickets),
            selectinload(Attendee.assigned_depts),
            selectinload(Attendee.dept_membership_requests),
            selectinload(Attendee.dept_memberships_with_role),
            selectinload(Attendee.dept_memberships_with_inherent_role),
            joinedload(Attendee.lottery_application),
            joinedload(Attendee.watch_list),
            joinedload(Attendee.shifts),
            joinedload(Attendee.panel_applicants),
            joinedload(Attendee.admin_account)])

    return attendee


def save_attendee(session, attendee, params):
    session.add(attendee)
    if cherrypy.request.method == 'POST':
        ReceiptManager.auto_update_receipt(session, attendee,
                                           session.get_receipt_by_model(attendee), params.copy(),
                                           who=AdminAccount.admin_name() or 'non-admin')

    forms = load_forms(params, attendee, ['PersonalInfo', 'AdminBadgeExtras', 'AdminConsents', 'AdminStaffingInfo',
                                          'AdminBadgeFlags', 'BadgeAdminNotes', 'OtherInfo'])

    for form in forms.values():
        if hasattr(form, 'same_legal_name') and params.get('same_legal_name'):
            form['legal_name'].data = ''
        form.populate_obj(attendee, is_admin=True)

    message = ''

    if c.NUMBERED_BADGES and (params.get('no_badge_num') or not attendee.badge_num):
        if params.get('save_check_in', False) and attendee.badge_type not in c.PREASSIGNED_BADGE_TYPES:
            message = "Please enter a badge number to check this attendee in."
        else:
            attendee.badge_num = None

    if 'no_override' in params:
        attendee.overridden_price = None

    if c.BADGE_PROMO_CODES_ENABLED and 'promo_code_code' in params:
        message = session.add_promo_code_to_attendee(attendee, params.get('promo_code_code'))

    if c.SIGNNOW_VOLUNTEER_TEMPLATE_ID and attendee.needs_volunteer_doc:
        signnow_request = SignNowRequest(session=session, model=attendee,
                                         ident="volunteer_onboarding", create_if_none=True)
        if not signnow_request.error_message and signnow_request.document and signnow_request.document.is_new:
            session.add(signnow_request.document)

    return message

def create_new_account(session, attendee):
    new_account = session.create_attendee_account(attendee.email)
    session.add(new_account)
    session.add_attendee_to_account(attendee, new_account)
    if attendee.group and attendee.id == attendee.group.leader_id:
        for group_member in attendee.group.attendees:
            if not group_member.is_unassigned and group_member != attendee:
                session.add_attendee_to_account(group_member, new_account)
    session.commit()
    if c.LOCAL_ACCOUNTS_DISABLED:
        OIDC.send_claim_token(session, new_account)
    elif not new_account.is_sso_account:
        token = secrets.token_urlsafe(64)
        session.add(PasswordReset(attendee_account=new_account, hashed=token))

        EmailService.queue_email(session, 'local_account_setup', new_account,
                                 data={'attendee': attendee, 'account_email': new_account.email, 'token': token})

@all_renderable()
class Root:
    def index(self, session, message='', page='0', search_text='', uploaded_id='', order='last_first', invalid=''):
        # DEVELOPMENT ONLY: it's an extremely convenient shortcut to show the first page
        # of search results when doing testing. it's too slow in production to do this by
        # default due to the possibility of large amounts of reg stations accessing this
        # page at once. viewing the first page is also rarely useful in production when
        # there are thousands of attendees.
        if c.DEV_BOX and not int(page):
            page = 1

        reg_station_id = cherrypy.session.get('reg_station', '')
        workstation_assignment = session.query(WorkstationAssignment
                                               ).filter_by(reg_station_id=reg_station_id or -1).first()

        status_list = [c.NEW_STATUS, c.COMPLETED_STATUS, c.WATCHED_STATUS, c.UNAPPROVED_DEALER_STATUS, c.NOT_ATTENDING]
        filter = [Attendee.badge_status.in_(status_list)] if not invalid else []
        total_count = session.query(Attendee.id).filter(*filter).count()
        count = 0
        search_text = search_text.strip()
        if search_text:
            search_results, error = session.search(search_text, *filter)
            if search_results and search_results.count():
                attendees = search_results
                count = attendees.count()
                if count == total_count:
                    message = 'Every{} attendee matched this search.'.format('' if invalid else ' valid')
            elif error:
                message = error
            else:
                message = 'No matches found.{}'.format(
                    '' if invalid else ' Try showing all badges to expand your search.')
        if not count:
            attendees = session.index_attendees().filter(*filter)
            count = attendees.count()

        if order in ['badge_num', '-badge_num']:
            attendees = attendees.order_by(BadgeInfo.ident.desc()
                                           if order.startswith('-') else BadgeInfo.ident)
        else:
            attendees = attendees.order(order)

        page = int(page)
        if search_text:
            page = page or 1
            if count == 1 and not c.AT_THE_CON and not c.BADGE_PICKUP_ENABLED:
                raise HTTPRedirect(
                    'form?id={}&message={}', attendees.one().id,
                    'This attendee was the only{} search result'.format('' if invalid else ' valid'))

        pages = range(1, int(math.ceil(count / 100)) + 1)
        attendees = attendees.options(
            selectinload(Attendee.promo_code_groups),
            selectinload(Attendee.allocated_badges))
        attendees = attendees[-100 + 100*page: 100*page] if page else []

        return {
            'message':        message if isinstance(message, str) else message[-1],
            'page':           page,
            'pages':          pages,
            'invalid':        invalid,
            'search_text':    search_text,
            'search_results': bool(search_text),
            'attendees':      attendees,
            'order':          Order(order),
            'search_count':   count,
            'attendee_count': total_count,
            'checkin_count':  session.query(Attendee).filter(Attendee.checked_in != None).count(),  # noqa: E711
            'attendee':       session.attendee(uploaded_id, allow_invalid=True) if uploaded_id else None,
            'reg_station_id':    reg_station_id,
            'workstation_assignment': workstation_assignment,
        }  # noqa: E711

    @ajax
    @any_admin_access
    def validate_attendee(self, session, form_list=[], **params):
        attendee = load_attendee(session, params)

        if not form_list:
            form_list = ['PersonalInfo', 'AdminBadgeExtras', 'AdminConsents', 'AdminStaffingInfo', 'AdminBadgeFlags',
                         'BadgeAdminNotes', 'OtherInfo']
        elif isinstance(form_list, str):
            form_list = [form_list]
        if 'promo_code_code' not in params and attendee.promo_code:
            params['promo_code_code'] = attendee.promo_code_code
        forms = load_forms(params, attendee, form_list)

        all_errors = validate_model(session, forms, attendee, is_admin=True)
        if all_errors:
            return {"error": all_errors}

        if attendee.is_new:
            for form in forms.values():
                form.populate_obj(attendee, is_admin=True)

            if attendee.banned:
                return {"warning": render('registration/banned.html', {'attendee': attendee,
                                                                       'session': session}, encoding=None)}

            old = session.valid_attendees().filter_by(first_name=attendee.first_name,
                                                      last_name=attendee.last_name,
                                                      email=attendee.email).first()
            if old:
                return {"warning": render('registration/duplicate.html', {'attendee': old}, encoding=None),
                        "button_text": "Yes, I'm sure this is someone else!"}
        
        return {"success": True}

    @ajax
    def validate_attendee_checkin(self, session, form_list, **params):
        if params.get('id') in [None, '', 'None']:
            attendee = Attendee()
        else:
            attendee = session.attendee(params.get('id'))

        normal_validations = json.loads(self.validate_attendee(form_list=form_list, **params))
        if 'error' in normal_validations:
            return {"error": normal_validations['error']}

        if attendee.checked_in:
            # We skip this failure for badge printing since we still want the badge to get printed
            if not c.BADGE_PRINTING_ENABLED or attendee.times_printed > 0:
                return {"error": {'': [attendee.full_name + ' was already checked in!']}}

        if attendee.group and attendee.paid == c.PAID_BY_GROUP and attendee.group.amount_unpaid:
            return {
                "error": {'': ['This attendee\'s group has an outstanding balance of {}.'.format(
                    format_currency(attendee.group.amount_unpaid))]}
                    }

        if attendee.amount_unpaid_if_valid:
            return {
                "error": {'': ['This attendee has an outstanding balance of {}.'.format(
                    format_currency(attendee.amount_unpaid_if_valid))]}
                    }

        return {"success": True}

    @log_pageview
    def form(self, session, message='', return_to='', **params):
        """
        email matches existing account
        email doesn't match existing account
        pending status

        if new badge and placeholder checked: second checkbox to make account + send claim email
        """
        attendee = load_attendee(session, params)

        if attendee.is_new and not c.CURRENT_ADMIN['can_create_badges']:
            raise HTTPRedirect('../accounts/homepage?message={}', "You do not have permission to create badges.")

        reg_station_id = cherrypy.session.get('reg_station', '')
        workstation_assignment = session.query(WorkstationAssignment
                                               ).filter_by(reg_station_id=reg_station_id or -1).first()
        
        matching_account = None
        attendee_claimed = None
        if c.ATTENDEE_ACCOUNTS_ENABLED and c.LOCAL_ACCOUNTS_DISABLED and not attendee.is_new and attendee.is_valid:
            if not attendee.managers:
                matching_account = session.query(AttendeeAccount).filter(
                    AttendeeAccount.normalized_email == normalize_email_legacy(attendee.email)).first()
            attendee_claimed = any([account for account in attendee.managers if account.sso_claimed])

        if cherrypy.request.method == 'POST':
            message = save_attendee(session, attendee, params)

            if not message:
                message = '{} has been saved'.format(attendee.full_name)
                if attendee.is_new and c.ADMIN_BADGES_NEED_APPROVAL and not session.current_admin_account().full_registration_admin:
                    attendee.badge_status = c.PENDING_STATUS
                    message += ' as a pending badge'
                elif attendee.create_account and not attendee.managers:
                    create_new_account(session, attendee)

                stay_on_form = params.get('save_return_to_search', False) is False
                session.add(attendee)
                session.commit()
                if params.get('save_check_in', False):
                    if attendee.cannot_check_in_reason:
                        message = "Attendee saved, but they cannot check in now. Reason: {}".format(
                            attendee.cannot_check_in_reason)
                        stay_on_form = True
                    elif attendee.amount_unpaid_if_valid:
                        message = "Attendee saved, but they must pay ${} before they can check in.".format(
                            attendee.amount_unpaid_if_valid)
                        stay_on_form = True
                    else:
                        session.commit()
                        attendee.check_in()
                        message = '{} saved and checked in as {}{}.'.format(
                            attendee.full_name, attendee.badge, attendee.accoutrements)
                        stay_on_form = False

                if stay_on_form:
                    raise HTTPRedirect('form?id={}&message={}&return_to={}', attendee.id, message, return_to)
                else:
                    if return_to:
                        raise HTTPRedirect(return_to + '&message={}', 'Attendee updated.')
                    else:
                        raise HTTPRedirect(
                            'index?uploaded_id={}&message={}&search_text={}',
                            attendee.id,
                            message,
                            '{} {}'.format(attendee.first_name, attendee.last_name
                                           ) if c.AT_THE_CON or c.BADGE_PICKUP_ENABLED else '')

        volunteer_signnow_last_emailed, volunteer_signnow_signed, volunteer_signnow_link = check_volunteering_doc(session, attendee)

        receipt = session.get_receipt_by_model(attendee)
        session.commit()
        forms = load_forms(params, attendee, ['PersonalInfo', 'AdminBadgeExtras', 'AdminConsents', 'AdminStaffingInfo',
                                              'AdminBadgeFlags', 'BadgeAdminNotes', 'OtherInfo'])

        return {
            'message':    message,
            'attendee':   attendee,
            'attendee_claimed': attendee_claimed,
            'matching_account': matching_account,
            'forms': forms,
            'return_to':  return_to,
            'no_badge_num': params.get('no_badge_num'),
            'group_opts': session.query(Group.id, Group.name).order_by(Group.name).all(),
            'unassigned': {
                group_id: unassigned
                for group_id, unassigned in session.query(Attendee.group_id, func.count('*')).filter(
                    Attendee.group_id != None,  # noqa: E711
                    Attendee.first_name == '').group_by(Attendee.group_id).all()},
            'payment_enabled': True if reg_station_id else False,
            'reg_station_id': reg_station_id,
            'workstation_assignment': workstation_assignment,
            'receipt': receipt,
            'volunteer_signnow_last_emailed': volunteer_signnow_last_emailed,
            'volunteer_signnow_signed': volunteer_signnow_signed,
            'volunteer_signnow_link': volunteer_signnow_link,
        }  # noqa: E711

    @ajax
    @attendee_view
    def add_new_account(self, session, id, **params):
        attendee = session.attendee(id)
        if attendee.managers:
            return {'success': False, 'message': "This attendee already has an account."}
        if not attendee.email:
            return {'success': False, 'message': "This attendee does not have an email address to create an account from."}
        matching_account = session.query(AttendeeAccount).filter(
            AttendeeAccount.normalized_email == normalize_email_legacy(attendee.email)).first()
        if matching_account:
            return {'success': False, 'message': f"An account with the email {attendee.email} already exists."}
        if attendee.has_sso_email and not c.LOCAL_ACCOUNTS_DISABLED:
            return {'success': False, 'message': f"This attendee will receive an account the first time they log in."}
        
        create_new_account(session, attendee)
        session.commit()
        return {'success': True, 'message': "New account email sent!"}

    @ajax
    @attendee_view
    def check_account_email(self, session, account_email, **params):
        existing_account = session.query(AttendeeAccount).filter(
            AttendeeAccount.normalized_email == normalize_email_legacy(account_email)).first()
        if not existing_account:
            return {'success': False, 'message': f"There is no account under the email {account_email}."}
        return {'success': True, 'account_id': existing_account.id}
    
    @ajax
    @attendee_view
    def add_existing_account(self, session, id, account_id, email='false', **params):
        attendee = session.attendee(id)
        account = session.attendee_account(account_id)
        email = json.loads(email)
        if attendee.managers:
            return {'success': False, 'message': "This attendee already has an account."}
        if attendee.admin_account and account.admin_account_id:
            return {'success': False, 'message': "This account already has an attendee with admin access."}
        session.add_attendee_to_account(attendee, account)
        if attendee.group and attendee.id == attendee.group.leader_id:
            for group_member in attendee.group.attendees:
                if not group_member.is_unassigned and not group_member.managers and group_member != attendee:
                    session.add_attendee_to_account(group_member, account)
        if email:
            EmailService.queue_email(session, 'attendee_account_attendee_added', account,
                                     data={'attendee': attendee})
        session.commit()
        return {'success': True,
                'message': f"Attendee added to account {account.email}{' and the account owner has been notified' if email else ''}!"}
            

    @ajax
    def start_terminal_payment(self, session, model_id='', pickup_group_id='', **params):
        from uber.tasks.registration import process_terminal_sale

        error, terminal_id = session.get_assigned_terminal_id()

        if error:
            return {'error': error}

        description = ""

        if model_id:
            try:
                attendee = session.attendee(model_id)
                description = f"At-door badge payment for {attendee.full_name}"
            except NoResultFound:
                group = session.group(model_id)
                description = f"At-door payment for {group.name}"

        c.REDIS_STORE.delete(c.REDIS_PREFIX + 'spin_terminal_txns:' + terminal_id)
        process_terminal_sale.delay(workstation_num=cherrypy.session.get('reg_station'),
                                    terminal_id=terminal_id,
                                    model_id=model_id,
                                    pickup_group_id=pickup_group_id,
                                    description=description,
                                    who=AdminAccount.admin_name())
        return {'success': True}

    def check_txn_status(self, session, intent_id='', **params):
        error, terminal_id = session.get_assigned_terminal_id()

        if error:
            return {'error': error}

        req = SpinTerminalRequest(session, terminal_id, ref_id=intent_id)
        response = req.check_txn_status()
        if response:
            response_json = response.json()
            if req.api_response_successful(response_json):
                message = str(response_json)
            else:
                error_message = req.error_message_from_response(response_json)
                message = f"Error checking status of {intent_id}: {error_message}."
        else:
            error = req.error_message or "No response from terminal"
            message = f"Error checking status of {intent_id}: {error}."

        raise HTTPRedirect('../reg_admin/manage_workstations?message={}', message)

    @ajax
    @any_admin_access
    def check_terminal_payment(self, session, model_id, model_name, **params):
        error, terminal_id = session.get_assigned_terminal_id()
        if error:
            return {'success': False, 'message': error}

        terminal_status = c.REDIS_STORE.hgetall(c.REDIS_PREFIX + 'spin_terminal_txns:' + terminal_id)
        if not terminal_status:
            return {'success': False, 'message': f"No pending terminal transactions found."}
        
        if terminal_status.get('recorded', False):
            return {'success': False, 'message': f"The last transaction on this terminal has already been successfully recorded."}

        intent_id = terminal_status.get('intent_id', '')
        if not intent_id:
            return {'success': False, 'message': f"System error: the last terminal transactions has no receipt info."}

        tracker = session.query(TxnRequestTracking).filter(TxnRequestTracking.incr_id == intent_id[4:-1]).first()
        if not tracker:
            return {'success': False, 'message': f"System error: no tracking data found for intent {intent_id}."}

        if tracker.fk_id != model_id:
            return {'success': False, 'message': f"The last transaction on the terminal does not match this {model_name}."}

        matching_txns = session.query(ReceiptTransaction).filter_by(intent_id=intent_id)

        if tracker.internal_error and not tracker.resolved:
            txn = matching_txns.first()
            if not txn:
                return {'success': True} # They'll end up with the error from poll_terminal_payment
            req = SpinTerminalRequest(session, terminal_id, amount=txn.txn_total, tracker=tracker, ref_id=intent_id)
            response = req.check_txn_status()
            if response:
                response_json = response.json()
                if req.api_response_successful(response_json):
                    tracker.resolved = datetime.now(UTC)
                    tracker.response = response_json
                    tracker.internal_error = ''
                    session.add(tracker)
                    session.commit()
                    req.log_api_response(response_json)

                    req.process_successful_sale(session, response_json, intent_id)
                    return {'success': True}
                else:
                    error = req.error_message_from_response(response_json)
                    if error != "Not found":
                        return {'success': False, 'message': f"Error checking status of last transaction: {error}"}
                    tracker.resolved = datetime.now(UTC)
                    session.add(tracker)
                    session.commit()
                    prior_error = terminal_status.get('last_error')
                    c.REDIS_STORE.hset(
                        c.REDIS_PREFIX + 'spin_terminal_txns:' + terminal_id,
                        'last_error', "The last transaction was not processed by the terminal, \
                            either because it was cancelled or due to the following error: "
                            + prior_error)
        
        if not tracker.internal_error and tracker.resolved:
            receipts = [txn.receipt for txn in matching_txns if txn.receipt.owner_id == model_id]
            for receipt in receipts:
                if receipt.current_amount_owed:
                    return {'success': False,
                            'message': f"The last transaction for this {model_name} was successful, \
                                        but they still have unpaid items. Please refresh the page or start a new payment."}

        return {'success': True}

    @ajax
    @any_admin_access
    def poll_terminal_payment(self, session, **params):
        import uber.spin_rest_utils as spin_rest_utils
        error, terminal_id = session.get_assigned_terminal_id()

        if error:
            return {'error': error}

        terminal_status = c.REDIS_STORE.hgetall(c.REDIS_PREFIX + 'spin_terminal_txns:' + terminal_id)
        error_message = terminal_status.get('last_error', '')
        intent_id = terminal_status.get('intent_id', '')
        response = json.loads(terminal_status.get('last_response')) if terminal_status.get('last_response') else {}

        if error_message:
            if intent_id and not response:
                matching_txns = session.query(ReceiptTransaction).filter_by(intent_id=intent_id)
                for txn in matching_txns:
                    txn.cancelled = datetime.now()
                    session.add(txn)
                session.commit()
            custom_error = spin_rest_utils.better_error_message(error_message, response, terminal_id, format_currency)
            if custom_error:
                custom_error['intent_id'] = intent_id
                return custom_error
            return {'error': error_message, 'intent_id': intent_id}
        elif response:
            if not intent_id:
                return {
                    'error': "We could not find which payment this transaction was for. "
                    "You may need a manager to log it manually."
                    }
            c.REDIS_STORE.hset(c.REDIS_PREFIX + 'spin_terminal_txns:' + terminal_id, 'recorded', "true")
            return {'success': True, 'intent_id': intent_id}

    def promo_code_groups(self, session, message=''):
        groups = session.query(PromoCodeGroup).order_by(PromoCodeGroup.name).all()
        used_counts = {
            group_id: count for group_id, count in
            session.query(PromoCode.group_id, func.count(PromoCode.id))
            .filter(Attendee.promo_code_id == PromoCode.id,
                    PromoCode.group_id == PromoCodeGroup.id).group_by(PromoCode.group_id)
        }
        total_costs = {
            group_id: total for group_id, total in
            session.query(PromoCode.group_id, func.sum(PromoCode.cost)).group_by(PromoCode.group_id)
        }
        total_counts = {
            group_id: count for group_id, count in
            session.query(PromoCode.group_id, func.count('*')).group_by(PromoCode.group_id)
        }
        return {
            'groups': groups,
            'used_counts': used_counts,
            'total_costs': total_costs,
            'total_counts': total_counts,
            'message': message,
        }

    @log_pageview
    def promo_code_group_form(self, session, message='',
                              badges=0, cost_per_badge=0,
                              first_name='', last_name='', email='', **params):
        group = session.promo_code_group(params)
        badges_are_free = params.get('badges_are_free')
        buyer_id = params.get('buyer_id')
        attendee_attrs = session.query(Attendee.id, Attendee.last_first, Attendee.badge_type, BadgeInfo.ident) \
            .outerjoin(Attendee.active_badge).filter(Attendee.first_name != '',
                                                     Attendee.badge_status.in_([c.NEW_STATUS, c.COMPLETED_STATUS]))
        attendees = [
            (id, '{} - {}{}'.format(name.title(), c.BADGES[badge_type], ' #{}'.format(badge_num) if badge_num else ''))
            for id, name, badge_type, badge_num in attendee_attrs]

        if cherrypy.request.method == 'POST':
            group.apply(params)
            message = check(group)
            if not buyer_id and not message:
                message = "Please select a group buyer."

            if group.is_new and not message:
                if not badges or not int(badges):
                    message = "You cannot create a group with no badges."
                elif not cost_per_badge and not badges_are_free:
                    message = "Please enter a cost per badge, or confirm that this group is free."

            if not message and buyer_id == "None" and not (first_name and last_name and email):
                message = "To create a new buyer, please enter their first name, last name, and email address."

            if not message:
                badges = int(badges)
                if buyer_id == "None":
                    buyer = Attendee(first_name=first_name, last_name=last_name, email=email)
                    buyer.placeholder = True
                    session.add(buyer)
                    group.buyer = buyer
                    session.commit()
                else:
                    buyer = session.get(Attendee, buyer_id)

                if badges:
                    session.add_codes_to_pc_group(group, badges, 0 if badges_are_free else int(cost_per_badge))
                    receipt = session.get_receipt_by_model(group.buyer)
                    if receipt and cost_per_badge:
                        session.add(
                            ReceiptManager().create_receipt_item(receipt,
                                                                 c.REG_RECEIPT_ITEM,
                                                                 c.GROUP_BADGE,
                                                                 f'Adding {badges} Badge{"s" if badges > 1 else ""}',
                                                                 badges * int(cost_per_badge) * 100,
                                                                 purchaser_id=buyer.purchaser_id))
                raise HTTPRedirect('promo_code_group_form?id={}&message={}', group.id, "Group saved")

        return {
            'group': group,
            'badges': badges,
            'cost_per_badge': cost_per_badge or c.GROUP_PRICE,
            'badges_are_free': badges_are_free,
            'buyer_id': buyer_id or (group.buyer.id if group.buyer else ''),
            'all_attendees': sorted(attendees, key=lambda tup: tup[1]),
            'message': message,
        }

    @ajax
    def remove_group_code(self, session, id='', **params):
        code = session.promo_code(id)

        pc_group = code.group
        pc_group.promo_codes.remove(code)

        session.delete(code)
        session.commit()

        return {'removed': id}

    @public
    def qrcode_generator(self, data):
        """
        Takes a piece of data, adds the EVENT_QR_ID, and returns an Aztec barcode as an image stream.
        Args:
            data: A string to create a 2D barcode from.

        Returns: A PNG buffer. Use this function in an img tag's src='' to display an image.

        NOTE: this will be called directly by attendee's client browsers to display their 2D barcode.
        This will potentially be called on the order of 100,000 times per event and serve up a lot of data.
        Be sure that any modifications to this code are fast and don't unnecessarily increase CPU load.

        If you run into performance issues, consider using an external cache to cache the results of
        this function.  Or, offload image generation to a dedicated microservice that replicates this functionality.

        """
        checkin_barcode = AztecCode(c.EVENT_QR_ID+str(data), size=(27, True)).image(module_size=4, border=1)
        buffer = BytesIO()
        checkin_barcode.save(buffer, "PNG")
        buffer.seek(0)
        png_file_output = cherrypy.lib.file_generator(buffer)

        # set response headers last so that exceptions are displayed properly to the client
        cherrypy.response.headers['Content-Type'] = "image/png"

        return png_file_output

    @log_pageview
    def history(self, session, id):
        attendee = session.attendee(id, allow_invalid=True)
        return {
            'attendee':  attendee,
            'changes': session.query(Tracking).filter(
                or_(and_(Tracking.links.like('%attendee({})%'.format(id))),
                    and_(Tracking.model == 'Attendee', Tracking.fk_id == id))).order_by(Tracking.when).all(),
            'pageviews': session.query(PageViewTracking).filter(PageViewTracking.which == repr(attendee)
                                                                ).order_by(PageViewTracking.when).all(),
        }

    @log_pageview
    def emails(self, session, id):
        attendee = session.attendee(id, allow_invalid=True)
        return {
            'attendee':  attendee,
            'emails': session.query(Email).filter(Email.fk_id == id).order_by(Email.generated).all(),

            'other_emails': [] if not attendee.email else session.query(Email).filter(
                Email.to.icontains(attendee.email), or_(Email.fk_id != id, Email.fk_id == None)  # noqa: E711
            ).order_by(Email.generated).all(),
        }

    def delete(self, session, id, return_to='index?', return_msg=False, **params):
        attendee = session.attendee(id, allow_invalid=True)
        if attendee.cannot_delete_badge_reason:
            message = attendee.cannot_delete_badge_reason
        elif attendee.group:
            if attendee.group.leader_id == attendee.id:
                message = 'You cannot delete the leader of a group; ' \
                    'you must make someone else the leader first, or just delete the entire group'
                if return_msg:
                    return False, message
            elif attendee.is_unassigned:
                session.delete_from_group(attendee, attendee.group)
                message = 'Unassigned badge removed.'
            else:
                replacement_attendee = Attendee(**{attr: getattr(attendee, attr) for attr in [
                    'group', 'registered', 'badge_type', 'paid', 'amount_extra'
                ]})
                if replacement_attendee.group and replacement_attendee.group.is_dealer:
                    replacement_attendee.ribbon = add_opt(replacement_attendee.ribbon_ints, c.DEALER_RIBBON)
                if attendee.active_badge:
                    attendee.active_badge.attendee_id = replacement_attendee.id
                    session.add(attendee.active_badge)
                session.add(replacement_attendee)
                session.delete_from_group(attendee, attendee.group)
                message = 'Attendee deleted, but this badge is still available to be assigned to someone else in the same group.'
        elif not c.CURRENT_ADMIN['can_delete_badges']:
            message = 'You do not have permission to delete badges.'
            if return_msg:
                return False, message
        else:
            session.delete(attendee)
            message = 'Attendee deleted'

        if return_msg:
            session.commit()
            return True, message

        q_or_a = '?' if '?' not in return_to else '&'
        raise HTTPRedirect(return_to + ('' if return_to[-1] == '?' else q_or_a) + 'message={}', message)

    @ajax
    @attendee_view
    def delete_attendee(self, session, id, **params):
        success, msg = self.delete(id=id, return_msg=True, **params)
        return {'success': success, 'message': msg}

    @check_for_encrypted_badge_num
    @ajax
    def print_badge(self, session, message='', printer_id='', **params):
        id = params.get('id', None)

        if id in [None, '', 'None']:
            attendee = Attendee()
        else:
            attendee = session.attendee(id)

        forms = load_forms(params, attendee, ['CheckInForm'])

        for form in forms.values():
            form.populate_obj(attendee, is_admin=True)

        if not printer_id:
            return {'success': False, 'message': 'You must set a printer ID.'}

        reg_station_id = cherrypy.session.get('reg_station', '')
        workstation_assignment = session.query(WorkstationAssignment).filter_by(
            reg_station_id=reg_station_id or -1).first()

        if attendee.age_now_or_at_con < 18 and not workstation_assignment:
            return {'success': False,
                    'message': "Your workstation has no printers assigned, "
                    "so we can't tell how to handle this minor's badge."}

        params.pop('checking_in', None)
        print_id, message = pre_print_check(session, attendee, printer_id, dry_run=True, checking_in=True, **params)

        if not print_id:
            return {'success': False, 'message': message}

        session.commit()
        if attendee.age_now_or_at_con < 18 and printer_id == workstation_assignment.printer_id:
            if session.query(PrintJob).filter(PrintJob.printer_id == printer_id,
                                              PrintJob.ready == True,
                                              PrintJob.printed == None,  # noqa: E711
                                              PrintJob.errors == '').all():
                return {'success': False,
                        'message': "This is a minor badge and there are still standard badges waiting to "
                        "print on this printer. Please try again soon or set a different printer ID."}
            else:
                return {'success': True, 'minor_check': True}
        else:
            session.add_to_print_queue(attendee, printer_id, cherrypy.session.get('reg_station'), checking_in=True)
            session.commit()
            return {'success': True, 'message': message + f" {attendee.full_name} successfully checked in."}

    @ajax
    def print_and_check_in_badges(self, session, message='', printer_id='', minor_printer_id='', **params):
        id = params.get('id', None)

        pickup_group = session.badge_pickup_group(id)

        if not printer_id and not minor_printer_id:
            return {'success': False, 'message': 'You must set a printer ID.'}

        if len(pickup_group.under_18_badges) != len(pickup_group.check_inable_attendees) and not printer_id:
            return {'success': False,
                    'message': 'You must set a printer ID for the adult badges that are being checked in.'}
        
        if pickup_group.check_in_notes and not params.get('notes_confirmation', ''):
            return {'success': False,
                    'message': "You must confirm that you've reviewed and followed the instructions on all check-in notes."}

        minor_check_badges = False
        attendee_names_list = []
        checked_in = {}
        printer_messages = []
        cherrypy.session['cart_success_list'] = []
        cherrypy.session['cart_printer_error_list'] = []

        params.pop('checking_in', None)
        for attendee in pickup_group.check_inable_attendees:
            print_id, message = pre_print_check(session, attendee, printer_id, dry_run=True, checking_in=True,
                                                **params)

            if not print_id:
                printer_messages.append(f"There was a problem with printing {attendee.full_name}'s badge: {message}")

            session.commit()

            if print_id and attendee.age_now_or_at_con < 18 and (not minor_printer_id or printer_id == minor_printer_id):
                minor_check_badges = True
            elif print_id:
                attendee.check_in()
                attendee_names_list.append(attendee.full_name)
                session.add_to_print_queue(attendee, printer_id,
                                           cherrypy.session.get('reg_station'))
                checked_in[attendee.id] = {
                    'badge':      attendee.badge,
                    'paid':       attendee.paid_label,
                    'age_group':  attendee.age_group_conf['desc'],
                    'checked_in': attendee.checked_in and hour_day_format(attendee.checked_in),
                }
                session.commit()

        if attendee_names_list:
            success_message = "{} successfully checked in.{}".format(
                readable_join(attendee_names_list),
                (" " + " ".join(printer_messages)) if printer_messages else "")
        else:
            success_message = " ".join(printer_messages)

        if minor_check_badges:
            cherrypy.session['cart_success_list'] = attendee_names_list
            cherrypy.session['cart_printer_error_list'] = printer_messages
            return {
                'success': True,
                'minor_check': True,
                'num_adults': len(attendee_names_list),
                'checked_in': checked_in
                }
        return {'success': True, 'message': success_message, 'checked_in': checked_in}

    def minor_check_form(self, session, printer_id, attendee_id='', pickup_group_id='', num_adults=0):
        if pickup_group_id:
            pickup_group = session.badge_pickup_group(pickup_group_id)
            attendees = pickup_group.under_18_badges
        elif attendee_id:
            attendee = session.attendee(attendee_id)
            attendees = [attendee]

        return {
            'attendees': attendees,
            'pickup_group_id': pickup_group_id,
            'attendee_id': attendee_id,
            'printer_id': printer_id,
            'num_adults': num_adults,
        }

    @ajax_gettable
    def complete_minor_check(self, session, printer_id, attendee_id='', pickup_group_id=''):
        if pickup_group_id:
            pickup_group = session.badge_pickup_group(pickup_group_id)
            attendees = pickup_group.under_18_badges
        elif attendee_id:
            attendee = session.attendee(attendee_id)
            attendees = [attendee]

        attendee_names_list = cherrypy.session.get('cart_success_list', [])
        printer_messages = cherrypy.session.get('cart_printer_error_list', [])
        checked_in = {}

        for attendee in attendees:
            print_id, message = pre_print_check(session, attendee, printer_id, dry_run=True, checking_in=True)
            if not print_id and not pickup_group_id:
                return {'success': False, 'message': message}
            elif not print_id:
                printer_messages.append(f"There was a problem with printing {attendee.full_name}'s "
                                        f"badge: {message}")
            else:
                attendee.check_in()
                checked_in[attendee.id] = {
                    'badge':      attendee.badge,
                    'paid':       attendee.paid_label,
                    'age_group':  attendee.age_group_conf['desc'],
                    'checked_in': attendee.checked_in and hour_day_format(attendee.checked_in),
                }
                session.add_to_print_queue(attendee, printer_id,
                                           cherrypy.session.get('reg_station'))
                session.commit()
                attendee_names_list.append(attendee.full_name)

        message = "{} successfully checked in.{}".format(readable_join(attendee_names_list),
                                                         (" " + " ".join(printer_messages))
                                                         if printer_messages else "")
        return {'success': True, 'message': message, 'checked_in': checked_in}

    def check_in_form(self, session, id):
        attendee = session.attendee(id)
        session.refresh_receipt_and_model(attendee)
        session.commit()

        if attendee.paid == c.PAID_BY_GROUP and not attendee.group_id:
            valid_groups = session.query(Group).options(joinedload(Group.leader)).filter(
                Group.status != c.WAITLISTED,
                Group.id.in_(
                    session.query(Attendee.group_id)
                    .filter(Attendee.group_id != None, Attendee.first_name == '')  # noqa: E711
                    .distinct().subquery()
                )).order_by(Group.name)  # noqa: E711

            groups = [(
                group.id,
                (group.name if len(group.name) < 30 else '{}...'.format(group.name[:27]))
                + (' ({})'.format(group.leader.full_name) if group.leader else ''))
                for group in valid_groups]
        else:
            groups = []

        forms = load_forms({}, attendee, ['CheckInForm'])

        return {
            'attendee': attendee,
            'groups': groups,
            'forms': forms,
        }

    def check_in_group_form(self, session, id):
        pickup_group = session.badge_pickup_group(id)
        reg_station_id = cherrypy.session.get('reg_station', '')
        workstation_assignment = session.query(WorkstationAssignment).filter_by(
            reg_station_id=reg_station_id or -1).first()
        total_cost = 0
        for attendee in pickup_group.check_inable_attendees:
            receipt = session.get_receipt_by_model(attendee, create_if_none="DEFAULT")
            total_cost += receipt.current_amount_owed

        return {
            'pickup_group': pickup_group,
            'checked_in_names': [attendee.full_name for attendee in pickup_group.checked_in_attendees],
            'check_in_notes': pickup_group.check_in_notes,
            'total_cost': total_cost,
            'workstation_assignment': workstation_assignment,
        }

    @ajax
    def remove_attendee_from_pickup_group(self, session, **params):
        id = params.get('id', None)

        if id in [None, '', 'None']:
            return {'error': "No ID provided."}

        attendee = session.attendee(id)
        attendee.badge_pickup_group = None
        session.commit()

        return {'success': True}

    @check_for_encrypted_badge_num
    @ajax
    def save_no_check_in(self, session, **params):
        id = params.get('id', None)

        if id in [None, '', 'None']:
            return {'error': "No ID provided."}
        attendee = session.attendee(id)

        forms = load_forms(params, attendee, ['CheckInForm'])

        for form in forms.values():
            form.populate_obj(attendee, is_admin=True)

        session.commit()

        return {'success': True}

    @check_for_encrypted_badge_num
    @ajax
    def save_no_check_in_all(self, session, message='', **params):
        if 'id' in params:
            for id in params.get('id'):
                attendee_params = {key.replace(f'_{id}', ''): val for key, val in params.items() if f'_{id}' in key}
                attendee_params['id'] = id

                attendee = session.attendee(id)

                validations = json.loads(self.validate_attendee(form_list=['CheckInForm'], **attendee_params))
                if 'error' in validations:
                    session.rollback()
                    message = ' '.join([item for sublist in validations['error'].values() for item in sublist])
                    return {'success': False,
                            'message': f"Could not save attendee {attendee.full_name}: {message}"}
                else:
                    save_attendee(session, attendee, attendee_params)
                    session.commit()
            return {'success': True,
                    'message': "Attendees updated!"}

    @check_for_encrypted_badge_num
    @ajax
    def check_in(self, session, message='', **params):
        id = params.get('id', None)

        if id in [None, '', 'None']:
            attendee = Attendee()
        else:
            attendee = session.attendee(id)

        pre_badge = attendee.badge_num

        forms = load_forms(params, attendee, ['CheckInForm'])

        for form in forms.values():
            form.populate_obj(attendee, is_admin=True)
        
        session.commit()
        success, increment = False, False

        attendee.check_in()
        success = True
        session.commit()
        increment = True
        message = '{} checked in as {}{}'.format(attendee.full_name, attendee.badge, attendee.accoutrements)

        return {
            'success':    success,
            'message':    message,
            'increment':  increment,
            'badge':      attendee.badge,
            'paid':       attendee.paid_label,
            'age_group':  attendee.age_group_conf['desc'],
            'pre_badge':  pre_badge,
            'checked_in': attendee.checked_in and hour_day_format(attendee.checked_in),
        }

    @csrf_protected
    def undo_checkin(self, session, id, pre_badge):
        attendee = session.attendee(id, allow_invalid=True)
        attendee.undo_checkin()
        attendee.badge_num = pre_badge if pre_badge else None
        session.add(attendee)
        session.commit()
        return 'Attendee successfully un-checked-in'

    @ajax
    def create_escalation_ticket(self, session, attendee_ids='', description='', **params):
        if not attendee_ids:
            return {'success': False, 'message': "Please select at least one person to make an escalation ticket for."}
        if not description:
            return {'success': False, 'message': "Please enter a description for the escalation ticket."}

        attendee_ids = json.loads(attendee_ids)

        ticket = EscalationTicket(description=description, who=AdminAccount.admin_name() or 'non-admin')
        for id in attendee_ids:
            try:
                attendee = session.attendee(id)
            except NoResultFound:
                return {'success': False, 'message': f"Cannot find attendee for ID {id}! Please refresh and try again."}
            ticket.attendees.append(attendee)
        
        session.add(ticket)
        session.commit()

        return {'success': True, 'message': "Escalation ticket created."}

    def recent(self, session):
        return {'attendees': session.query(Attendee)
                                    .options(joinedload(Attendee.group))
                                    .order_by(Attendee.registered.desc())
                                    .limit(1000)}

    def lost_badge(self, session, id):
        a = session.attendee(id, allow_invalid=True)
        a.for_review += "Automated message: Badge reported lost on {}.".format(
            localized_now().strftime('%m/%d, %H:%M'))
        a.active_badge.report_lost()
        session.add(a)
        session.commit()
        raise HTTPRedirect('index?message={}', 'Badge has been recorded as lost.')

    def activate_badge(self, session, id):
        badge = session.badge_info(id)
        attendee = session.attendee(badge.attendee_id, allow_invalid=True)
        if attendee.active_badge:
            attendee.active_badge.active = False
            session.add(attendee.active_badge)
        badge.activate()
        session.add(badge)
        raise HTTPRedirect('form?id={}&message={}', badge.attendee_id, 'Badge reactivated.')

    def undo_badge_pickup(self, session, id):
        badge = session.badge_info(id)
        attendee_id = badge.attendee_id
        badge.picked_up = None
        badge.attendee_id = None
        session.add(badge)
        raise HTTPRedirect('form?id={}&message={}', attendee_id,
                           f'Badge #{badge.ident} unchecked-in and available for reassignment.')

    @public
    @check_atd
    @requires_account()
    def register(self, session, message='', error_message='', **params):
        errors = check_if_can_reg()
        if errors:
            return errors

        params['id'] = 'None'
        login_email = None
        payment_method = params.get('payment_method')
        if payment_method:
            payment_method = int(payment_method)

        if 'kiosk_mode' in params:
            cherrypy.session['kiosk_mode'] = True

        in_kiosk_mode = cherrypy.session.get('kiosk_mode')
        if in_kiosk_mode:
            cherrypy.session['attendee_account_id'] = None

        if c.ATTENDEE_ACCOUNTS_ENABLED:
            login_email = params.get('login_email')

        attendee = session.attendee(params, restricted=True, ignore_csrf=True)
        error_message = error_message or check_pii_consent(params, attendee)
        if not error_message and 'first_name' in params:
            if not payment_method and (not c.BADGE_PRICE_WAIVED or c.BEFORE_BADGE_PRICE_WAIVED):
                error_message = 'Please select a payment type'
            elif payment_method == c.MANUAL and not re.match(c.EMAIL_RE, attendee.email):
                error_message = 'Email address is required to pay with a credit card at our registration desk'
            elif attendee.badge_type not in [badge for badge, desc in c.AT_THE_DOOR_BADGE_OPTS]:
                error_message = 'No hacking allowed!'
            else:
                error_message = check(attendee)

            if not error_message and c.BADGE_PROMO_CODES_ENABLED and 'promo_code' in params:
                error_message = session.add_promo_code_to_attendee(attendee, params.get('promo_code'))
            if not error_message:
                if c.ATTENDEE_ACCOUNTS_ENABLED:
                    new_or_existing_account = session.current_attendee_account()
                    if not in_kiosk_mode:
                        cherrypy.session['attendee_account_id'] = new_or_existing_account.id

                session.add(attendee)
                session.get_receipt_by_model(attendee, create_if_none="DEFAULT")
                session.commit()
                if c.AFTER_BADGE_PRICE_WAIVED:
                    message = c.AT_DOOR_WAIVED_MSG
                    attendee.paid = c.NEED_NOT_PAY
                elif payment_method == c.STRIPE:
                    raise HTTPRedirect('pay?id={}', attendee.id)
                elif payment_method == c.CASH:
                    message = c.AT_DOOR_CASH_MSG.format('${}'.format(attendee.total_cost))
                elif payment_method == c.MANUAL:
                    message = c.AT_DOOR_MANUAL_MSG
                message = message or "Thanks! Please proceed to the registration desk to pick up your badge."
                if in_kiosk_mode:
                    raise HTTPRedirect('register?message={}', message)
                else:
                    raise HTTPRedirect('at_door_complete?id={}&message={}', attendee.id, message)

        return {
            'message':  message,
            'error_message':  error_message,
            'attendee': attendee,
            'payment_method_val': payment_method,
            'promo_code': params.get('promo_code', ''),
            'logged_in_account': session.current_attendee_account(),
            'original_location': '../registration/register',
            'kiosk_mode': in_kiosk_mode,
            'logging_in': bool(login_email),
        }

    @public
    @check_atd
    def at_door_complete(self, session, id, message=''):
        attendee = session.attendee(id)
        return {
            'confirm_message': message,
            'attendee': attendee,
        }

    @public
    @check_atd
    def pay(self, session, id, message=''):
        attendee = session.attendee(id)
        if not attendee.amount_unpaid:
            if cherrypy.session.get('kiosk_mode'):
                raise HTTPRedirect('register?message={}', c.AT_DOOR_NOPAY_MSG)
            else:
                raise HTTPRedirect('at_door_complete?id={}&message={}', attendee.id, c.AT_DOOR_NOPAY_MSG)
        else:
            return {
                'message': message,
                'attendee': attendee,
            }

    @public
    @check_atd
    @ajax
    @credit_card
    def take_payment(self, session, id):
        attendee = session.attendee(id)
        receipt = session.get_receipt_by_model(attendee, create_if_none="DEFAULT")
        charge_desc = "{}: {}".format(attendee.full_name, receipt.charge_description_list)
        charge = TransactionRequest(session, receipt, receipt_email=attendee.email, description=charge_desc,
                                    account=next(iter(attendee.managers or []), None),)
        message = charge.prepare_payment()

        if message:
            return {'error': message}

        session.add_all(charge.get_receipt_items_to_add())
        session.commit()
        if cherrypy.session.get('kiosk_mode'):
            success_url = 'register?message={}'.format(c.AT_DOOR_PREPAID_MSG)
        else:
            success_url = 'at_door_complete?id={}&message={}'.format(attendee.id, c.AT_DOOR_PREPAID_MSG)
        return {'stripe_intent': charge.intent,
                'success_url': success_url}

    def comments(self, session, order='last_name'):
        return {
            'order': Order(order),
            'attendees': session.query(Attendee).filter(Attendee.comments != '').order_by(order).all()
        }

    def new(self, session, show_all='', message='', checked_in=''):
        if 'reg_station' not in cherrypy.session:
            raise HTTPRedirect('index?message={}', 'You must set your reg station number')

        if show_all:
            restrict_to = [Attendee.paid == c.NOT_PAID, Attendee.placeholder == False]  # noqa: E712
        else:
            restrict_to = [
                Attendee.paid != c.NEED_NOT_PAY, Attendee.registered > datetime.now(UTC) - timedelta(minutes=90)]

        return {
            'message':    message,
            'show_all':   show_all,
            'checked_in': checked_in,
            'recent':     session.query(Attendee).filter(Attendee.checked_in == None,  # noqa: E711
                                                         Attendee.first_name != '',
                                                         Attendee.badge_status.in_([c.NEW_STATUS, c.COMPLETED_STATUS]),
                                                         *restrict_to).order_by(Attendee.registered.desc()).all(),
        }  # noqa: E711

    @not_site_mappable
    def set_reg_station(self, reg_station_id='', message='', return_to='../registration/index'):
        from urllib.parse import unquote
        if not reg_station_id:
            message = "Please enter a number for this reg station"

        if not message and (not reg_station_id.isdigit() or
                            (reg_station_id.isdigit() and not (0 <= int(reg_station_id) < 1000))):
            message = "Reg station must be a positive integer between 0 and 1000"

        if not message:
            cherrypy.session['reg_station'] = int(reg_station_id)
            message = "Reg station number recorded"

        connect_char = '?'

        return_to = unquote(return_to)
        if '?' in return_to:
            connect_char = '&'

        raise HTTPRedirect(f'{return_to}{connect_char}message={message}')

    def update_printers(self, session, reg_station_id='', **params):
        if not reg_station_id:
            reg_station_id = cherrypy.session.get('reg_station')

        if not reg_station_id:
            raise HTTPRedirect("index?message={}", "No reg station ID set!")

        reg_station_id = int(reg_station_id)
        cherrypy.session['reg_station'] = reg_station_id

        if not params.get('printer_id'):
            raise HTTPRedirect("index?message={}", "Please include a printer ID.")

        workstation_assignment = session.query(WorkstationAssignment).filter_by(reg_station_id=reg_station_id).first()

        if not workstation_assignment:
            workstation_assignment = WorkstationAssignment(reg_station_id=reg_station_id)
            session.add(workstation_assignment)

        workstation_assignment.printer_id = params.get('printer_id', '')
        workstation_assignment.minor_printer_id = params.get('minor_printer_id', '')

        raise HTTPRedirect("index?message=Printer IDs set!")

    @ajax
    def mark_as_paid(self, session, id, payment_method):
        if not cherrypy.session.get('reg_station'):
            return {'success': False, 'message': 'You must set a workstation ID to take payments.'}

        pickup_group = None

        try:
            attendee = session.attendee(id)
            attendees = [attendee]
        except NoResultFound:
            pickup_group = session.badge_pickup_group(id)

        if pickup_group:
            attendees = pickup_group.check_inable_attendees

        for attendee in attendees:
            receipt = session.get_receipt_by_model(attendee, create_if_none="DEFAULT")
            if receipt.current_amount_owed:
                if attendee.paid in [c.NOT_PAID, c.PENDING]:
                    attendee.paid = c.HAS_PAID
                if int(payment_method) == c.STRIPE_ERROR:
                    desc = f"Automated message: Stripe payment manually verified by {AdminAccount.admin_name()}."
                else:
                    desc = f"At-door marked as paid by {AdminAccount.admin_name()}"

                receipt_manager = ReceiptManager(receipt)
                error = receipt_manager.create_payment_transaction(desc, amount=receipt.current_amount_owed,
                                                                   method=payment_method)
                if error:
                    session.rollback()
                    return {'success': False, 'message': error}
                session.add_all(receipt_manager.items_to_add)
                attendee.reg_station = cherrypy.session.get('reg_station')
                session.commit()
                session.check_receipt_closed(receipt)
        return {
            'success': True,
            'message': 'Attendee{} marked as paid.'.format('s' if pickup_group else ''),
            'id': attendee.id
            }

    @ajax
    @credit_card
    def manual_reg_charge(self, session, id):
        attendee = session.attendee(id)
        receipt = session.get_receipt_by_model(attendee, create_if_none="DEFAULT")
        charge_desc = "{}: {}".format(attendee.full_name, receipt.charge_description_list)
        charge = TransactionRequest(session, receipt, receipt_email=attendee.email, description=charge_desc,
                                    account=next(iter(attendee.managers or []), None))

        message = charge.prepare_payment(payment_method=c.MANUAL)
        if message:
            return {'error': message}

        session.add_all(charge.get_receipt_items_to_add())
        session.commit()
        return {'stripe_intent': charge.intent, 'success_url': ''}

    @check_for_encrypted_badge_num
    @csrf_protected
    def new_checkin(self, session, message='', **params):
        id = params.get('id', None)

        if id in [None, '', 'None']:
            attendee = Attendee()
        else:
            attendee = session.attendee(id)

        forms = load_forms(params, attendee, ['CheckInForm'])

        for form in forms.values():
            form.populate_obj(attendee, is_admin=True)

        checked_in = ''
        if 'reg_station' not in cherrypy.session:
            raise HTTPRedirect('index?message={}', 'You must set your reg station number')

        session.commit()
        attendee.check_in()
        attendee.reg_station = cherrypy.session.get('reg_station')
        message = '{a.full_name} checked in as {a.badge}{a.accoutrements}'.format(a=attendee)
        checked_in = attendee.id

        raise HTTPRedirect('new?message={}&checked_in={}', message, checked_in)

    @public
    def arbitrary_charge_form(self, message='', amount=None, description='', sale_id=None):
        raise HTTPRedirect('../merch_admin/arbitrary_charge_form')

    def reg_take_report(self, session, **params):
        if params:
            start = c.EVENT_TIMEZONE.localize(
                datetime.strptime('{startday} {starthour}:{startminute}'.format(**params), '%Y-%m-%d %H:%M'))
            end = c.EVENT_TIMEZONE.localize(
                datetime.strptime('{endday} {endhour}:{endminute}'.format(**params), '%Y-%m-%d %H:%M'))

            sales = session.query(Sale).filter(
                Sale.reg_station == params['reg_station'], Sale.when > start, Sale.when <= end).all()

            attendees = session.query(Attendee).filter(
                Attendee.reg_station == params['reg_station'], Attendee.amount_paid > 0,
                Attendee.registered > start, Attendee.registered <= end).all()

            params['sales'] = sales
            params['attendees'] = attendees
            params['total_cash'] = \
                sum((a.amount_paid / 100) for a in attendees if a.payment_method == c.CASH) \
                + sum(s.cash for s in sales if s.payment_method == c.CASH)
            params['total_credit'] = \
                sum((a.amount_paid / 100) for a in attendees if a.payment_method in [c.STRIPE, c.SQUARE, c.MANUAL]) \
                + sum(s.cash for s in sales if s.payment_method == c.CREDIT)
        else:
            params['endday'] = localized_now().strftime('%Y-%m-%d')
            params['endhour'] = localized_now().strftime('%H')
            params['endminute'] = localized_now().strftime('%M')

        # list all reg stations associated with attendees and sales
        stations_attendees = session.query(Attendee.reg_station).filter(
            Attendee.reg_station != None, Attendee.reg_station > 0)  # noqa: E711

        stations_sales = session.query(Sale.reg_station).filter(
            Sale.reg_station != None, Sale.reg_station > 0)  # noqa: E711

        stations = [r for (r,) in stations_attendees.union(stations_sales).distinct().order_by(Attendee.reg_station)]
        params['reg_stations'] = stations
        params.setdefault('reg_station', stations[0] if stations else 0)
        return params

    def undo_new_checkin(self, session, id):
        attendee = session.attendee(id, allow_invalid=True)
        if attendee.group:
            session.add(Attendee(
                group=attendee.group,
                paid=c.PAID_BY_GROUP,
                badge_type=attendee.badge_type,
                ribbon=attendee.ribbon))
        attendee.badge_num = None
        attendee.checked_in = attendee.group = None
        raise HTTPRedirect('new?message={}', 'Attendee un-checked-in')

    def feed(self, session, tracking_type='action', message='', page='1', what='', action='', **params):
        filters = []
        or_filters = []

        if tracking_type == 'report':
            model = ReportTracking
        elif tracking_type == 'pageview':
            model = PageViewTracking
        elif tracking_type == 'access':
            model = AccessTracking
        elif tracking_type == 'action':
            model = Tracking

        feed = session.query(model).filter(*filters).order_by(model.when.desc())
        what = what.strip()
        who = params.get('admin_who', '') or params.get('nonadmin_who', '')
        if who:
            feed = feed.filter_by(who=who)
        if what:
            like = '%' + what + '%'  # SQLAlchemy 2.0 introduces icontains
            if tracking_type != 'access':
                or_filters = [model.page.ilike(like)]
            if tracking_type not in ['access', 'report']:
                or_filters.append(model.which.ilike(like))
            if tracking_type == 'action':
                or_filters.append(model.data.ilike(like))

            if or_filters:
                feed = feed.filter(or_(*or_filters))
        if action:
            feed = feed.filter_by(action=action)

        nonadmin_who_opts = ['non-admin'] + [who for [who] in session.query(model.who).filter(model.who.contains('@')
                                                                                              ).distinct().order_by(model.who)]

        return {
            'message': message,
            'tracking_type': tracking_type,
            'who': who,
            'what': what,
            'page': page,
            'action': action,
            'count': feed.limit(10000).count(),
            'feed': get_page(page, feed),
            'action_opts': c.TRACKING_OPTS,
            'nonadmin_who_opts': nonadmin_who_opts,
            'admin_who_opts': [who for [who] in session.query(model.who).filter(~model.who.in_(nonadmin_who_opts)
                                                                                ).distinct().order_by(model.who)],
        }

    @csrf_protected
    def undo_delete(self, session, id, message='', page='1', who='', what='', action=''):
        if cherrypy.request.method == "POST":
            model_class = None
            tracked_delete = session.get(Tracking, id)
            if tracked_delete.action != c.DELETED:
                message = 'Only a delete can be undone'
            else:
                model_class = Session.resolve_model(tracked_delete.model)

            if model_class:
                params = json.loads(tracked_delete.snapshot)
                model_id = params.get('id').strip()
                if model_id:
                    existing_model = session.get(model_class, model_id)
                    if existing_model:
                        message = '{} has already been undeleted'.format(tracked_delete.which)
                    else:
                        model = model_class(id=model_id).apply(params, restricted=False)
                else:
                    model = model_class().apply(params, restricted=False)

                if not message:
                    session.add(model)
                    message = 'Successfully undeleted {}'.format(tracked_delete.which)
            else:
                message = 'Could not resolve {}'.format(tracked_delete.model)

        raise HTTPRedirect('feed?page={}&who={}&what={}&action={}&message={}', page, who, what, action, message)

    def staffers(self, session, message='', order='first_name'):
        staffers = session.staffers().all()
        return {
            'order': Order(order),
            'message': message,
            'taken_hours': sum([s.weighted_hours - s.nonshift_minutes / 60 for s in staffers], 0.0),
            'total_hours': sum([j.weighted_hours * j.slots for j in session.query(Job).all()], 0.0),
            'staffers': sorted(staffers, reverse=order.startswith('-'), key=lambda s: getattr(s, order.lstrip('-')))
        }

    def review(self, session):
        return {'attendees': session.query(Attendee)
                                    .filter(Attendee.for_review != '')
                                    .order_by(Attendee.full_name).all()}

    @site_mappable
    def discount(self, session, message='', **params):
        attendee = session.attendee(params)
        if 'first_name' in params:
            try:
                if not attendee.first_name or not attendee.last_name:
                    message = 'First and Last Name are required'
                elif attendee.overridden_price < 0:
                    message = 'Non-Negative Discounted Price is required'
                elif attendee.overridden_price > c.BADGE_PRICE:
                    message = 'You cannot create a discounted badge that costs more than the regular price!'
                elif attendee.overridden_price == 0:
                    attendee.paid = c.NEED_NOT_PAY
                    attendee.overridden_price = c.BADGE_PRICE
            except TypeError:
                message = 'Discounted Price is required'

            if not message:
                session.add(attendee)
                attendee.placeholder = True
                attendee.badge_type = c.ATTENDEE_BADGE
                raise HTTPRedirect('../preregistration/confirm?id={}', attendee.id)

        return {'message': message}

    def inactive(self, session):
        return {
            'attendees': session.query(Attendee)
                                .filter(~Attendee.badge_status.in_([c.NEW_STATUS, c.COMPLETED_STATUS]))
                                .order_by(Attendee.badge_status, Attendee.full_name).all()
        }

    @public
    def stats(self):
        cherrypy.response.headers["Access-Control-Allow-Origin"] = "*"
        return json.dumps({
            'badges_sold': c.BADGES_SOLD,
            'remaining_badges': c.REMAINING_BADGES,
            'badges_price': c.BADGE_PRICE,
            'server_current_timestamp': int(datetime.now(UTC).timestamp()),
            'warn_if_server_browser_time_mismatch': c.WARN_IF_SERVER_BROWSER_TIME_MISMATCH
        })

    @public
    def price(self):
        cherrypy.response.headers["Access-Control-Allow-Origin"] = "*"
        return json.dumps({
            'badges_price': c.BADGE_PRICE
        })

    @log_pageview
    @attendee_view
    @cherrypy.expose(['attendee_data'])
    def attendee_form(self, session, message='', tab_view=None, **params):
        attendee = load_attendee(session, params)

        if attendee.is_new and not c.CURRENT_ADMIN['can_create_badges']:
            return "<div id='attendeeData' style='padding: 10px;'> You do not have permission to create badges.</div>"

        forms = load_forms(params, attendee, ['PersonalInfo', 'AdminBadgeExtras', 'AdminConsents', 'AdminStaffingInfo',
                                              'AdminBadgeFlags', 'BadgeAdminNotes', 'OtherInfo'])

        if cherrypy.request.method == 'POST':
            for form in forms.values():
                form.populate_obj(attendee, is_admin=True)

        return_dict = {
            'message': message,
            'attendee': attendee,
            'forms': forms,
            'tab_view': tab_view,
            'group_opts': session.query(Group.id, Group.name).order_by(Group.name).all(),
        }

        if 'attendee_data' in cherrypy.url():
            return render('registration/attendee_data.html', return_dict)
        else:
            return return_dict

    @log_pageview
    @attendee_view
    def attendee_history(self, session, id, **params):
        attendee = session.attendee(id, allow_invalid=True)

        return {
            'attendee': attendee,
            # Not the links search the full History page runs: that scans the whole tracking table
            'changes': session.query(Tracking).filter(Tracking.model == 'Attendee', Tracking.fk_id == id
                                                      ).order_by(Tracking.when).all(),
            'full_history_url': '../registration/history?id={}'.format(id),
            'pageviews': session.query(PageViewTracking).filter(PageViewTracking.which == repr(attendee)
                                                                ).order_by(PageViewTracking.when).all(),
        }

    @log_pageview
    @attendee_view
    def attendee_emails(self, session, id, **params):
        attendee = session.attendee(id, allow_invalid=True)

        return {
            'attendee': attendee,
            'emails': session.query(Email).filter(Email.model == 'Attendee',
                                                  Email.fk_id == id).order_by(Email.generated).all(),
        }

    @attendee_view
    @cherrypy.expose(['shifts'])
    def attendee_shifts(self, session, id, **params):
        attendee = session.query(Attendee).filter(Attendee.id == id).options(
            joinedload(Attendee.shifts),
            selectinload(Attendee.dept_membership_requests),
            selectinload(Attendee.dept_memberships_with_dept_role)).first()
        attrs = Shift.to_dict_default_attrs + ['worked_label']

        return_dict = {
            'attendee': attendee,
            'message': params.get('message', ''),
            'shifts': {s.id: s.to_dict(attrs) for s in attendee.shifts},
            'jobs': [
                (job.id, '({}) [{}] {}'.format(job.timespan(show_date=True), job.department_name, job.name))
                for job in attendee.available_jobs
                if job.start_time + timedelta(minutes=job.duration + 120) > localized_now()],
        }

        if 'attendee_shifts' in cherrypy.url():
            return return_dict
        else:
            return render('registration/shifts.html', return_dict)

    @attendee_view
    @cherrypy.expose(['watchlist'])
    def attendee_watchlist(self, session, id, **params):
        attendee = session.attendee(id, allow_invalid=True)
        return_dict = {
            'attendee': attendee,
            'active_entries': session.guess_attendee_watchentry(attendee, active=True),
            'inactive_entries': session.guess_attendee_watchentry(attendee, active=False),
        }

        if 'attendee_watchlist' in cherrypy.url():
            return return_dict
        else:
            return render('registration/watchlist.html', return_dict)

    @ajax
    @attendee_view
    def update_attendee(self, session, message='', success=False, **params):
        attendee = load_attendee(session, params)
        if attendee.is_new and not c.CURRENT_ADMIN['can_create_badges']:
            message = "You do not have permission to create badges."

        if cherrypy.request.method == 'POST' and not message:
            message = save_attendee(session, attendee, params)

        if not message:
            success = True
            message = '{} has been saved'.format(attendee.full_name)

            if attendee.is_new and c.ADMIN_BADGES_NEED_APPROVAL and not session.current_admin_account().full_registration_admin:
                attendee.badge_status = c.PENDING_STATUS
                message += ' as a pending badge'
            elif attendee.create_account and not attendee.managers:
                create_new_account(session, attendee)

            session.add(attendee)
            session.commit()

        return {
            'success': success,
            'message': message,
            'id': attendee.id,
        }

    def pending_badges(self, session, message=''):
        return {
            'pending_badges': session.query(Attendee)
            .filter_by(badge_status=c.PENDING_STATUS).filter(Attendee.paid != c.PENDING),
            'message': message,
        }

    @ajax
    def approve_badge(self, session, id):
        attendee = session.attendee(id)
        attendee.badge_status = c.NEW_STATUS
        session.add(attendee)
        session.commit()

        return {'added': id}
    
    def update_problem_names(self, session, new_file=None, message=''):        
        if cherrypy.request.method == "POST":
            if not new_file:
                message = "Please upload a new file for matching badge names against."
            else:
                file_loc = os.path.join(c.UPLOADED_FILES_DIR, 'problem_names.csv')
                with open(file_loc, 'wb') as f:
                    shutil.copyfileobj(new_file.file, f)
                
                message = c.update_name_problems() or "File uploaded!"
        
        file_loc = os.path.join(c.UPLOADED_FILES_DIR, 'problem_names.csv')
        file_exists = os.path.isfile(file_loc)

        return {
            'message': message,
            'file_exists': file_exists,
            }

    def download_problem_names(self, session):
        try:
            return serve_file(
                os.path.join(c.UPLOADED_FILES_DIR, 'problem_names.csv'),
                disposition="attachment",
                name=f'problem_names{datetime.now().strftime("%Y%m%d")}.csv',
                content_type='application/csv')
        except FileNotFoundError:
            raise HTTPRedirect(f'update_problem_names?message={"File not found!"}')

    def printed_name_problems(self, session):
        problem_name_ids = c.REDIS_STORE.smembers(c.REDIS_PREFIX + 'problem_name_ids')
        attendees = session.query(Attendee).filter(Attendee.id.in_(problem_name_ids))

        return {
            'attendees': attendees,
            'word_matches': {key: json.loads(val) for key, val in
                             c.REDIS_STORE.hgetall(c.REDIS_PREFIX + 'word_matches').items()},
            'origin_words': {key: json.loads(val) for key, val in
                             c.REDIS_STORE.hgetall(c.REDIS_PREFIX + 'origin_words').items()},
        }
