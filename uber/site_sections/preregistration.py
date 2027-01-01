import contextlib
import json
import math
import six
import uuid
import logging
from datetime import datetime, timedelta
from functools import wraps
from pytz import UTC
from uuid import uuid4

import bcrypt
import cherrypy
import secrets
from collections import defaultdict
from sqlalchemy import func, or_
from sqlalchemy.orm import selectinload, joinedload, make_transient
from sqlalchemy.orm.exc import NoResultFound

from uber.email import EmailService
from uber.auth import OIDC
from uber.config import c
from uber.custom_tags import email_only, readable_join
from uber.decorators import ajax, ajax_gettable, all_renderable, credit_card, csrf_protected, id_required, log_pageview, \
    redirect_if_at_con_to_kiosk, render, requires_account
from uber.errors import HTTPRedirect
from uber.forms import load_forms
from uber.models import Attendee, AttendeeAccount, Attraction, BadgePickupGroup, BadgeWaitlistSignup, Email, Group, PromoCode, \
    PromoCodeGroup, PasswordReset, ReceiptItem, ReceiptTransaction, Tracking
from uber.utils import add_opt, remove_opt, check, localized_now, normalize_email, normalize_email_legacy, valid_email, \
    valid_password, SignNowRequest, validate_model, create_new_hash, get_age_conf_from_birthday, get_age_from_birthday, RegistrationCode
from uber.site_sections.hotel_lottery import release_badge_from_hotel
from uber.payments import PreregCart, TransactionRequest, ReceiptManager, RefundRequest
from uber.tasks.redis import check_task_progress

log = logging.getLogger(__name__)


def check_if_can_reg(is_dealer_reg=False):
    if c.DEV_BOX:
        pass  # Don't redirect to any of the pages below.
    elif is_dealer_reg and not c.DEALER_REG_OPEN:
        if c.AFTER_DEALER_REG_START:
            return render('static_views/dealer_reg_closed.html')
        else:
            return render('static_views/dealer_reg_not_open.html')
    elif not c.ATTENDEE_BADGE_AVAILABLE:
        return render('static_views/prereg_soldout.html')
    elif c.BEFORE_PREREG_OPEN and not is_dealer_reg:
        return render('static_views/prereg_not_yet_open.html')
    elif c.AFTER_PREREG_TAKEDOWN and not c.AT_THE_CON:
        return render('static_views/prereg_closed.html')


def check_post_con(klass):
    def wrapper(func):
        @wraps(func)
        def wrapped(self, *args, **kwargs):
            if c.POST_CON:
                return render('static_views/post_con.html')
            else:
                return func(self, *args, **kwargs)
        return wrapped

    for name in dir(klass):
        method = getattr(klass, name)
        if not name.startswith('_') and hasattr(method, '__call__'):
            setattr(klass, name, wrapper(method))
    return klass


def check_waitlist_access(allow_after_end=False):
    if not c.BADGE_WAITLIST_ENABLED:
        return f"{c.EVENT_NAME} does not have a badge waitlist."
    if c.BEFORE_BADGE_WAITLIST_START:
        return "The badge waitlist is not open yet."
    if not allow_after_end and c.AFTER_BADGE_WAITLIST_END:
        return "Unfortunately, signups for the badge waitlist are now closed."
    if c.AFTER_BADGE_WAITLIST_CLOSED:
        return "Unfortunately, the badge waitlist is now closed."


def _waitlist_person(signup):
    return ((signup.first_name or '').strip().lower(), (signup.last_name or '').strip().lower(), signup.birthdate)


def _add_promo_code(session, attendee, submitted_promo_code):
    if attendee.promo_code and submitted_promo_code != attendee.promo_code_code:
        attendee.promo_code = None
    if c.BADGE_PROMO_CODES_ENABLED and submitted_promo_code:
        if session.lookup_registration_code(submitted_promo_code, PromoCodeGroup):
            PreregCart.universal_promo_codes[attendee.id] = submitted_promo_code
        session.add_promo_code_to_attendee(attendee, submitted_promo_code)


def _cart_edit_hint(attendee):
    return f" Please click 'Edit' next to {attendee.full_name}'s registration to fix any issues."


def _merch_change_error(session, form, attendee, check_stock=True):
    """Return why this non-admin submit may not set the attendee's amount_extra, or '' when it may.

    Call it before populating the attendee. It runs the BadgeExtras amount_extra validators that purchase_upgrades
    runs; the page validates the other fields before submit. Carts pass check_stock=False and count stock once for
    every badge in the cart.
    """
    price = form.amount_extra.data
    if not attendee.is_new and price == attendee.amount_extra:
        return ''

    # Not validate_model: its model checks open a second Session() for promo codes, and only these errors are read.
    form.is_admin = False
    form.model = attendee
    checks = (form.field_validation.get_validations_by_field('amount_extra')
              + form.new_or_changed.get_validations_by_field('amount_extra'))
    form.amount_extra.validate(form, extra_validators=checks)

    message = ' '.join(map(str, form.amount_extra.errors))
    if message or not check_stock:
        return message
    return _merch_stock_error(session, [(attendee, price)])


def _merch_stock_error(session, purchases, name_badge=False):
    """Return a sold-out error if (attendee, price) purchases would oversell a stocked kick-in level, or ''.

    Holders are counted live in the caller's transaction, uncached. This is not a lock; buyers who commit in the
    same few milliseconds can both pass, so a rush may oversell by a few units. Carts pass name_badge so the
    error says which badge to edit.
    """
    buyers = defaultdict(list)
    for attendee, price in purchases:
        if price and c.merch_tier_stock(price) is not None:
            buyers[price].append(attendee)

    for price, attendees in buyers.items():
        held = c.merch_tier_live_count(price, session, exclude_ids=[attendee.id for attendee in attendees])
        if held + len(attendees) > c.merch_tier_stock(price):
            message = "The upgrade you have selected is sold out."
            if name_badge:
                message += _cart_edit_hint(attendees[0])
            return message
    return ''


def _free_cart_merch_error(session, cart):
    """Return why a $0 cart's merch may not be sold, or ''. A $0 checkout skips prereg_payment's re-check."""
    merch_purchases = []
    for attendee in cart.attendees:
        form = load_forms({}, attendee, ['BadgeExtras'], checkboxes_present=False)['badge_extras']
        message = _merch_change_error(session, form, attendee, check_stock=False)
        if message:
            return message + _cart_edit_hint(attendee)
        merch_purchases.append((attendee, attendee.amount_extra))

    return _merch_stock_error(session, merch_purchases, name_badge=True)


def update_prereg_cart(session):
    pending_preregs = PreregCart.pending_preregs.copy()
    for id in pending_preregs:
        existing_model = session.get(Attendee, id)
        if not existing_model:
            existing_model = session.get(Group, id)
        if existing_model:
            receipt = session.refresh_receipt_and_model(existing_model, is_prereg=True)
            if receipt and (receipt.current_amount_owed or not receipt.payment_total):
                PreregCart.unpaid_preregs[id] = PreregCart.pending_preregs[id]
            elif receipt:
                PreregCart.paid_preregs.append(PreregCart.pending_preregs[id])
        PreregCart.pending_preregs.pop(id)


def check_account(session, email, password, confirm_password, skip_if_logged_in=True,
                  update_password=True, old_email=None):
    logged_in_account = session.current_attendee_account()
    if logged_in_account and skip_if_logged_in:
        return

    if email and valid_email(email):
        return valid_email(email)

    super_normalized_old_email = normalize_email_legacy(normalize_email(old_email)) if old_email else ''

    existing_account = session.query(AttendeeAccount).filter_by(normalized_email=normalize_email_legacy(email)).first()
    if existing_account and (old_email
                             and normalize_email_legacy(
                                 normalize_email(existing_account.email)) != super_normalized_old_email
                             or not old_email and not logged_in_account):
        return "There's already an account with that email address."
    elif existing_account and logged_in_account and \
            logged_in_account.normalized_email != existing_account.normalized_email:
        return "You cannot reset someone's password while logged in as someone else."

    if update_password:
        if password and password != confirm_password:
            return 'Password confirmation does not match.'

        return valid_password(password)


def set_up_new_account(session, attendee, email=None):
    # Even if we have c.ONE_MANAGER_PER_BADGE set, this function should avoid clearing old accounts
    # That way, if an attendee grants an account but typos the email, the badge doesn't go into limbo

    email = email or attendee.email
    token = secrets.token_urlsafe(64)
    account = session.query(AttendeeAccount).filter_by(normalized_email=normalize_email_legacy(email)).first()
    if not account:
        account = session.create_attendee_account(email)
        session.add_attendee_to_account(attendee, account)

        if c.LOCAL_ACCOUNTS_DISABLED:
            OIDC.send_claim_token(session, account)

    if not account.is_sso_account:
        if account.password_reset:
            session.delete(account.password_reset)
            session.commit()
        session.add(PasswordReset(attendee_account=account, hashed=token))

        EmailService.queue_email(session, 'local_account_setup', account,
                                 data={'attendee': attendee, 'account_email': email, 'token': token},
                                 replace_unsent=True)


# These belong to the person, not the badge.
PERSONAL_ATTRS_NOT_TRANSFERRED = ['hotel_first_name', 'hotel_last_name',
                                  'address1', 'address2', 'city', 'region', 'country']


def _can_transfer_now(attendee):
    # A live room can't be left on an invalid badge, even when an admin forced transferability.
    return attendee.is_transferable and not any(ra.is_released for ra in attendee.active_room_assignments)


def _require_transferable(attendee):
    if _can_transfer_now(attendee):
        return
    message = 'This badge is not transferable.'
    if attendee.transfer_needs_action:
        message = f'Before you can transfer this badge, please {readable_join(attendee.transferable_actions)}.'
    raise HTTPRedirect('../landing/index?message={}', message)


@all_renderable(public=True)
@check_post_con
class Root:
    def _get_unsaved(self, id, cart=None, if_not_found=None):
        """
        if_not_found:  pass in an HTTPRedirect() class to raise if the unsaved attendee is not found.
                       by default we will redirect to the index page
        """
        if not cart:
            cart = PreregCart.unpaid_preregs
        if id in cart:
            return PreregCart.from_sessionized(cart[id])
        else:
            if cart == PreregCart.unpaid_preregs:
                raise HTTPRedirect('form?message={}', 'That preregistration expired or has already been finalized.')
            elif cart == PreregCart.pending_dealers:
                raise HTTPRedirect('dealer_registration?message={}',
                                   'That application expired or has already been finalized.')
            raise HTTPRedirect('index') if if_not_found is None else if_not_found

    def _get_attendee_or_group(self, params):
        if 'attendee_id' in params:
            return self._get_unsaved(params['attendee_id']), None
        elif 'group_id' in params:
            group = self._get_unsaved(params['group_id'], PreregCart.pending_dealers)
            if not group.attendees:
                raise HTTPRedirect('form?dealer_id={}&message={}', group.id,
                                   "We couldn't find your personal information, please enter it below.")
            return group.attendees[0], group
        else:
            raise HTTPRedirect('index')

    @requires_account()
    def kiosk(self):
        """
        Landing page for kiosk laptops, this should redirect to whichever page we want at-the-door laptop kiosks
        to land on.  The reason this is a redirect is that at-the-door laptops might be imaged and hard to change
        their default landing page.  If sysadmins want to change the landing page, they can do it here.
        """
        raise HTTPRedirect(c.KIOSK_REDIRECT_URL)

    def check_prereg(self):
        return json.dumps({
            'force_refresh': not c.AT_THE_CON and (c.AFTER_PREREG_TAKEDOWN or not c.ATTENDEE_BADGE_AVAILABLE)})

    def check_if_preregistered(self, session, message='', **params):
        if 'email' in params:
            attendee = session.query(Attendee).filter(func.lower(Attendee.email) == func.lower(params['email']),
                                                      Attendee.is_valid == True).first()
            message = 'Thank you! You will receive a confirmation email if ' \
                'you are registered for {}.'.format(c.EVENT_NAME_AND_YEAR)

            subject = c.EVENT_NAME_AND_YEAR + ' Registration Confirmation'

            if attendee:
                last_email = (session.query(Email)
                                     .filter_by(to=attendee.email, subject=subject)
                                     .first())
                if not last_email or last_email.generated < (localized_now() - timedelta(days=7)):
                    EmailService.queue_email(session, 'prereg_check', attendee, replace_unsent=True)
                    
        return {'message': message}

    @requires_account()
    def index(self, session, message='', account_email='', account_password='', **params):
        errors = check_if_can_reg()
        if errors:
            return errors

        update_prereg_cart(session)

        if not PreregCart.unpaid_preregs:
            raise HTTPRedirect('form?message={}', message) if message else HTTPRedirect('form')
        else:
            cart = PreregCart(list(PreregCart.unpaid_preregs.values()))
            cart.set_total_cost()
            promo_code_discounts = defaultdict(list)
            promo_code_warnings = defaultdict(list)
            age_discounts = {}
            for attendee in cart.attendees:
                if attendee.promo_code:
                    real_code = session.query(PromoCode).filter_by(code=attendee.promo_code.code).first()
                    if real_code and real_code.group:
                        attendee.promo_group_name = real_code.group.name

                age_discount = ReceiptManager.check_age_discount(attendee, None, '')
                if age_discount:
                    age_discounts[attendee.id] = age_discount.discount_str
                
                promo_code_discount_objs = ReceiptManager.check_promo_code_discounts(attendee, None, '')
                for discount in promo_code_discount_objs:
                    if discount.discount_str:
                        promo_code_discounts[attendee.id].append(discount.discount_str)
                    if discount.unused_warning(attendee):
                        promo_code_warnings[attendee.id].append(discount.unused_warning(attendee))

            return {
                'logged_in_account': session.current_attendee_account(),
                'is_prereg_dealer': False,
                'message': message,
                'cart': cart,
                'promo_code_discounts': promo_code_discounts,
                'promo_code_warnings': promo_code_warnings,
                'age_discounts': age_discounts,
                'account_email': account_email or cart.attendees[0].email,
                'account_password': account_password,
            }

    @requires_account(Attendee)
    def reapply(self, session, id, **params):
        errors = check_if_can_reg(is_dealer_reg=True)
        if errors:
            return errors
        
        cherrypy.session['imported_attendee_ids'] = {}
        for key in PreregCart.session_keys:
            cherrypy.session.pop(key)

        old_attendee = session.attendee(id)
        old_attendee_dict = old_attendee.to_dict(c.UNTRANSFERABLE_ATTRS)
        del old_attendee_dict['id']
        new_attendee = Attendee(**old_attendee_dict)
        new_attendee.badge_type = c.PSEUDO_DEALER_BADGE

        old_group = session.group(old_attendee.group.id)
        old_group_dict = old_group.to_dict(c.GROUP_REAPPLY_ATTRS)
        del old_group_dict['id']
        new_group = Group(**old_group_dict)

        new_attendee.group_id = new_group.id
        new_group.is_dealer = True
        new_group.attendees = [new_attendee]

        cherrypy.session.setdefault('imported_attendee_ids', {})[new_attendee.id] = id

        PreregCart.pending_dealers[new_group.id] = PreregCart.to_sessionized(new_group,
                                                                             badge_count=old_group.badges_purchased)
        raise HTTPRedirect("dealer_registration?edit_id={}&repurchase=1", new_group.id)

    @requires_account(Attendee)
    def repurchase(self, session, id, skip_confirm=False, **params):
        errors = check_if_can_reg()
        if errors:
            return errors
        if skip_confirm or 'csrf_token' in params:
            old_attendee = session.attendee(id)
            old_attendee_dict = old_attendee.to_dict(c.UNTRANSFERABLE_ATTRS)
            del old_attendee_dict['id']

            new_attendee = Attendee(**old_attendee_dict)

            if old_attendee.promo_code and not old_attendee.promo_code.is_expired:
                unpaid_uses_count = PreregCart.get_unpaid_promo_code_uses_count(old_attendee.promo_code.id, new_attendee.id)
                
                if old_attendee.promo_code.is_unlimited or (old_attendee.promo_code.uses_remaining - unpaid_uses_count) > 0:
                    new_attendee.promo_code = old_attendee.promo_code
            
            if old_attendee.badge_type in c.BADGE_TYPE_PRICES and old_attendee.badge_type not in c.SOLD_OUT_BADGE_TYPES:
                new_attendee.badge_type = old_attendee.badge_type
                new_attendee.shirt = old_attendee.shirt
            elif (old_attendee.badge_type == c.ONE_DAY_BADGE or old_attendee.is_presold_oneday
                    ) and old_attendee.badge_type not in c.SOLD_OUT_BADGE_TYPES:
                new_attendee.badge_type = old_attendee.badge_type

            cherrypy.session.setdefault('imported_attendee_ids', {})[new_attendee.id] = id

            PreregCart.unpaid_preregs[new_attendee.id] = PreregCart.to_sessionized(new_attendee)
            Tracking.track(session, c.UNPAID_PREREG, new_attendee)
            raise HTTPRedirect("form?edit_id={}&repurchase=1", new_attendee.id)
        return {
            'id': id
        }
    
    @requires_account()
    def cancel_repurchase(self, session, **params):
        PreregCart.unpaid_preregs.clear()
        if c.ATTENDEE_ACCOUNTS_ENABLED:
            raise HTTPRedirect('homepage?message={}', "Registration cancelled.")
        raise HTTPRedirect('../landing/index?message={}', "Registration cancelled.")

    @requires_account(BadgeWaitlistSignup)
    def waitlist_purchase(self, session, message='', **params):
        access_message = check_waitlist_access(allow_after_end=True)
        if access_message:
            redirect = 'homepage' if c.ATTENDEE_ACCOUNTS_ENABLED else '../landing/index'
            raise HTTPRedirect('{}?message={}', redirect, access_message)

        account = None
        signups = None
        if c.ATTENDEE_ACCOUNTS_ENABLED:
            account = session.current_attendee_account()
        
        if 'id' in params:
            signup = session.get(BadgeWaitlistSignup, params['id'])
            if not signup:
                message = "Waitlist signup not found!"
            else:
                message = signup.cannot_purchase_reason

            if not message:
                signups = [signup]
        elif account:
            signups = account.offered_waitlist_signups
            if not signups:
                message = "You have no badges from the waitlist currently available for purchase."
        else:
            message = "Missing waitlist signup ID."

        if message and not signups:
            redirect = 'homepage' if c.ATTENDEE_ACCOUNTS_ENABLED else '../landing/index'
            raise HTTPRedirect('{}?message={}', redirect, message)

        return {
                'signups': signups,
                'message': message,
                'logged_in_account': account,
            }

    @ajax
    @credit_card
    @requires_account()
    def purchase_waitlist_signups(self, session, signup_ids, **params):
        access_message = check_waitlist_access(allow_after_end=True)
        if access_message:
            return {'error': access_message}

        signup_errors = []
        new_badges = []
        receipts = []
        purchaser = None
        fallback_purchaser = None
        account = None
        pickup_group_id = None

        if c.ATTENDEE_ACCOUNTS_ENABLED:
            account = session.current_attendee_account()

        signup_id_list = signup_ids.split(',')
        multi_signup = len(signup_id_list) > 1

        selected_signups = dict(session.query(BadgeWaitlistSignup.id, BadgeWaitlistSignup).filter(BadgeWaitlistSignup.id.in_(signup_id_list)))

        if account and not account.valid_adults:
            if BadgeWaitlistSignup.signups_need_accompanying_adult(selected_signups.values()):
                return {'error': f"You cannot purchase a badge under {c.ACCOMPANYING_ADULT_AGE} without an adult."}

        for signup_id in signup_id_list:
            signup_error = ''
            signup = selected_signups.get(signup_id, None)
            if not signup:
                signup_error = "Waitlist signup not found."
            elif account and signup.attendee_account != account:
                signup_error = "This waitlist signup is not under your account."
            else:
                signup_error = signup.cannot_purchase_reason

            if signup_error:
                if multi_signup and signup:
                    signup_errors.append(f"{signup.full_name} - {signup_error.lower()}")
                else:
                    signup_errors.append(signup_error)
            else:
                if signup.attendee:
                    new_badge = signup.attendee
                else:
                    signup_dict = signup.to_dict(c.UNTRANSFERABLE_ATTRS)
                    del signup_dict['id']
                    new_badge = Attendee(**signup_dict)
                    new_badge.badge_status = c.PENDING_STATUS
                    new_badge.paid = c.PENDING
                    new_badge.badge_type = signup.waitlist_type
                    new_badge.placeholder = True
                    signup.attendee_id = new_badge.id

                    if c.ATTENDEE_ACCOUNTS_ENABLED:
                        session.add_attendee_to_account(new_badge, account)

                if not purchaser and new_badge.age_now_or_at_con >= 18:
                    purchaser = new_badge
                elif not fallback_purchaser:
                    fallback_purchaser = new_badge

                new_badges.append(new_badge)

        if signup_errors:
            session.rollback()
            error_prepend = "Could not purchase the following badges: " if multi_signup else ""
            return {'error': f"{error_prepend}{' '.join(signup_errors)}"}

        purchase_description = f"Waitlist purchase for {', '.join([badge.full_name for badge in new_badges])}"

        for attendee in new_badges:
            if attendee.badge_pickup_group_id:
                pickup_group_id = attendee.badge_pickup_group_id

        if pickup_group_id:
            pickup_group = session.badge_pickup_group(pickup_group_id)
        else:
            pickup_group = BadgePickupGroup()
            session.add(pickup_group)

        if account:
            pickup_group.account_id = account.id

        for attendee in new_badges:
            attendee.badge_pickup_group = pickup_group
            session.add(attendee)
            if attendee.active_receipt:
                # It shouldn't be possible to change the badge price, so we can re-use the receipt of any pending badges
                receipts.append(attendee.active_receipt)
            else:
                purchaser = purchaser or fallback_purchaser
                charge_receipt, charge_receipt_items = ReceiptManager.create_new_receipt(
                    attendee, who='non-admin', create_model=True, purchaser_id=account.id if account else purchaser.id)
                session.add(charge_receipt)
                for item in charge_receipt_items:
                    session.add(item)
                session.flush()
                receipts.append(charge_receipt)

        total_cost = sum([receipt.current_amount_owed for receipt in receipts])

        if total_cost:
            receipt_email = account.email if c.ATTENDEE_ACCOUNTS_ENABLED else purchaser.email
            charge = TransactionRequest(session, receipt_email=receipt_email,
                                        description=purchase_description,
                                        amount=total_cost,
                                        who='non-admin')
            message = charge.create_payment_intent()
            if message:
                return {'error': message}

            for receipt in receipts:
                receipt_manager = ReceiptManager(receipt)
                if receipt.current_amount_owed != 0:
                    receipt_manager.create_payment_transaction(charge.description, charge.intent,
                                                                receipt.current_amount_owed)
                    session.add_all(receipt_manager.items_to_add)
        else:
            for attendee in new_badges:
                attendee.badge_status = c.COMPLETED_STATUS
                attendee.paid = c.NEED_NOT_PAY
        
        session.commit()
        
        if c.ATTENDEE_ACCOUNTS_ENABLED:
            account.set_account_owner()
            session.commit()

        return {'stripe_intent': charge.intent if total_cost else None,
                'success_url': 'confirm?id={}&message={}'.format(
                    new_badges[0].id, f'{"Payment accepted!" if total_cost else "Free badge claimed successfully!"} Please fill out your badge details below.'),
                'cancel_url': 'cancel_payment'}

    @requires_account()
    def waitlist_signup(self, session, message='', **params):
        access_message = check_waitlist_access()
        if access_message:
            return {
                'access_message': access_message,
            }

        account = None
        max_badges_for_type = {}
        num_badge_type_signups = {}

        if c.ATTENDEE_ACCOUNTS_ENABLED:
            account = session.current_attendee_account()
            reserve_id = account.id
            if cherrypy.request.method == 'POST':
                # Lock the account row so a second submit for this account waits, then sees what the first one saved.
                session.refresh(account, with_for_update=True)
                session.expire(account, ['waitlist_signups'])
        else:
            reserve_id = cherrypy.session.setdefault('waitlist_reserve_id', str(uuid4()))

        signup_start_time = c.REDIS_STORE.hget(c.REDIS_PREFIX + 'waitlist_signup_reserved', reserve_id)
        if not signup_start_time:
            signup_start_time = datetime.now(UTC)
            expire_time = signup_start_time + timedelta(minutes=c.WAITLIST_RESERVE_MINUTES + 1)
            c.REDIS_STORE.hset(c.REDIS_PREFIX + 'waitlist_signup_reserved', reserve_id, signup_start_time.timestamp())
            c.REDIS_STORE.hpexpireat(c.REDIS_PREFIX + 'waitlist_signup_reserved', math.floor(expire_time.timestamp() * 1000), reserve_id)
        else:
            signup_start_time = datetime.fromtimestamp(float(signup_start_time), UTC)
            expire_time = datetime.fromtimestamp(float(c.REDIS_STORE.hexpiretime(c.REDIS_PREFIX + 'waitlist_signup_reserved', reserve_id)[0]))

        forms = defaultdict(dict)
        for badge_type_name in c.WAITLIST_BADGE_TYPE_NAMES:
            badge_type = getattr(c, badge_type_name.upper())
            max_badges_for_type[badge_type] = max(0, account.available_badge_waitlist_signups(badge_type)) if account else c.BADGE_WAITLIST_LIMITS[badge_type]
            # Load every slot up to the limit; a resubmitted form repeats slots the first submit already used.
            for num in range(1, c.BADGE_WAITLIST_LIMITS[badge_type] + 1):
                forms[badge_type][num] = load_forms(params, BadgeWaitlistSignup(waitlist_type=badge_type),
                                                    ['BadgeWaitlistInfo'], field_prefix=f'{badge_type_name}_{num}')

        if cherrypy.request.method == 'POST':
            submitted = []
            for badge_type_name in c.WAITLIST_BADGE_TYPE_NAMES:
                badge_type = getattr(c, badge_type_name.upper())
                num_badge_type_signups[badge_type] = int(params.get(f'{badge_type_name}_signup_select', 0))

                for num in range(1, min(num_badge_type_signups[badge_type], len(forms[badge_type])) + 1):
                    signup = BadgeWaitlistSignup(waitlist_type=badge_type, signup_time=signup_start_time)
                    for form in forms[badge_type][num].values():
                        form.populate_obj(signup)
                    submitted.append((signup, forms[badge_type][num]))

            # Every signup saved in one visit to this form shares signup_start_time, so a person who already
            # has a signup with that time came from a double-click or a retry, and is skipped without a message.
            # Redis stores the time as a float, so allow 1 ms of rounding.
            saved_this_visit = set()
            if account:
                for existing in account.waitlist_signups:
                    same_visit = abs((existing.signup_time - signup_start_time).total_seconds()) < 0.001
                    if same_visit and existing.status != c.CANCELLED:
                        saved_this_visit.add(_waitlist_person(existing))

            new_signups = []
            listed = {}
            for signup, signup_forms in submitted:
                person = _waitlist_person(signup)
                if person in listed:
                    message = f"{listed[person].full_name} is listed more than once."
                    break
                listed[person] = signup
                if person not in saved_this_visit:
                    new_signups.append((signup, signup_forms))

            for badge_type in c.WAITLIST_BADGE_TYPES:
                new_count = sum(1 for signup, _ in new_signups if signup.waitlist_type == badge_type)
                if new_count > max_badges_for_type[badge_type] or \
                        num_badge_type_signups[badge_type] > c.BADGE_WAITLIST_LIMITS[badge_type]:
                    message = message or (f"You only have {max_badges_for_type[badge_type]} "
                                          f"{c.WAITLIST_BADGE_LABELS[badge_type]} signups available.")

            if not message and not any(num > 0 for num in num_badge_type_signups.values()):
                message = "Please select at least one badge to sign up for."

            if not message and account and not account.valid_adults:
                # Prevent signups for attendees under ACCOMPANYING_ADULT_AGE unless there's also a signup for an adult,
                # either in the account's other waitlist signups or in the submitted form
                signups = account.pending_waitlist_signups + account.offered_waitlist_signups
                signups.extend(signup for signup, _ in new_signups)

                if BadgeWaitlistSignup.signups_need_accompanying_adult(signups):
                    message = f"You cannot sign up for a badge under {c.ACCOMPANYING_ADULT_AGE} without an adult."

            if not message:
                signup_order = {badge_type: account.used_waitlist_signups(badge_type) if account else 0
                                for badge_type in c.WAITLIST_BADGE_TYPES}
                for signup, signup_forms in new_signups:
                    signup_order[signup.waitlist_type] += 1
                    signup.signup_order = signup_order[signup.waitlist_type]
                    if account:
                        signup.attendee_account = account

                    errors = validate_model(session, signup_forms, signup, create_preview_model=False)
                    if errors:
                        session.rollback()
                        message = errors[''][0] if errors.get('') else \
                            "There was an issue saving one or more of your waitlist signups. Please try again."
                        break
                    session.add(signup)

            if not message:
                if account:
                    session.commit()
                    if new_signups:
                        session.refresh(account)
                        EmailService.queue_email(session, 'badge_waitlist_account_confirm', account)

                redirect = 'homepage' if c.ATTENDEE_ACCOUNTS_ENABLED else '../landing/index'
                raise HTTPRedirect('{}?message={}', redirect, "Thanks for signing up for the waitlist!")

        return {
            'forms': forms,
            'message': message,
            'expire_time': expire_time - timedelta(minutes=1),
            'logged_in_account': account,
            'selected_signups': num_badge_type_signups
        }

    @ajax
    def validate_waitlist_signups(self, session, form_list=[], **params):
        if not form_list:
            form_list = ['BadgeWaitlistInfo']
        elif isinstance(form_list, str):
            form_list = [form_list]

        all_errors = {}

        for badge_type_name in c.WAITLIST_BADGE_TYPE_NAMES:
            badge_type = getattr(c, badge_type_name.upper())
            num_badge_type_signups = int(params.get(f'{badge_type_name}_signup_select', 0))
            for num in range(1, num_badge_type_signups + 1):
                signup = BadgeWaitlistSignup(waitlist_type=badge_type)
                loaded_forms = load_forms(params, signup, form_list, field_prefix=f'{badge_type_name}_{num}')
                errors = validate_model(session, loaded_forms, signup)
                if errors:
                    all_errors.update(errors)

        if all_errors:
            return {"error": all_errors}

        return {"success": True}

    @ajax
    def cancel_waitlist_signups(self, session, signup_ids, **params):
        access_message = check_waitlist_access()
        if access_message:
            return {'success': False, 'message': access_message}
        
        signup_errors = []
        cancelled_names = []
        account = None
        
        if c.ATTENDEE_ACCOUNTS_ENABLED:
            account = session.current_attendee_account()

        try:
            signup_id_list = signup_ids.split(',')
        except AttributeError:
            signup_id_list = signup_ids

        multi_signup = len(signup_id_list) > 1

        selected_signups = dict(session.query(BadgeWaitlistSignup.id, BadgeWaitlistSignup).filter(BadgeWaitlistSignup.id.in_(signup_id_list)))
        
        if account and not account.valid_adults:
            unselected_signups = [signup for signup in (account.pending_waitlist_signups + account.offered_waitlist_signups)
                                  if signup.id not in selected_signups]
            if BadgeWaitlistSignup.signups_need_accompanying_adult(unselected_signups):
                return {'success': False,
                        'message': f"You cannot leave pending waitlist signups under {c.ACCOMPANYING_ADULT_AGE} without an adult."}

        for signup_id in signup_id_list:
            signup_error = ''
            signup = selected_signups.get(signup_id, None)
            if not signup:
                signup_error = "Waitlist signup not found."
            elif account and signup.attendee_account != account:
                            signup_error = "This waitlist signup is not under your account."
            elif signup.status != c.PENDING:
                signup_error = "Waitlist signup was already cancelled or expired."

            if signup_error:
                if multi_signup and signup:
                    signup_errors.append(f"{signup.full_name} - {signup_error.lower()}")
                else:
                    signup_errors.append(signup_error)
            else:
                signup.status = c.CANCELLED
                session.add(signup)
                cancelled_names.append(signup.full_name)

        if signup_errors:
            session.rollback()
            error_prepend = "Could not cancel the following signups: " if multi_signup else ""
            return {'success': False, 'message': f"{error_prepend}{' '.join(signup_errors)}"}
        session.commit()
        success_plural = "s" if multi_signup else ""
        return {'success': True, 'message': f"Successfully cancelled waitlist signup{success_plural} for {readable_join(cancelled_names)}."}
        

    @requires_account(Attendee)
    def resume_pending(self, session, id=None, account_id=None, **params):
        if account_id:
            pending_badges = session.attendee_account(account_id).pending_attendees
        else:
            pending_badges = [session.attendee(id)]

        for badge in pending_badges:
            PreregCart.pending_preregs[badge.id] = PreregCart.to_sessionized(badge)

        update_prereg_cart(session)
        if not PreregCart.unpaid_preregs:
            message = "Successful payments found for all badges!"
        elif len(PreregCart.unpaid_preregs) < len(pending_badges):
            message = "Some badges have been marked as completed as we found successful payments for them."
        else:
            message = f"{len(pending_badges)} incomplete badges found." if c.ATTENDEE_ACCOUNTS_ENABLED \
                        else "Please complete your registration below."

        raise HTTPRedirect(f"index?message={message}")

    @cherrypy.expose('post_dealer')
    @requires_account()
    def dealer_registration(self, session, message='', edit_id=None, **params):
        errors = check_if_can_reg(is_dealer_reg=True)
        if errors:
            return errors
        
        force_form_defaults = True

        if c.DEALER_INVITE_CODE and not edit_id:
            if not params.get('invite_code'):
                raise HTTPRedirect("dealer_registration?message={}s must have an invite code to register."
                                   .format(c.DEALER_TERM.capitalize()))
            elif params.get('invite_code') != c.DEALER_INVITE_CODE:
                raise HTTPRedirect("dealer_registration?message=Incorrect {} invite code.".format(c.DEALER_REG_TERM))

        params['id'] = 'None'   # security!
        group = Group(is_dealer=True)

        if edit_id is not None:
            group = self._get_unsaved(edit_id, PreregCart.pending_dealers)
            params['badges'] = params.get('badges', getattr(group, 'badge_count', 0))
            force_form_defaults = False

        badges = params.get('badges', 0)
        attendee = group.attendees[0] if group.attendees else None

        forms = load_forms(params, group, ['ContactInfo', 'TableInfo'], force_form_defaults=force_form_defaults)

        if cherrypy.request.method == 'POST':
            for form in forms.values():
                form.populate_obj(group, session=session)

            message = check(group, prereg=True)
            if not message:
                track_type = c.UNPAID_PREREG

                if attendee:
                    group.attendees = [attendee]
                PreregCart.pending_dealers[group.id] = PreregCart.to_sessionized(group,
                                                                                 badge_count=badges)
                Tracking.track(session, track_type, group)
                if 'go_to_cart' in params:
                    raise HTTPRedirect('additional_info?group_id={}{}'
                                       .format(group.id, "&editing={}".format(edit_id) if edit_id else ""))
                raise HTTPRedirect("form?dealer_id={}{}".format(group.id,
                                   "&repurchase=1" if params.get('repurchase', '') else ""))
        else:
            if c.DEALER_REG_SOFT_CLOSED:
                message = '{} is closed, but you can ' \
                    'fill out this form to add yourself to our waitlist'.format(c.DEALER_REG_TERM.title())

        return {
                'logged_in_account': session.current_attendee_account(),
                'is_prereg_dealer': True,
                'forms': forms,
                'message':    message,
                'group':      group,
                'attendee':   Attendee(),
                'edit_id':    edit_id,
                'repurchase': params.get('repurchase', ''),
                'badges': badges,
                'invite_code': params.get('invite_code', ''),
            }

    @requires_account()
    def finish_dealer_reg(self, session, id, **params):
        errors = check_if_can_reg(is_dealer_reg=True)
        if errors:
            return errors

        group = self._get_unsaved(id, PreregCart.pending_dealers)
        group.is_dealer = True
        attendee = group.attendees[0]

        if c.ATTENDEE_ACCOUNTS_ENABLED:
            attendee_account = session.current_attendee_account()
            session.add_attendee_to_account(attendee, attendee_account)
            attendee_account.set_account_owner(attendee)

        if attendee.id in cherrypy.session.setdefault('imported_attendee_ids', {}):
            old_attendee = session.attendee(cherrypy.session['imported_attendee_ids'][attendee.id])
            old_attendee.current_attendee = attendee
            session.add(old_attendee)
            del cherrypy.session['imported_attendee_ids'][attendee.id]

        attendee.paid = c.PAID_BY_GROUP
        group.attendees = [attendee]
        session.assign_badges(group, group.badge_count)
        group.status = c.WAITLISTED if c.DEALER_REG_SOFT_CLOSED else c.UNAPPROVED
        attendee.ribbon = add_opt(attendee.ribbon_ints, c.DEALER_RIBBON)
        attendee.badge_type = c.ATTENDEE_BADGE

        session.add_all([attendee, group])
        session.commit()
        try:
            if c.NOTIFY_DEALER_APPLIED:
                EmailService.queue_email(session, 'dealer_applied_admin', to=c.MARKETPLACE_NOTIFICATIONS_EMAIL,
                                         data={'group': group})
            EmailService.queue_email(session, 'dealer_reg_received', group)
        except Exception:
            log.error('unable to send marketplace application confirmation email', exc_info=True)
        raise HTTPRedirect('dealer_confirmation?id={}', group.id)

    @requires_account(Attendee)
    def claim_badge(self, session, message='', **params):
        if params.get('id') in [None, '', 'None']:
            attendee = Attendee()
        else:
            attendee = session.attendee(params.get('id'), ignore_csrf=True)

        form_list = ['PersonalInfo', 'BadgeExtras', 'BadgeFlags', 'OtherInfo', 'StaffingInfo', 'Consents']
        forms = load_forms(params, attendee, form_list)

        if cherrypy.request.method == 'POST':
            message = session.add_promo_code_to_attendee(attendee, params.get('promo_code_code', '').strip())
            if not message:
                message = _merch_change_error(session, forms['badge_extras'], attendee)

            if not message:
                for form in forms.values():
                    if hasattr(form, 'same_legal_name') and params.get('same_legal_name'):
                        form['legal_name'].data = ''
                    form.populate_obj(attendee)
                receipt, receipt_items = ReceiptManager.create_new_receipt(attendee, who='non-admin', create_model=True)
                session.add(receipt)
                session.add_all(receipt_items)

                attendee.badge_status = c.COMPLETED_STATUS
                attendee.badge_cost = attendee.calculate_badge_cost()
                if not attendee.badge_cost:
                    attendee.paid = c.NEED_NOT_PAY

                if c.ATTENDEE_ACCOUNTS_ENABLED:
                    session.add_attendee_to_account(attendee, session.current_attendee_account())
                else:
                    session.add(attendee)

                raise HTTPRedirect("confirm?id={}&message={}", attendee.id,
                                   f"You have successfully claimed a badge in the group "
                                   f"{attendee.promo_code.group.name}!")
        return {
            'message': message,
            'attendee': attendee,
            'forms': forms,
            'logged_in_account': session.get_attendee_account_by_attendee(attendee),
        }

    @ajax
    def validate_badge_claim(self, session, form_list=[], is_prereg=True, **params):
        group_code = params.get('promo_code_code', '').strip()
        all_errors = defaultdict(list)
        if not group_code:
            all_errors['promo_code_code'].append("You must enter a group code to claim a badge in a group.")
        else:
            code = session.lookup_promo_code(group_code)
            if not code:
                all_errors['promo_code_code'].append(f"The promo code you entered ({group_code}) is invalid.")
            elif not code.group:
                all_errors['promo_code_code'].append(f"There is no group for code {group_code}.")

        normal_validations = json.loads(self.validate_attendee(form_list=form_list, **params))

        if 'error' in normal_validations:
            for key, val in normal_validations['error'].items():
                all_errors[key] = val

        if bool(all_errors):
            return {"error": all_errors}

        return {"success": True}

    @ajax_gettable
    def _check_consent_form(self, session, birthdate):
        age_conf = get_age_conf_from_birthday(birthdate, c.NOW_OR_AT_CON)

        return {"consent_form": age_conf['consent_form']}

    @ajax_gettable
    def check_accompanying_adult(self, session, birthdate):
        age = get_age_from_birthday(birthdate, c.NOW_OR_AT_CON)

        return {"needs_accompanying_adult": age < c.ACCOMPANYING_ADULT_AGE}

    @cherrypy.expose('post_form')
    @redirect_if_at_con_to_kiosk
    @requires_account()
    def form(self, session, message='', edit_id=None, **params):
        # Help prevent data leaking between people registering on the same computer
        cherrypy.session.pop('paid_preregs')

        dealer_id = params.get('dealer_id', params.get('group_id', None))
        errors = check_if_can_reg(bool(dealer_id))
        if errors:
            return errors
        """
        Our production NGINX config caches the page at /preregistration/form.
        Since it's cached, we CAN'T return a session cookie with the page. We
        must POST to a different URL in order to bypass the cache and get a
        valid session cookie. Thus, this page is also exposed as "post_form".
        """
        params['id'] = 'None'   # security!
        attendee = Attendee()
        group = Group()
        badges = params.get('badges', 0)
        name = params.get('name', '')
        loaded_from_group = False
        force_form_defaults = True

        if cherrypy.request.method == 'POST' and not params.get('badge_type'):
            params['badge_type'] = c.ATTENDEE_BADGE

        if dealer_id:
            group = self._get_unsaved(dealer_id, PreregCart.pending_dealers)
            if group.attendees:
                attendee = group.attendees[0]
                loaded_from_group = True
                force_form_defaults = False
            else:
                attendee.badge_type = c.PSEUDO_DEALER_BADGE
            attendee.group_id = dealer_id

        if edit_id is not None:
            attendee = self._get_unsaved(edit_id)
            badges = getattr(attendee, 'badges', 0)
            name = getattr(attendee, 'name', '')
            force_form_defaults = False

        forms_list = ['PersonalInfo', 'BadgeExtras', 'Consents']
        if c.GROUPS_ENABLED:
            forms_list.append('GroupInfo')
        forms = load_forms(params, attendee, forms_list, force_form_defaults=force_form_defaults)
        if edit_id or loaded_from_group:
            forms['consents'].pii_consent.data = True

        if cherrypy.request.method == 'POST':
            for form in forms.values():
                if hasattr(form, 'same_legal_name') and params.get('same_legal_name'):
                    form['legal_name'].data = ''
                form.populate_obj(attendee, session=session)

        if (cherrypy.request.method == 'POST' or edit_id is not None) and c.PRE_CON:
            if not message and attendee.badge_type not in c.PREREG_BADGE_TYPES:
                message = 'Invalid badge type!'

        if message:
            return {
                'logged_in_account': session.current_attendee_account(),
                'loaded_from_group': loaded_from_group,
                'forms': forms,
                'form_list': forms_list,
                'message':    message,
                'attendee':   attendee,
                'group':      group,
                'edit_id':    edit_id,
                'cart_not_empty': PreregCart.unpaid_preregs,
                'repurchase': params.get('repurchase', ''),
                'name': name,
                'badges': badges,
                'invite_code': params.get('invite_code', ''),
                'is_prereg_dealer': bool(dealer_id),
            }

        if cherrypy.request.method == 'POST':
            if not attendee.promo_code_code:
                _add_promo_code(session, attendee, params.get('promo_code_code'))

            if attendee.badge_type == c.PSEUDO_GROUP_BADGE:
                message = "Please enter a group name" if not params.get('name') else message
            else:
                params['badges'] = 0
                params['name'] = ''

            if not message:
                track_type = c.UNPAID_PREREG

                if 'group_id' in params and attendee.badge_type == c.PSEUDO_DEALER_BADGE:
                    attendee.group_id = params['group_id']

                    if params.get('copy_email'):
                        attendee.email = group.email_address
                    if params.get('copy_phone'):
                        attendee.cellphone = group.phone
                    if params.get('copy_address'):
                        attendee.address1 = group.address1
                        attendee.address2 = group.address2
                        attendee.country = group.country
                        attendee.region = group.region
                        attendee.city = group.city
                        attendee.zip_code = group.zip_code

                    group.attendees = [attendee]
                    PreregCart.pending_dealers[group.id] = PreregCart.to_sessionized(group,
                                                                                     badge_count=group.badge_count)
                    Tracking.track(session, track_type, group)
                    url_string = "group_id={}".format(group.id)
                else:
                    if attendee.id in PreregCart.unpaid_preregs:
                        track_type = c.EDITED_PREREG
                        # Clear out any previously cached targets, in case the unpaid badge
                        # has been edited and changed from a single to a group or vice versa.
                        del PreregCart.unpaid_preregs[attendee.id]

                    PreregCart.unpaid_preregs[attendee.id] = PreregCart.to_sessionized(attendee,
                                                                                       name=params.get('name'),
                                                                                       badges=params.get('badges'))
                    Tracking.track(session, track_type, attendee)
                    url_string = "attendee_id={}".format(attendee.id)

                if not message:
                    if session.attendees_with_badges().filter_by(
                            first_name=attendee.first_name, last_name=attendee.last_name,
                            normalized_email=normalize_email_legacy(attendee.email)).count():

                        raise HTTPRedirect('duplicate?{}'.format(url_string))

                    if attendee.banned:
                        raise HTTPRedirect('banned?{}'.format(url_string))

                    if edit_id and params.get('go_to_cart'):
                        raise HTTPRedirect('index')
                    raise HTTPRedirect('additional_info?{}{}{}'.format(
                        url_string, "&editing={}".format(edit_id) if edit_id else "",
                        "&repurchase=1" if params.get('repurchase', '') else ""))

        promo_code_group = None
        if attendee.promo_code:
            promo_code_group = session.query(PromoCode).filter_by(code=attendee.promo_code.code).first().group

        return {
            'logged_in_account': session.current_attendee_account(),
            'loaded_from_group': loaded_from_group,
            'is_prereg_dealer': bool(dealer_id),
            'message':    message,
            'attendee':   attendee,
            'forms': forms,
            'form_list': forms_list,
            'badges': badges,
            'name': name,
            'group':      group,
            'promo_code_group': promo_code_group,
            'edit_id':    edit_id,
            'cart_not_empty': PreregCart.unpaid_preregs,
            'repurchase': params.get('repurchase', ''),
            'promo_code_code': params.get('promo_code', ''),
            'invite_code': params.get('invite_code', ''),
        }

    @requires_account()
    def additional_info(self, session, message='', editing=None, **params):
        is_dealer_reg = 'group_id' in params
        errors = check_if_can_reg(is_dealer_reg)
        if errors:
            return errors

        force_form_defaults = False if editing else True

        attendee, group = self._get_attendee_or_group(params)

        forms = load_forms(params, attendee, ['PreregOtherInfo'], truncate_prefix="prereg", force_form_defaults=force_form_defaults)

        if cherrypy.request.method == "POST":
            for form in forms.values():
                form.populate_obj(attendee, session=session)

            _add_promo_code(session, attendee, params.get('promo_code_code'))

            if attendee.badge_type == c.PSEUDO_DEALER_BADGE:
                group.attendees = [attendee]
                PreregCart.pending_dealers[group.id] = PreregCart.to_sessionized(group, badge_count=group.badge_count)
                raise HTTPRedirect('finish_dealer_reg?id={}', attendee.group_id)
            PreregCart.unpaid_preregs[attendee.id] = PreregCart.to_sessionized(attendee,
                                                                               name=attendee.name,
                                                                               badges=attendee.badges)
            Tracking.track(session, c.EDITED_PREREG, attendee)

            raise HTTPRedirect('index')
        return {
            'logged_in_account': session.current_attendee_account(),
            'is_prereg_dealer': is_dealer_reg,
            'message':    message,
            'attendee':   attendee,
            'editing': editing,
            'repurchase': params.get('repurchase', ''),
            'forms': forms,
        }

    @requires_account()
    def duplicate(self, session, **params):
        errors = check_if_can_reg(is_dealer_reg='group_id' in params)
        if errors:
            return errors

        attendee, group = self._get_attendee_or_group(params)
        orig = session.query(Attendee).filter_by(
            first_name=attendee.first_name, last_name=attendee.last_name,
            normalized_email=normalize_email_legacy(attendee.email)).first()

        if not orig:
            raise HTTPRedirect('index')

        return {
            'duplicate': attendee,
            'attendee': orig,
            'id': id
        }

    @requires_account()
    def banned(self, session, **params):
        errors = check_if_can_reg(is_dealer_reg='group_id' in params)
        if errors:
            return errors

        attendee, group = self._get_attendee_or_group(params)
        return {
            'attendee': attendee,
            'entries': session.guess_attendee_watchentry(attendee),
            'id': id
        }

    @requires_account()
    def at_door_confirmation(self, session, message='', qr_code_id='', **params):
        cart = PreregCart(list(PreregCart.unpaid_preregs.values()))
        registrations_list = []
        account = session.current_attendee_account() if c.ATTENDEE_ACCOUNTS_ENABLED else None
        account_pickup_group = session.query(BadgePickupGroup).filter_by(account_id=account.id).first() if account else None
        pickup_group = None

        if not list(PreregCart.unpaid_preregs.values()):
            if qr_code_id:
                current_pickup_group = session.query(BadgePickupGroup).filter_by(public_id=qr_code_id).first()
                if not current_pickup_group:
                    single_attendee = session.query(Attendee).filter_by(public_id=qr_code_id).first()
                    registrations_list.append(single_attendee.full_name)
                else:
                    for attendee in current_pickup_group.attendees:
                        registrations_list.append(attendee.full_name)
            elif c.ATTENDEE_ACCOUNTS_ENABLED:
                qr_code_id = qr_code_id or (account_pickup_group.public_id if account_pickup_group else '')

            if not qr_code_id:
                raise HTTPRedirect('form')
        else:
            if c.ATTENDEE_ACCOUNTS_ENABLED:
                if account_pickup_group and not account_pickup_group.checked_in_attendees:
                    pickup_group = account_pickup_group

            if not pickup_group and len(cart.attendees) > 1:
                pickup_group = BadgePickupGroup()
                if not account_pickup_group and c.ATTENDEE_ACCOUNTS_ENABLED:
                    pickup_group.account_id = account.id
                session.add(pickup_group)
                session.commit()
                session.refresh(pickup_group)
            elif not pickup_group:
                qr_code_id = cart.attendees[0].public_id

            if pickup_group:
                qr_code_id = pickup_group.public_id

        prereg_cart_error = cart.prereg_cart_checks(session)
        if prereg_cart_error:
            raise HTTPRedirect('index?message={}', prereg_cart_error)

        for attendee in cart.attendees:
            registrations_list.append(attendee.full_name)
            if c.ATTENDEE_ACCOUNTS_ENABLED:
                session.add_attendee_to_account(attendee, account)
            if pickup_group:
                pickup_group.attendees.append(attendee)

            # Setting this makes the badge count against our badge cap
            attendee.paid = c.PENDING

            if attendee.id in cherrypy.session.setdefault('imported_attendee_ids', {}):
                old_attendee = session.attendee(cherrypy.session['imported_attendee_ids'][attendee.id])
                old_attendee.current_attendee = attendee
                session.add(old_attendee)
                del cherrypy.session['imported_attendee_ids'][attendee.id]

            if attendee.badges:
                pc_group = session.create_promo_code_group(attendee, attendee.name, int(attendee.badges) - 1)
                session.add(pc_group)

            if account:
                session.add_attendee_to_account(attendee, account)
            else:
                session.add(attendee)
            receipt, receipt_items = ReceiptManager.create_new_receipt(
                attendee, who='non-admin', create_model=True, purchaser_id=account.id if account else cart.purchaser.id)
            session.add(receipt)
            session.add_all(receipt_items)
            total_cost = sum([(item.amount * item.count) for item in receipt_items])
            if total_cost == 0:
                attendee.paid = c.NEED_NOT_PAY

        for group in cart.groups:
            session.add(group)

        PreregCart.unpaid_preregs.clear()
        session.commit()

        return {
            'account': account,
            'qr_code_id': qr_code_id,
            'completed_registrations': registrations_list,
            'logged_in_account': session.current_attendee_account(),
        }

    @requires_account()
    def process_free_prereg(self, session, message='', **params):
        cart = PreregCart(list(PreregCart.unpaid_preregs.values()))
        cart.set_total_cost()
        account = session.current_attendee_account() if c.ATTENDEE_ACCOUNTS_ENABLED else None

        if cart.total_cost <= 0:
            prereg_cart_error = cart.prereg_cart_checks(session) or _free_cart_merch_error(session, cart)
            if prereg_cart_error:
                raise HTTPRedirect('index?message={}', prereg_cart_error)
            
            for attendee in cart.attendees:
                receipt, receipt_items = ReceiptManager.create_new_receipt(
                    attendee, who='non-admin', create_model=True, purchaser_id=account.id if account else cart.purchaser.id)
                session.add(receipt)
                session.add_all(receipt_items)

                attendee.badge_status = c.COMPLETED_STATUS
                attendee.badge_cost = attendee.calculate_badge_cost()
                attendee.paid = c.NEED_NOT_PAY

                if attendee.badges:
                    pc_group = session.create_promo_code_group(attendee, attendee.name, int(attendee.badges) - 1)
                    session.add(pc_group)

                if attendee.id in cherrypy.session.setdefault('imported_attendee_ids', {}):
                    old_attendee = session.attendee(cherrypy.session['imported_attendee_ids'][attendee.id])
                    old_attendee.current_attendee = attendee
                    session.add(old_attendee)
                    del cherrypy.session['imported_attendee_ids'][attendee.id]

                if c.ATTENDEE_ACCOUNTS_ENABLED:
                    session.add_attendee_to_account(attendee, account)
                else:
                    session.add(attendee)

            for group in cart.groups:
                session.add(group)
            
            session.commit()

            if c.ATTENDEE_ACCOUNTS_ENABLED:
                account.set_account_owner()
                session.commit()

            PreregCart.unpaid_preregs.clear()
            PreregCart.paid_preregs.extend(cart.targets)
            raise HTTPRedirect('paid_preregistrations?total_cost={}', cart.dollar_amount)
        else:
            message = "These badges aren't free! Please pay for them."
            raise HTTPRedirect('index?message={}', message)

    @requires_account()
    @ajax
    @credit_card
    def prereg_payment(self, session, message='', **params):
        errors = check_if_can_reg()
        if errors:
            return errors
        update_prereg_cart(session)
        cart = PreregCart(list(PreregCart.unpaid_preregs.values()))
        cart.set_total_cost()
        account = session.current_attendee_account() if c.ATTENDEE_ACCOUNTS_ENABLED else None

        pickup_group_id = None
        for attendee in cart.attendees:
            pending_attendee = session.get(Attendee, attendee.id)
            if pending_attendee and pending_attendee.badge_pickup_group_id:
                pickup_group_id = pending_attendee.badge_pickup_group_id
        pending_attendee = None
        
        if pickup_group_id:
            pickup_group = session.badge_pickup_group(pickup_group_id)
        else:
            pickup_group = BadgePickupGroup()
            session.add(pickup_group)

        if c.ATTENDEE_ACCOUNTS_ENABLED:
            pickup_group.account_id = account.id

        if not cart.total_cost:
            if not cart.models:
                HTTPRedirect('form?message={}', 'Your preregistration has already been finalized')
            message = 'Your total cost was $0. Your credit card has not been charged.'
        else:
            prereg_cart_error = cart.prereg_cart_checks(session)
            if prereg_cart_error:
                return {'error': prereg_cart_error}

            used_codes = defaultdict(int)
            for attendee in cart.attendees:
                session.add(attendee)
                used_codes[attendee.promo_code_code] += 1
                form_list = ['BadgeExtras'] # Re-check purchase limits

                forms = load_forms(params, attendee, form_list, checkboxes_present=False)

                all_errors = validate_model(session, forms, attendee, create_preview_model=False)
                session.expunge(attendee)
                make_transient(attendee)
                if all_errors:
                    message = ' '.join([item for sublist in all_errors.values() for item in sublist])

                if message:
                    message += _cart_edit_hint(attendee)
                    break
            
            if message:
                return {'error': message}

            receipts = []
            for model in cart.models:
                charge_receipt, charge_receipt_items = ReceiptManager.create_new_receipt(
                    model, who='non-admin', create_model=True, purchaser_id=account.id if account else cart.purchaser.id)
                existing_receipt = session.refresh_receipt_and_model(model, is_prereg=True)
                if existing_receipt:
                    # Multiple attendees can have the same transaction during pre-reg,
                    # so we always cancel any incomplete transactions
                    incomplete_txn = existing_receipt.get_last_incomplete_txn()
                    if incomplete_txn:
                        incomplete_txn.cancelled = datetime.now()
                        session.add(incomplete_txn)

                    # If their registration costs changed, close their old receipt
                    compare_fields = ['amount', 'count', 'desc']
                    existing_items = [item.to_dict(compare_fields) for item in existing_receipt.receipt_items]
                    new_items = [item.to_dict(compare_fields) for item in charge_receipt_items]

                    for item in existing_items:
                        del item['id']
                    for item in new_items:
                        del item['id']

                    diff_list = [x for x in existing_items + new_items
                                    if x not in existing_items or x not in new_items]

                    if diff_list:
                        existing_receipt.closed = datetime.now()
                        session.add(existing_receipt)
                    else:
                        receipts.append(existing_receipt)

                if not existing_receipt or existing_receipt.closed:
                    session.add(charge_receipt)
                    for item in charge_receipt_items:
                        session.add(item)
                    session.flush()
                    receipts.append(charge_receipt)

            receipt_email = account.email if c.ATTENDEE_ACCOUNTS_ENABLED else cart.receipt_email
            charge = TransactionRequest(session, receipt_email=receipt_email,
                                        description=cart.description,
                                        amount=sum([receipt.current_amount_owed for receipt in receipts]),
                                        who='non-admin')
            message = charge.create_payment_intent()

        if message:
            return {'error': message}

        for receipt in receipts:
            receipt_manager = ReceiptManager(receipt)
            if receipt.current_amount_owed != 0:
                receipt_manager.create_payment_transaction(charge.description, charge.intent,
                                                           receipt.current_amount_owed)
                session.add_all(receipt_manager.items_to_add)

        for attendee in cart.attendees:
            pending_attendee = session.get(Attendee, attendee.id)
            if pending_attendee:
                for key, val in PreregCart.to_sessionized(attendee).items():
                    if key in ('created', 'registered', 'badge_status', 'paid', 'badge_pickup_group_id'):
                        continue
                    with contextlib.suppress(AttributeError):
                        setattr(pending_attendee, key, val)
                pending_attendee.badge_pickup_group_id = pickup_group.id
                if attendee.badges and pending_attendee.promo_code_groups:
                    pc_group = pending_attendee.promo_code_groups[0]
                    pc_group.name = attendee.name

                    pc_codes = int(attendee.badges) - 1
                    pending_codes = len(pc_group.promo_codes)
                    if pc_codes > pending_codes:
                        session.add_codes_to_pc_group(pc_group, pc_codes - pending_codes)
                    elif pc_codes < pending_codes:
                        session.remove_codes_from_pc_group(pc_group, pending_codes - pc_codes)
                elif attendee.badges:
                    pc_group = session.create_promo_code_group(pending_attendee, attendee.name,
                                                               int(attendee.badges) - 1)
                    session.add(pc_group)
                elif pending_attendee.promo_code_groups:
                    pc_group = pending_attendee.promo_code_groups[0]
                    session.delete(pc_group)

                if c.ATTENDEE_ACCOUNTS_ENABLED:
                    session.add_attendee_to_account(pending_attendee, account)
            else:
                if attendee.id in cherrypy.session.setdefault('imported_attendee_ids', {}):
                    old_attendee = session.attendee(cherrypy.session['imported_attendee_ids'][attendee.id])
                    old_attendee.current_attendee = attendee
                    session.add(old_attendee)
                    del cherrypy.session['imported_attendee_ids'][attendee.id]

                attendee.badge_status = c.PENDING_STATUS
                attendee.paid = c.PENDING
                attendee.badge_pickup_group_id = pickup_group.id
                session.add(attendee)

                if c.ATTENDEE_ACCOUNTS_ENABLED:
                    session.add_attendee_to_account(attendee, account)

                if attendee.badges:
                    pc_group = session.create_promo_code_group(attendee, attendee.name, int(attendee.badges) - 1)
                    session.add(pc_group)

        merch_purchases = [(cart_attendee, cart_attendee.amount_extra) for cart_attendee in cart.attendees]
        stock_error = _merch_stock_error(session, merch_purchases, name_badge=True)
        if stock_error:
            # Drops every row added above. The cart stays in PreregCart.unpaid_preregs. The page receives this error
            # instead of the payment intent, so no payment is confirmed.
            session.rollback()
            return {'error': stock_error}

        cherrypy.session['pending_preregs'] = PreregCart.unpaid_preregs.copy()

        PreregCart.unpaid_preregs.clear()
        PreregCart.paid_preregs.extend(cart.targets)
        cherrypy.session['payment_intent_id'] = charge.intent.id
        session.commit()

        if c.ATTENDEE_ACCOUNTS_ENABLED:
            account.set_account_owner()
            session.commit()

        return {'stripe_intent': charge.intent,
                'success_url': 'paid_preregistrations?total_cost={}&message={}'.format(
                    cart.dollar_amount, 'Payment accepted!'),
                'cancel_url': 'cancel_prereg_payment'}

    @ajax
    def submit_authnet_charge(self, session, ref_id, amount, email, desc, customer_id, token_desc, token_val, **params):
        charge = TransactionRequest(session, receipt_email=email,
                                    description=desc, amount=amount, customer_id=customer_id)
        error = charge.send_authorizenet_txn(session, token_desc=token_desc, token_val=token_val, intent_id=ref_id,
                                             first_name=params.get('first_name', ''),
                                             last_name=params.get('last_name', ''))
        if error:
            return {'error': error}
        else:
            return {'success': True}

    @ajax
    def cancel_prereg_payment(self, session, stripe_id):
        for txn in session.query(ReceiptTransaction).filter_by(intent_id=stripe_id).all():
            if not txn.charge_id:
                txn.cancelled = datetime.now()
                session.add(txn)

        PreregCart.paid_preregs.clear()
        if PreregCart.pending_preregs:
            cherrypy.session['unpaid_preregs'] = PreregCart.pending_preregs.copy()
            PreregCart.pending_preregs.clear()
        session.commit()
        return {'message': 'Payment cancelled.'}

    @ajax
    def cancel_payment(self, session, stripe_id):
        for txn in session.query(ReceiptTransaction).filter_by(intent_id=stripe_id).all():
            if not txn.charge_id:
                txn.cancelled = datetime.now()
                session.add(txn)

        session.commit()

        return {'message': 'Payment cancelled.'}
    
    @ajax
    def cancel_payment_and_revert(self, session, stripe_id):
        last_receipt = None
        model = None
        for txn in session.query(ReceiptTransaction).filter_by(intent_id=stripe_id).all():
            receipt = txn.receipt
            if receipt != last_receipt:
                model = session.get_model_by_receipt(receipt)

            if model and not txn.charge_id:
                new_model = model.__class__(**model.to_dict())
                session.add(model)
                for item in txn.receipt_items:
                    for col_name in item.revert_change:
                        setattr(new_model, col_name, item.revert_change[col_name])
                for item in txn.receipt_items:
                    for col_name in item.revert_change:
                        receipt_items = ReceiptManager.process_receipt_change(
                            model, col_name, who='non-admin', receipt=receipt, new_model=new_model)
                        session.add_all(receipt_items)
                        model.apply(item.revert_change, restricted=False)
            if not txn.charge_id:
                txn.cancelled = datetime.now()
                session.add(txn)

            last_receipt = receipt

        session.commit()

        return {'message': 'Payment cancelled.'}

    @requires_account()
    @ajax
    def cancel_promo_code_payment(self, session, stripe_id, **params):
        for txn in session.query(ReceiptTransaction).filter_by(intent_id=stripe_id).all():
            if not txn.charge_id:
                txn.cancelled = datetime.now()
                session.add(txn)

            owner_id = txn.receipt.owner_id

        attendee = session.get(Attendee, owner_id)
        return {'redirect_url': 'group_promo_codes?id={}&message={}'.format(attendee.promo_code_groups[0].id,
                                                                            'Payment cancelled.')}

    @requires_account()
    def paid_preregistrations(self, session, total_cost=None, message=''):
        if not PreregCart.paid_preregs:
            raise HTTPRedirect('index')
        else:
            for key in [key for key in PreregCart.session_keys if key != 'paid_preregs']:
                cherrypy.session.pop(key)

            preregs = []
            if not c.ATTENDEE_ACCOUNTS_ENABLED:
                # We do NOT want to merge the old data into the new attendee
                for prereg in PreregCart.paid_preregs:
                    model = session.get(Attendee, prereg['id'])
                    if not model:
                        model = session.get(Group, prereg['id'])

                    if model:
                        preregs.append(model)

                for prereg in preregs:
                    receipt = session.get_receipt_by_model(prereg)
                    if isinstance(prereg, Attendee) and receipt:
                        session.refresh_receipt_and_model(prereg, is_prereg=True)
                        session.update_paid_from_receipt(prereg, receipt)

            session.commit()
            return {
                'logged_in_account': session.current_attendee_account(),
                'preregs': preregs,
                'is_prereg_dealer': False,
                'total_cost': total_cost,
                'message': message
            }

    @requires_account()
    def delete(self, session, message='Preregistration deleted.', **params):
        if 'id' or 'attendee_id' in params:
            id = params.get("id", params.get("attendee_id"))
            existing_model = session.get(Attendee, id)
        elif 'group_id' in params:
            id = params.get("group_id")
            existing_model = session.get(Group, id)

        PreregCart.unpaid_preregs.pop(id, None)

        if existing_model:
            existing_receipt = session.get_receipt_by_model(existing_model)
            existing_model.badge_status = c.INVALID_STATUS
            session.add(existing_model)
            if existing_receipt:
                existing_receipt.closed = datetime.now()
                session.add(existing_receipt)
            session.commit()

        raise HTTPRedirect('index?message={}', message)

    @requires_account(Group)
    @id_required(Group)
    def dealer_confirmation(self, session, id):
        group = session.group(id)

        return {
            'logged_in_account': session.current_attendee_account(),
            'group': group,
            'is_prereg_dealer': True
            }

    @requires_account(PromoCodeGroup)
    @id_required(PromoCodeGroup)
    def group_promo_codes(self, session, id, message='', **params):
        group = session.promo_code_group(id)
        if not group.buyer:
            raise HTTPRedirect('../landing/index?message={}', "This group does not have an owner.")
        receipt = session.refresh_receipt_and_model(group.buyer)
        session.commit()

        sent_code_emails = session.query(Email.ident, Email.to, func.max(Email.generated)).filter(
            Email.ident.contains("pc_group_invite_")).order_by(func.max(Email.generated)).group_by(Email.ident,
                                                                                              Email.to).all()

        emailed_codes = defaultdict(str)

        for code in group.sorted_promo_codes:
            all_recipients = sorted([(email_to, sent) for (ident, email_to, sent) in sent_code_emails
                                     if ident == f"pc_group_invite_{code.code}"], key=lambda x: x[1], reverse=True)
            if all_recipients:
                emailed_codes[code.code] = all_recipients[0][0]

        return {
            'group': group,
            'receipt': receipt,
            'message': message,
            'emailed_codes': emailed_codes,
        }

    @requires_account(PromoCodeGroup)
    def email_promo_code(self, session, group_id, message='', **params):
        if cherrypy.request.method == 'POST':
            code = session.lookup_registration_code(params.get('code'))
            if not code:
                message = "This code is invalid. If it has not been claimed, please contact us at {}".format(
                    email_only(c.REGDESK_EMAIL))
            else:
                message = valid_email(params.get('email'))

            if not message:
                EmailService.queue_email(session, 'promo_code_group_invite', to=params.get('email'),
                                         data={'code': code})
                raise HTTPRedirect('group_promo_codes?id={}&message={}'.format(
                    group_id, f"Email sent to {params.get('email', '')}!"))
            else:
                raise HTTPRedirect('group_promo_codes?id={}&message={}'.format(group_id, message))

    @requires_account(PromoCodeGroup)
    def add_promo_codes(self, session, id, count, estimated_cost):
        errors = check_if_can_reg()
        if errors:
            return errors
        group = session.promo_code_group(id)
        count = int(count)
        
        if int(estimated_cost) != count * c.GROUP_PRICE:
            raise HTTPRedirect(
                'group_members?id={}&message={}',
                group.id,
                'Our preregistration price has gone up since you tried to add badges; please try again.')

        if count < group.min_badges_addable and not group.is_in_grace_period:
            raise HTTPRedirect(
                'group_promo_codes?id={}&message={}',
                group.id,
                'You must add at least {} codes.'.format(group.min_badges_addable))

        receipt = session.get_receipt_by_model(group.buyer)
        if receipt:
            session.add(ReceiptManager().create_receipt_item(receipt,
                                                             c.REG_RECEIPT_ITEM,
                                                             c.GROUP_BADGE,
                                                             f'{count} extra badge{"s" if count > 1 else ""} '
                                                             f'for {group.name}',
                                                             count * c.GROUP_PRICE * 100))
        
        session.add_codes_to_pc_group(group, count)
        session.commit()

        raise HTTPRedirect('group_promo_codes?id={}&count={}&message={}', group.id, count,
                            f"{count} codes have been added to your group! Please pay for them below.")

    @id_required(Group)
    @requires_account(Group)
    @log_pageview
    def group_members(self, session, id, message='', **params):
        group = session.group(id)

        if group.is_dealer:
            form_list = ['TableInfo', 'ContactInfo']
        else:
            form_list = ['GroupInfo']

        forms = load_forms(params, group, form_list)

        signnow_document = None
        signnow_link = ''

        if group.is_dealer and c.SIGNNOW_DEALER_TEMPLATE_ID and group.is_valid and group.status in c.DEALER_ACCEPTED_STATUSES:
            signnow_request = SignNowRequest(session=session, model=group, ident="terms_and_conditions",
                                             create_if_none=True)

            if not signnow_request.error_message:
                signnow_document = signnow_request.document
                session.add(signnow_document)

                signnow_link = signnow_document.link

                if not signnow_document.signed:
                    signed = signnow_request.get_doc_signed_timestamp()
                    if signed:
                        signnow_document.signed = datetime.fromtimestamp(int(signed))
                        signnow_link = ''
                        signnow_document.link = signnow_link
                    elif not signnow_link:
                        signnow_link = signnow_request.create_signing_link()
                        if not signnow_request.error_message:
                            signnow_document.link = signnow_link

                session.commit()

        if cherrypy.request.method == 'POST':
            for form in forms.values():
                form.populate_obj(group)
            session.commit()
            if group.is_dealer:
                EmailService.queue_email(session, 'dealer_app_updated_admin',
                                         to=c.MARKETPLACE_NOTIFICATIONS_EMAIL, data={'group': group})

            message = 'Thank you! Your application has been updated.'

            raise HTTPRedirect('group_members?id={}&message={}', group.id, message)

        receipt = session.refresh_receipt_and_model(group)
        session.commit()
        if receipt and receipt.current_amount_owed and not group.is_dealer:
            raise HTTPRedirect('group_payment?id={}', group.id)

        return {
            'group':   group,
            'forms': forms,
            'locked_fields': [item for sublist in [form.get_non_admin_locked_fields(group) for form in forms.values()]
                              for item in sublist],
            'homepage_account': session.get_attendee_account_by_attendee(group.leader),
            'logged_in_account': session.current_attendee_account(),
            'signnow_document': signnow_document,
            'signnow_link': signnow_link,
            'receipt': receipt,
            'incomplete_txn': receipt.get_last_incomplete_txn() if receipt else None,
            'message': message
        }

    @requires_account()
    def register_group_member(self, session, group_id, message='', **params):
        group = session.group(group_id, ignore_csrf=True)
        if params.get('id') in [None, '', 'None']:
            attendee = group.unassigned[0] if group.unassigned else None
        else:
            attendee = session.attendee(params.get('id'), ignore_csrf=True)

        if not group.unassigned:
            redirect_link = '..landing/index'
            if c.ATTENDEE_ACCOUNTS_ENABLED and session.current_attendee_account():
                redirect_link = '../preregistration/homepage'

            redirect_link += '?message={}'

            raise HTTPRedirect(
                redirect_link,
                'No more unassigned badges exist in this group')
        elif attendee.first_name:
            # Someone claimed this badge while we had the form open
            # Grab the next one instead
            attendee.id = group.unassigned[0].id
            if cherrypy.request.method != 'POST':
                attrs_to_preserve_from_unassigned_group_member = [
                    'id',
                    'group_id',
                    'badge_type',
                    'badge_num',
                    'badge_cost',
                    'staffing',
                    'ribbon',
                    'paid',
                    'overridden_price'
                    ]

                attr_attendee = group.unassigned[0]
                for attr in attrs_to_preserve_from_unassigned_group_member:
                    setattr(attendee, attr, getattr(attr_attendee, attr))

            if group.unassigned[0].staffing:
                params['staffing'] = True

        receipt = session.get_receipt_by_model(attendee)
        form_list = ['BadgeFlags', 'PersonalInfo', 'BadgeExtras', 'OtherInfo', 'Consents']
        forms = load_forms(params, attendee, form_list)

        merch_error = ''
        if cherrypy.request.method == 'POST':
            merch_error = _merch_change_error(session, forms['badge_extras'], attendee)
            message = merch_error or message

        if not merch_error:
            for form in forms.values():
                form.populate_obj(attendee)

        if cherrypy.request.method == 'POST' and not merch_error:
            # TODO: I don't think this works, but it probably should just be removed
            if attendee and receipt:
                ReceiptManager.auto_update_receipt(session, attendee, receipt, params.copy())

            if c.ATTENDEE_ACCOUNTS_ENABLED and session.current_attendee_account():
                session.add_attendee_to_account(attendee, session.current_attendee_account())
            elif attendee.placeholder:
                raise HTTPRedirect('group_members?id={}&message={}', group.id,
                                   f"Thanks! We'll email {attendee.full_name} to finish filling out their badge!")

            # Free group badges are considered 'registered' when they are actually claimed.
            if group.cost == 0:
                attendee.registered = localized_now()

            return_to = 'group_members' if c.ATTENDEE_ACCOUNTS_ENABLED else 'confirm'
            if not receipt:
                new_receipt = session.get_receipt_by_model(attendee, who='non-admin', create_if_none="DEFAULT")
                if new_receipt.current_amount_owed and not new_receipt.pending_total:
                    raise HTTPRedirect(f'new_badge_payment?id={attendee.id}&return_to={return_to}')
            raise HTTPRedirect('{}?id={}&message={}', 
                               'group_members' if c.ATTENDEE_ACCOUNTS_ENABLED else 'badge_updated',
                               attendee.group.id if c.ATTENDEE_ACCOUNTS_ENABLED else attendee.id,
                               'Badge registered successfully.')

        return {
            'logged_in_account': session.current_attendee_account(),
            'message':  message,
            'group': group,
            'attendee': attendee,
            'forms': forms,
            'locked_fields': [item for sublist in
                              [form.get_non_admin_locked_fields(attendee) for form in forms.values()
                               ] for item in sublist]
        }

    @requires_account(Group)
    @ajax
    @credit_card
    def process_group_payment(self, session, id):
        group = session.group(id)
        receipt = session.get_receipt_by_model(group, who='non-admin', create_if_none="DEFAULT")
        charge_desc = "{}: {}".format(group.name, receipt.charge_description_list)
        charge = TransactionRequest(session, receipt,
                                    receipt_email=group.email, description=charge_desc, who='non-admin')

        message = charge.prepare_payment()
        if message:
            return {'error': message}

        session.add_all(charge.get_receipt_items_to_add())
        session.commit()

        return {'stripe_intent': charge.intent,
                'success_url': 'group_members?id={}&message={}'.format(group.id, 'Your payment has been accepted')}

    @requires_account(Attendee)
    @csrf_protected
    def unset_group_member(self, session, id):
        attendee = session.attendee(id)
        if attendee.paid != c.PAID_BY_GROUP:
            attendee.group = None
            raise HTTPRedirect(
                'group_members?id={}&message={}',
                attendee.group_id,
                'Attendee successfully removed from the group.')
        
        EmailService.queue_email(session, 'attendee_removed_from_group', to=attendee.email_to_address,
                                 data={'attendee': attendee.to_dict(), 'group': attendee.group})

        session.assign_badges(
            attendee.group,
            attendee.group.badges + 1,
            new_badge_type=attendee.badge_type,
            new_ribbon_type=attendee.ribbon,
            registered=attendee.registered,
            paid=attendee.paid)

        session.delete_from_group(attendee, attendee.group)
        raise HTTPRedirect(
            'group_members?id={}&message={}',
            attendee.group_id,
            'Attendee unset; you may now assign their badge to someone else')

    @requires_account(Group)
    def add_group_members(self, session, id, count, estimated_cost):
        errors = check_if_can_reg()
        if errors:
            return errors
        group = session.group(id)
        count = int(count)
        if int(estimated_cost) != count * group.new_badge_cost:
            raise HTTPRedirect(
                'group_members?id={}&message={}',
                group.id,
                'Our {} price has gone up since you tried to add badges; please try again.'.format(
                    "dealer badge" if group.is_dealer else "preregistration"
                ))

        if count < group.min_badges_addable and not group.is_in_grace_period:
            raise HTTPRedirect(
                'group_members?id={}&message={}',
                group.id,
                'You cannot add fewer than {} badges to this group.'.format(group.min_badges_addable))
        
        if group.is_dealer and count > group.dealer_badges_remaining:
            raise HTTPRedirect(
                'group_members?id={}&message={}',
                group.id,
                'You cannot add more than {} badges'.format(group.dealer_badges_remaining))
            
        receipt = session.get_receipt_by_model(group)
        if receipt:
            ReceiptManager.auto_update_receipt(session, group, receipt,
                                               {'badges': count + group.badges, 'auto_recalc': group.auto_recalc})
        
        session.assign_badges(group, group.badges + count)
        session.commit()
        if group.auto_recalc:
            session.refresh(group)
            group.cost = group.calc_default_cost()
            session.add(group)

        if group.is_dealer and not receipt:
            raise HTTPRedirect(
                'group_members?id={}&message={}',
                group.id,
                f'{count} {c.DEALER_HELPER_TERM}s added!')
        else:
            raise HTTPRedirect('group_payment?id={}&count={}&message={}', group.id, count,
                               f"{count} badges have been added to your group! Please pay for them below.")

    @ajax
    @requires_account(Group)
    def find_group_member(self, session, id, confirmation_id, first_name, last_name, **params):
        confirmation_id = confirmation_id.strip()
        try:
            uuid.UUID(confirmation_id)
        except ValueError:
            return {'success': False, 'message': f"Invalid confirmation ID format: {confirmation_id}"}
        
        attendee = session.query(Attendee).filter(or_(Attendee.id == confirmation_id,
                                                      Attendee.public_id == confirmation_id),
                                                      Attendee.first_name == first_name.strip(),
                                                      Attendee.last_name == last_name.strip()).first()
        if not attendee:
            return {'success': False, 'message': f"Badge not found. Please check confirmation ID, first name, and last name."}
        if not attendee.is_valid:
            return {'success': False, 'message': f"This is not a valid badge."}
        if attendee.group:
            return {'success': False, 'message': f"This badge is already in a group."}
        
        group = session.group(id)
        attendee.group = group
        session.commit()
        return {'success': True, 'message': f"{c.DEALER_HELPER_TERM} successfully added!"}

    @id_required(Group)
    @requires_account(Group)
    def group_payment(self, session, id, count=0, message=''):
        group = session.group(id)
        return {
            'count': count,
            'group': group,
            'receipt': session.get_receipt_by_model(group, who='non-admin', create_if_none="DEFAULT"),
            'message': message,
        }

    @requires_account(Group)
    def cancel_dealer(self, session, id):
        from uber.site_sections.dealer_admin import decline_and_convert_dealer_group
        group = session.group(id)
        has_assistants = group.badges_purchased - len(group.floating) > 1
        decline_and_convert_dealer_group(session,
                                         group,
                                         c.CANCELLED,
                                         f'Converted badge from {c.DEALER_REG_TERM} "{group.name}"\
                                         cancelling their application.',
                                         email_leader=False)

        message = "Dealer application cancelled.{} You may purchase your own badge using the form below.".format(
                    " Assistants have been emailed a link to purchase their badges." if has_assistants else "")

        raise HTTPRedirect('../preregistration/new_badge_payment?id={}&message={}&return_to=confirm',
                           group.leader.id, message)

    @requires_account(Attendee)
    def purchase_dealer_badge(self, session, id, return_to='confirm'):
        from uber.site_sections.dealer_admin import convert_dealer_badge
        from uber.custom_tags import datetime_local_filter

        attendee = session.attendee(id)
        if attendee.paid != c.PAID_BY_GROUP:
            if attendee.amount_unpaid:
                raise HTTPRedirect('new_badge_payment?id={}&return_to={}', attendee.id, return_to)

            if return_to == 'group_members':
                redirect_url_base = return_to + '?id=' + attendee.group.id + '&'
            else:
                redirect_url_base = 'confirm?id=' + id + '&' if not return_to or return_to == 'confirm' else return_to + (
                    '?' if '?' not in return_to else '&')
            raise HTTPRedirect(redirect_url_base + 'message={}', 'You have already purchased your badge.')

        convert_dealer_badge(session, attendee, f"Self-purchased dealer badge {datetime_local_filter(datetime.now())}.")
        session.add(attendee)
        session.commit()

        raise HTTPRedirect(f'new_badge_payment?id={attendee.id}&return_to={return_to}')

    @requires_account(Group)
    def dealer_signed_document(self, session, id):
        message = 'Thanks for signing!'
        group = session.group(id)
        if group.amount_unpaid:
            message += ' Please pay your application fee below.'
        raise HTTPRedirect(f'group_members?id={id}&message={message}')

    @requires_account()
    def start_badge_transfer(self, session, message='', **params):
        transfer_code = params.get('code', '').strip()
        transfer_badge = None

        if transfer_code:
            transfer_badges = session.query(Attendee).filter(
                Attendee.normalized_transfer_code == RegistrationCode.normalize_code(transfer_code))
            if transfer_badges.count() == 1:
                transfer_badge = transfer_badges.first()
            elif transfer_badges.count() > 1:
                log.error(f"ERROR: {transfer_badges.count()} attendees have transfer code {transfer_code}!")
                transfer_badge = transfer_badges.filter(Attendee.has_badge == True).first()
            Tracking.track_transfer_code(session, transfer_code, transfer_badge)
            session.commit()
                
        attendee = Attendee()
        form_list = ['PersonalInfo', 'OtherInfo', 'StaffingInfo', 'Consents']
        forms = load_forms(params, attendee, form_list)

        if cherrypy.request.method == 'POST' and params.get('first_name', None):
            for form in forms.values():
                if hasattr(form, 'same_legal_name') and params.get('same_legal_name'):
                    form['legal_name'].data = ''
                form.populate_obj(attendee)
            
            if attendee.banned and not params.get('ban_bypass', None):
                return {
                    'message': message,
                    'transfer_badge': transfer_badge,
                    'attendee': attendee,
                    'forms': forms,
                    'code': transfer_code,
                    'ban_bypass': True,
                }
            
            if not params.get('duplicate_bypass', None):
                duplicate = session.attendees_with_badges().filter_by(
                    first_name=attendee.first_name, last_name=attendee.last_name,
                    normalized_email=normalize_email_legacy(attendee.email)).first()
                if duplicate and duplicate.transfer_code != transfer_code:
                    return {
                        'message': message,
                        'transfer_badge': transfer_badge,
                        'duplicate': duplicate,
                        'attendee': attendee,
                        'forms': forms,
                        'code': transfer_code,
                        'ban_bypass': params.get('ban_bypass', None),
                        'duplicate_bypass': True,
                    }
            
            if not message:
                session.add(attendee)
                attendee.badge_status = c.PENDING_STATUS
                attendee.paid = c.PENDING
                attendee.transfer_code = RegistrationCode.generate_random_code(Attendee.transfer_code)
                session.commit()

                if c.ATTENDEE_ACCOUNTS_ENABLED:
                    session.add_attendee_to_account(attendee, session.current_attendee_account())

                EmailService.queue_email(session, 'badge_transfer_code', attendee)

                raise HTTPRedirect('confirm?id={}&message={}', attendee.id,
                                   f"Success! Your pending badge's transfer code is {attendee.transfer_code}.")

        return {
            'message': message,
            'transfer_badge': transfer_badge,
            'attendee': attendee,
            'forms': forms,
            'code': transfer_code,
        }
    
    @requires_account(Attendee)
    def complete_badge_transfer(self, session, id, code, message='', **params):
        if cherrypy.request.method != 'POST':
            raise HTTPRedirect('transfer_badge?id={}&message={}', id, "Please submit the form to transfer your badge.")

        code = code.strip()

        old = session.attendee(id)
        _require_transferable(old)
        
        if not code:
            raise HTTPRedirect('transfer_badge?id={}&message={}', id, 'Please enter a transfer code.')

        transfer_badges = session.query(Attendee).filter(
            Attendee.normalized_transfer_code == RegistrationCode.normalize_code(code))

        if transfer_badges.count() == 1:
            transfer_badge = transfer_badges.first()
        elif transfer_badges.count() > 1:
            log.error(f"ERROR: {transfer_badges.count()} attendees have transfer code {code}!")
            transfer_badge = transfer_badges.filter(Attendee.badge_status == c.PENDING_STATUS).first()
        else:
            transfer_badge = None
        
        if not transfer_badge or transfer_badge.badge_status != c.PENDING_STATUS:
            raise HTTPRedirect('transfer_badge?id={}&message={}', id,
                               f"Could not find a badge to transfer to with transfer code {code}.")

        old.unset_volunteering()
        old_attendee_dict = old.to_dict()
        del old_attendee_dict['id']
        for attr in old_attendee_dict:
            if attr not in c.UNTRANSFERABLE_ATTRS + PERSONAL_ATTRS_NOT_TRANSFERRED:
                setattr(transfer_badge, attr, old_attendee_dict[attr])
        receipt = session.get_receipt_by_model(old)

        old.badge_status = c.INVALID_STATUS
        old.append_admin_note(f"Automatic transfer to attendee {transfer_badge.id}.")
        transfer_badge.badge_status = c.NEW_STATUS
        transfer_badge.append_admin_note(f"Automatic transfer from attendee {old.id}.")
        hotel_changes = old.hotel_transfer_losses
        release_badge_from_hotel(session, old)

        EmailService.queue_email(session, 'code_badge_transfer_new_badge', to=transfer_badge.email_to_address,
                                 data={'transferee_code': transfer_badge.transfer_code, 'transferer_code': old.transfer_code,
                                       'attendee': transfer_badge, 'consent_form': transfer_badge.age_group_conf['consent_form']})
        
        EmailService.queue_email(session, 'code_badge_transfer_old_badge', to=old.email_to_address,
                                 data={'transferee_code': transfer_badge.transfer_code, 'transferer_code': old.transfer_code,
                                       'attendee': old, 'attendee_badge_type': old.badge_type_label,
                                       'hotel_changes': hotel_changes})

        session.add(transfer_badge)
        transfer_badge.transfer_code = ''
        session.commit()
        session.expire_all()

        if receipt:
            session.add(receipt)
            receipt.owner_id = transfer_badge.id
            session.commit()

            raise HTTPRedirect('../preregistration/homepage?message={}', "Badge transferred.")
        else:
            raise HTTPRedirect('../landing/index?message={}', "Badge transferred.")

    @requires_account(Attendee)
    @log_pageview
    def transfer_badge(self, session, message='', **params):
        old = session.attendee(params.get('id', params.get('old_id')))

        if not _can_transfer_now(old) and old.transfer_needs_action:
            return {'old': old, 'blocked': True, 'message': message}
        _require_transferable(old)
        if not old.has_badge:
            raise HTTPRedirect('../landing/index?message={}',
                               'This badge is no longer valid. It may have already been transferred.')
        
        if not old.transfer_code:
            old.transfer_code = RegistrationCode.generate_random_code(Attendee.transfer_code)
            session.commit()

        old_attendee_dict = old.to_dict()
        del old_attendee_dict['id']

        attendee = Attendee(**old_attendee_dict)
        receipt = session.get_receipt_by_model(old)
        for attr in c.UNTRANSFERABLE_ATTRS + PERSONAL_ATTRS_NOT_TRANSFERRED:
            setattr(attendee, attr, getattr(Attendee(), attr))

        form_list = ['PersonalInfo', 'OtherInfo', 'StaffingInfo', 'Consents']
        forms = load_forms(params, attendee, form_list)

        if cherrypy.request.method == 'POST':
            for form in forms.values():
                if hasattr(form, 'same_legal_name') and params.get('same_legal_name'):
                    form['legal_name'].data = ''
                form.populate_obj(attendee)

            if (old.first_name == attendee.first_name and old.last_name == attendee.last_name) \
                    and (not old.legal_name or old.legal_name == attendee.legal_name):
                message = 'You cannot transfer your badge to yourself.'

            if attendee.banned and not params.get('ban_bypass', None):
                return {
                    'forms': forms,
                    'old': old,
                    'attendee': attendee,
                    'message':  message,
                    'receipt': receipt,
                    'ban_bypass': True,
                }
            
            if not params.get('duplicate_bypass', None):
                duplicate = session.attendees_with_badges().filter_by(
                    first_name=attendee.first_name, last_name=attendee.last_name,
                    normalized_email=normalize_email_legacy(attendee.email)).first()
                if duplicate:
                    return {
                        'forms': forms,
                        'old': old,
                        'attendee': attendee,
                        'duplicate': duplicate,
                        'message':  message,
                        'receipt': receipt,
                        'ban_bypass': params.get('ban_bypass', None),
                        'duplicate_bypass': True,
                    }

            if not message:
                old.badge_status = c.INVALID_STATUS
                old.append_admin_note(f"Automatic transfer to attendee {attendee.id}")
                old.unset_volunteering()

                attendee.badge_status = c.NEW_STATUS
                attendee.admin_notes = f"Automatic transfer from attendee {old.id}"

                hotel_changes = old.hotel_transfer_losses
                release_badge_from_hotel(session, old)

                EmailService.queue_email(session, 'link_badge_transfer', to=attendee.email_to_address,
                                         data={'new': attendee, 'old': old, 'include_link': True,
                                               'old_badge_type': old.badge_type_label,
                                               'new_consent_form': attendee.age_group_conf['consent_form']})
        
                EmailService.queue_email(session, 'link_badge_transfer', to=old.email_to_address,
                                         data={'new': attendee, 'old': old, 'include_link': False,
                                               'old_badge_type': old.badge_type_label,
                                               'hotel_changes': hotel_changes,
                                               'new_consent_form': attendee.age_group_conf['consent_form']})

                session.add(attendee)
                session.commit()
                session.expire_all()

                if receipt:
                    session.add(receipt)
                    receipt.owner_id = attendee.id
                    amount_unpaid = receipt.current_amount_owed
                    session.commit()
                else:
                    amount_unpaid = attendee.amount_unpaid

                session.add(attendee)
                if c.ATTENDEE_ACCOUNTS_ENABLED:
                    session.add_attendee_to_account(attendee, session.current_attendee_account())

                session.refresh_receipt_and_model(attendee)
                if amount_unpaid:
                    raise HTTPRedirect('new_badge_payment?id={}&return_to=confirm', attendee.id)
                else:
                    raise HTTPRedirect(
                        'badge_updated?id={}&message={}', attendee.id, 'Your registration has been transferred')

        return {
            'forms': forms,
            'old': old,
            'attendee': attendee,
            'message':  message,
            'receipt': receipt,
        }

    @id_required(Attendee)
    @requires_account(Attendee)
    @log_pageview
    def defer_badge(self, session, message='', **params):
        attendee = session.attendee(params)

        assert attendee.can_defer_badge, 'You cannot defer your badge at this time.'

        if cherrypy.request.method == 'POST':
            message = check(attendee)

            if not message:
                attendee.badge_status = c.DEFERRED_STATUS
                # TODO: Add a receipt item manually for this, if we ever want to use this page again
                # Use attendee.calculate_shipping_fee_cost()
                session.add(attendee)
                session.commit()

                if attendee.amount_unpaid:
                    raise HTTPRedirect('new_badge_payment?id={}&return_to=confirm', attendee.id)
                else:
                    raise HTTPRedirect(
                        'badge_updated?id={}&message={}', attendee.id, 'Your registration has been deferred')

        return {
            'attendee': attendee,
            'message':  message,
        }

    @requires_account(Attendee)
    def invalid_badge(self, session, id, message=''):
        return {'attendee': session.attendee(id, allow_invalid=True), 'message': message}

    @requires_account()
    def not_found(self, id, message=''):
        return {'id': id, 'message': message}

    @csrf_protected
    @requires_account(Attendee)
    def abandon_badges(self, session, abandon_ids=[]):
        failed_attendees = set()
        success_names = set()
        pending_refund_names = set()
        receipt_managers = {}
        txn_attendees = {}  # Dumb, but avoids a lot of DB calls
        all_refunds = defaultdict(lambda: [0, []])

        if isinstance(abandon_ids, str):
            abandon_ids = [abandon_ids]
        
        if c.ATTENDEE_ACCOUNTS_ENABLED:
            account = session.current_attendee_account()
            if account.badges_needing_adults and set([a.id for a in account.valid_adults]).issubset(abandon_ids):
                if not set([a.id for a in account.badges_needing_adults]).issubset(abandon_ids):
                    raise HTTPRedirect(
                        "homepage?&message={}",
                        f"You cannot cancel the last adult badge(s) on an account with an attendee under {c.ACCOMPANYING_ADULT_AGE}.")

        for id in abandon_ids:
            attendee = session.attendee(id)
            if attendee.cannot_abandon_badge_check(including_last_adult=False):
                failed_attendees.add(attendee)
            elif attendee.amount_paid:
                if not c.SELF_SERVICE_REFUNDS_OPEN:
                    if not c.BADGE_WAITLIST_OPEN:
                        failed_attendees.add(attendee)
                    else:
                        attendee.badge_status = c.WAITLIST_REFUND_STATUS
                        pending_refund_names.add(attendee.full_name)
                else:
                    receipt_manager = ReceiptManager(attendee.active_receipt, 'non-admin')

                    refunds = receipt_manager.cancel_and_refund(
                        attendee, exclude_fees=c.EXCLUDE_FEES_FROM_REFUNDS and not c.AUTHORIZENET_LOGIN_ID)

                    if receipt_manager.error_message:
                        failed_attendees.add(attendee)
                    else:
                        if not refunds:
                            # Nothing left to refund, we'll just do the bookkeeping
                            session.add_all(receipt_manager.items_to_add)
                            attendee.active_receipt.closed = datetime.now()
                            attendee.badge_status = c.REFUNDED_STATUS
                            if attendee.paid != c.NEED_NOT_PAY:
                                attendee.paid = c.REFUNDED

                        for charge_id, (refund_amount, txns) in refunds.items():
                            all_refunds[charge_id][0] += refund_amount
                            all_refunds[charge_id][1].extend(txns)
                            for txn in txns:
                                txn_attendees[txn.id] = attendee
                    receipt_managers[attendee] = receipt_manager
            else:
                # if attendee is part of a group, we must remove them from the group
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

                attendee.badge_status = c.REFUNDED_STATUS
                for shift in attendee.shifts:
                    session.delete(shift)
                success_names.add(attendee.full_name)

        refunded_attendees = set()

        for charge_id, (refund_amount, txns) in all_refunds.items():
            refund = RefundRequest(session, txns, refund_amount, skip_errors=True)

            error = refund.process_refund()
            if error:
                for txn in txns:
                    failed_attendees.add(txn_attendees[txn.id])
            else:
                for txn in txns:
                    refunded_attendees.add(txn_attendees[txn.id])
                session.add_all(refund.items_to_add)
                session.commit()

        for attendee, manager in receipt_managers.items():
            if attendee in refunded_attendees:
                session.add_all(manager.items_to_add)

                if attendee not in failed_attendees:
                    success_names.add(attendee.full_name)
                    session.add(attendee.active_receipt)
                    attendee.active_receipt.closed = datetime.now()
                    attendee.badge_status = c.REFUNDED_STATUS
                    attendee.paid = c.REFUNDED

        messages = []
        if success_names:
            messages.append(f"Successfully cancelled registration{'s' if len(success_names) > 1 else ''} for \
                            {readable_join(success_names)}.")
        if pending_refund_names:
            messages.append(f"Successfully requested refund{'s' if len(success_names) > 1 else ''} for \
                            {readable_join(pending_refund_names)}.")
        if failed_attendees:
            messages.append(f"Could not cancel registration{'s' if len(failed_attendees) > 1 else ''} for \
                            {readable_join([a.full_name for a in failed_attendees])}. \
                            Please contact {email_only(c.REGDESK_EMAIL)} for assistance.")
        
        session.commit()

        raise HTTPRedirect("homepage?&message={}", ' '.join(messages))

    @csrf_protected
    @requires_account(Attendee)
    def cancel_refund(self, session, id):
        attendee = session.get(Attendee, id)
        # locked_by_waitlist only catches refund requests already matched to a waitlist signup.
        # The status check makes sure this handler only resets badges that have a refund pending.
        if attendee.badge_status != c.WAITLIST_REFUND_STATUS or attendee.locked_by_waitlist or \
                check_task_progress('badge_waitlist_processing', 'process_badge_waitlist'):
            raise HTTPRedirect('confirm?id={}&message={}', id, "You cannot cancel your refund at this time.")
        attendee.badge_status = c.NEW_STATUS
        raise HTTPRedirect('confirm?id={}&message={}', id, "Refund request cancelled!")

    @csrf_protected
    @requires_account(Attendee)
    def abandon_badge(self, session, id):
        from uber.custom_tags import format_currency
        attendee = session.get(Attendee, id)
        if attendee.amount_paid and not attendee.is_group_leader:
            failure_message = "Something went wrong with your refund. Please contact us at {}."\
                .format(email_only(c.REGDESK_EMAIL))
        else:
            success_message = "Your badge has been successfully cancelled. Sorry you can't make it! We hope to see you next year!"
            if attendee.is_group_leader:
                failure_message = "You cannot abandon your badge because you are the leader of a group."
            else:
                failure_message = "You cannot abandon your badge for some reason. Please contact us at {}."\
                    .format(email_only(c.REGDESK_EMAIL))
        page_redirect = 'homepage' if c.ATTENDEE_ACCOUNTS_ENABLED else '../landing/index'

        if (not attendee.amount_paid and attendee.cannot_abandon_badge_reason)\
                or (attendee.amount_paid and attendee.cannot_self_service_refund_reason):
            raise HTTPRedirect('confirm?id={}&message={}', id, failure_message)

        if attendee.amount_paid or attendee.waitlist_signup:
            if not c.SELF_SERVICE_REFUNDS_OPEN or attendee.waitlist_signup:
                if not c.BADGE_WAITLIST_OPEN:
                    raise HTTPRedirect('confirm?id={}&message={}', id, "Your badge cannot be refunded at this time.")
                else:
                    attendee.badge_status = c.WAITLIST_REFUND_STATUS
                    raise HTTPRedirect('confirm?id={}&message={}', id, "You have successfully requested a refund.")
            receipt = session.get_receipt_by_model(attendee)
            refund_total, error = receipt.process_full_refund(
                session, attendee, who='non-admin',
                exclude_fees=c.EXCLUDE_FEES_FROM_REFUNDS and not c.AUTHORIZENET_LOGIN_ID)

            if error:
                raise HTTPRedirect('confirm?id={}&message={}', id, f"Error refunding badge: {error}")

            receipt.closed = datetime.now()
            session.add(receipt)

            success_message = "Your badge has been successfully cancelled. Your refund of {} should appear on your credit card in 7-10 days."\
                .format(format_currency(refund_total / 100))
            if attendee.paid == c.HAS_PAID:
                attendee.paid = c.REFUNDED

        # if attendee is part of a group, we must remove them from the group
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

        attendee.badge_status = c.REFUNDED_STATUS
        for shift in attendee.shifts:
            session.delete(shift)

        raise HTTPRedirect('{}?message={}', page_redirect, success_message)

    @requires_account(Attendee)
    def badge_updated(self, session, id, message=''):
        return {
            'attendee': session.attendee(id),
            'message': message,
            'homepage_account': session.current_attendee_account(),
            }

    @ajax
    def validate_account_email(self, account_email, **params):
        error = valid_email(account_email)
        if error:
            return {'success': False, 'message': error}
        if c.SSO_EMAIL_DOMAINS:
            local, domain = normalize_email(account_email, split_address=True)
            if domain in c.SSO_EMAIL_DOMAINS:
                return {'success': False, 'sso_email': True}
        elif c.OIDC_ENABLED:
            return {'success': False, 'sso_email': True}
        return {'success': True}

    @ajax
    def login(self, session, **params):
        if c.LOCAL_ACCOUNTS_DISABLED:
            raise HTTPRedirect('../landing/index?message={}', "You cannot log into your account this way.")
        email = params.get('account_email')  # This email has already been validated
        password = params.get('account_password')
        account = session.query(AttendeeAccount).filter(
            AttendeeAccount.normalized_email == normalize_email_legacy(email)).first()
        if account and not account.hashed:
            return {'success': False,
                    'message': "We had an issue logging you into your account. Please contact an administrator."}
        elif not account or not bcrypt.hashpw(password.encode('utf-8'),
                                              account.hashed.encode('utf-8')) == account.hashed.encode('utf-8'):
            return {'success': False, 'message': "Incorrect email/password combination."}

        cherrypy.session['account_id'] = account.admin_account_id
        cherrypy.session['attendee_account_id'] = account.id
        return {'success': True}

    @ajax
    def create_account(self, session, **params):
        if c.LOCAL_ACCOUNTS_DISABLED:
            raise HTTPRedirect('../landing/index?message={}', "You cannot create an account this way.")
        email = params.get('account_email')  # This email has already been validated
        if c.PREREG_CONFIRM_EMAIL_ENABLED:
            if not params.get('confirm_email'):
                return {'success': False, 'message': "Please confirm your email address."}
            elif normalize_email_legacy(email) != normalize_email_legacy(params.get('confirm_email')):
                return {'success': False, 'message': "Your email address and email confirmation do not match."}
        account = session.query(AttendeeAccount).filter_by(normalized_email=normalize_email_legacy(email)).first()
        if account:
            return {'success': False,
                    'message': "You already have an account. Please use the 'forgot your password' link. \
                    Keep in mind your account may be from a prior year."}
        password = params.get('new_password')
        confirm_password = params.get('confirm_password')
        message = check_account(session, email, password, confirm_password)
        if message:
            return {'success': False, 'message': message}

        new_account = session.create_attendee_account(email, password=password)
        session.commit()

        cherrypy.session['attendee_account_id'] = new_account.id
        return {'success': True}

    @requires_account()
    def homepage(self, session, message='', **params):
        if 'id' in params:
            admin = session.current_admin_account()
            if admin and admin.full_registration_admin:
                account = session.attendee_account(params['id'])
            else:
                raise HTTPRedirect('homepage?message={}', "Only full registration admins can see attendee homepages.")
        else:
            account = session.get(AttendeeAccount,
                                  cherrypy.session.get('attendee_account_id', getattr(cherrypy.request, 'attendee_account', None)))

        attendees_who_owe_money = {}
        if c.ONLINE_PAYMENT_AVAILABLE:
            for attendee in account.valid_attendees:
                if attendee not in account.at_door_pending_attendees and attendee.active_receipt and not attendee.is_paid:
                    attendees_who_owe_money[attendee.full_name] = attendee.active_receipt.current_amount_owed

        if not account:
            raise HTTPRedirect('../landing/index')

        return {
            'id': params.get('id'),
            'message': message,
            'homepage_account': account,
            'attendees_who_owe_money': attendees_who_owe_money,
        }

    @requires_account(Attendee)
    @csrf_protected
    def grant_account(self, session, id, message='', **params):
        attendee = session.attendee(id)
        if not attendee:
            message = "Something went wrong. Please try again."

        account_email = normalize_email_legacy(attendee.email)
        logged_in_account = session.current_attendee_account()
        if not attendee.email:
            message = "This registration needs an email address to set up a new account."
        if session.current_attendee_account() and account_email == logged_in_account.normalized_email:
            message = "You cannot grant an account to someone with the same email address as your account."
            if c.OIDC_ENABLED:
                message += f" This will not change your {c.OIDC_ACCOUNT_NAME} account login."

        if not message:
            account = session.query(AttendeeAccount).filter_by(normalized_email=account_email).first()
            if account:
                session.add_attendee_to_account(attendee, account)
                if account.sso_id or not c.OIDC_ENABLED:
                    # Although this exposes someone else's account status to the attendee,
                    # it is minimally exploitable because it costs you a badge to check
                    message = f"{attendee.full_name}'s registration has been successfully moved to account {account.email}."
                    EmailService.queue_email(session, 'attendee_account_attendee_added', account,
                                             data={'attendee': attendee, 'from_account_email': logged_in_account.email})
                elif c.OIDC_ENABLED and (not account.password_reset or account.password_reset.is_expired):
                    OIDC.send_claim_token(session, account)
            else:
                set_up_new_account(session, attendee)

            if c.LOCAL_ACCOUNTS_DISABLED:
                message = f"An email will be sent to {attendee.email} in the next 5-10 minutes to claim this badge. \
                    They can claim it under any {c.OIDC_ACCOUNT_NAME} account."

        raise HTTPRedirect('homepage?message={}', message or
                           f'An email will been sent to {attendee.email} in the next 5-10 minutes to set up their account.')

    @id_required(Attendee)
    @requires_account(Attendee)
    @log_pageview
    def confirm(self, session, message='', return_to='confirm', undoing_extra='', **params):
        if params.get('id') not in [None, '', 'None']:
            attendee = session.get(Attendee, params.get('id'), options=[
                selectinload(Attendee.dept_membership_requests),
                selectinload(Attendee.art_agent_apps),
                selectinload(Attendee.promo_code_groups),
                selectinload(Attendee.shifts),
                joinedload(Attendee.lottery_application),
                joinedload(Attendee.art_show_application),
                joinedload(Attendee.marketplace_application)]
            )
            receipt = session.get_receipt_by_model(attendee)
        else:
            receipt = None

        if attendee.badge_status == c.REFUNDED_STATUS:
            raise HTTPRedirect('repurchase?id={}', attendee.id)

        placeholder = attendee.placeholder
        account = session.get_attendee_account_by_attendee(attendee)

        form_list = ['PersonalInfo', 'BadgeExtras', 'BadgeFlags', 'OtherInfo', 'StaffingInfo', 'Consents']
        forms = load_forms(params, attendee, form_list, read_only=attendee.badge_status == c.WAITLIST_REFUND_STATUS)
        if not attendee.is_new and not attendee.placeholder:
            forms['consents'].pii_consent.data = True

        merch_error = ''
        if cherrypy.request.method == 'POST':
            locked = {name for form in forms.values() for name in form.get_non_admin_locked_fields(attendee)}
            # populate_obj keeps a locked field only when its stored value is truthy. A locked $0 merch or donation
            # would take the submitted value, so reset those fields to what the attendee holds.
            for name in ('amount_extra', 'extra_donation'):
                if name in locked:
                    forms['badge_extras'][name].data = getattr(attendee, name)

            merch_error = _merch_change_error(session, forms['badge_extras'], attendee)
            message = merch_error or message
            if receipt and not merch_error:
                # The receipt must ignore locked fields too, or it bills a change populate_obj never makes.
                ReceiptManager.auto_update_receipt(session, attendee, receipt,
                                                   {key: val for key, val in params.items() if key not in locked})

        if not merch_error:
            for form in forms.values():
                if hasattr(form, 'same_legal_name') and params.get('same_legal_name'):
                    form['legal_name'].data = ''
                form.populate_obj(attendee)

        if cherrypy.request.method == 'POST' and not message:
            session.add(attendee)
            session.commit()

            if placeholder:
                attendee.confirmed = localized_now()
                message = 'Your registration has been confirmed'
            else:
                message = 'Your information has been updated'

            if return_to == 'confirm':
                if placeholder and account and account.placeholder_badges:
                    raise HTTPRedirect(
                        'confirm?id={}&message={}', account.placeholder_badges[0].id,
                        f'Your registration for {attendee.full_name} has been confirmed and you can fill out your next badge\'s details below.')
                page = ('badge_updated?id=' + attendee.id + '&')
            else:
                page = (return_to + '?') if '?' not in return_to else (return_to + '&')
            if attendee.is_valid:
                if receipt:
                    # auto_update_receipt may have added items since the receipt was loaded
                    session.refresh(receipt)
                else:
                    receipt = session.get_receipt_by_model(attendee, create_if_none="DEFAULT")
                if not receipt.current_amount_owed or receipt.pending_total or not c.ONLINE_PAYMENT_AVAILABLE:
                    raise HTTPRedirect(page + 'message=' + message)
                elif receipt.current_amount_owed and not receipt.pending_total:
                    # TODO: could use some cleanup, needed because of how we handle the placeholder attr
                    raise HTTPRedirect('new_badge_payment?id={}&message={}&return_to={}', attendee.id, message, return_to)

        session.refresh_receipt_and_model(attendee)
        session.commit()

        attendee.placeholder = placeholder
        if not message and attendee.placeholder and (attendee.has_or_will_have_badge or attendee.badge_status == c.UNAPPROVED_DEALER_STATUS):
            message = 'You are not yet registered! Please fill out this form to complete your registration.'
        elif not message and not c.ATTENDEE_ACCOUNTS_ENABLED and attendee.badge_status == c.COMPLETED_STATUS:
            message = 'You are already registered but you may update your information with this form.'

        if receipt and receipt.current_amount_owed and not receipt.pending_total and not attendee.placeholder and c.ONLINE_PAYMENT_AVAILABLE:
            raise HTTPRedirect('new_badge_payment?id={}&message={}&return_to={}', attendee.id, message, return_to)

        return {
            'undoing_extra': undoing_extra,
            'return_to':     return_to,
            'attendee':      attendee,
            'homepage_account': account,
            'message':       message,
            'attractions':   session.query(Attraction).filter_by(is_public=True).all(),
            'badge_cost':    attendee.badge_cost if attendee.paid != c.PAID_BY_GROUP else 0,
            'receipt':       session.get_receipt_by_model(attendee) if attendee.is_valid else None,
            'incomplete_txn':  receipt.get_last_incomplete_txn() if receipt else None,
            'forms': forms,
            'read_only': attendee.badge_status == c.WAITLIST_REFUND_STATUS,
            'locked_fields': [item for sublist in
                              [form.get_non_admin_locked_fields(attendee) for form in forms.values()
                               ] for item in sublist]
        }

    @ajax
    def validate_dealer(self, session, form_list=[], is_prereg=False, **params):
        id = params.get('id', params.get('edit_id'))
        if id in [None, '', 'None']:
            group = Group(is_dealer=True)
        else:
            try:
                group = session.group(id)
            except NoResultFound:
                if is_prereg:
                    group = self._get_unsaved(
                        id,
                        PreregCart.pending_dealers,
                        if_not_found=HTTPRedirect('dealer_registration?message={}',
                                                  'That application expired or has already been finalized.'))
                else:
                    return {"error": {'': ["We could not find the group you're trying to update."]}}

        if not form_list:
            form_list = ['ContactInfo', 'TableInfo']
        elif isinstance(form_list, str):
            form_list = [form_list]
        forms = load_forms(params, group, form_list)

        all_errors = validate_model(session, forms, group)
        if all_errors:
            return {"error": all_errors}

        return {"success": True}

    @ajax
    def validate_attendee(self, session, form_list=[], is_prereg=False, **params):
        id = params.get('id', params.get('edit_id', params.get('attendee_id')))
        if id in [None, '', 'None']:
            attendee = Attendee()
        else:
            attendee = session.get(Attendee, id, options=[selectinload(Attendee.promo_code_groups)])
            if not attendee:
                if is_prereg:
                    attendee = self._get_unsaved(
                        id,
                        if_not_found=HTTPRedirect('form?message={}',
                                                  'That preregistration expired or has already been finalized.'))
                else:
                    return {"error": {'': ["We could not find the badge you're trying to update."]}}

        if not form_list:
            form_list = ['PersonalInfo', 'BadgeExtras', 'BadgeFlags', 'StaffingInfo', 'OtherInfo', 'Consents']
        elif isinstance(form_list, str):
            form_list = [form_list]

        if is_prereg and 'GroupInfo' in form_list and int(params.get('badge_type', 0)) != c.PSEUDO_GROUP_BADGE:
            form_list.remove('GroupInfo')

        forms = load_forms(params, attendee, form_list)

        all_errors = validate_model(session, forms, attendee)
        if all_errors:
            return {"error": all_errors}

        return {"success": True}

    @requires_account(Attendee)
    @ajax
    def get_receipt_preview(self, session, id, col_names=[], new_vals=[], **params):
        try:
            attendee = session.attendee(id)
        except Exception as ex:
            return {'error': "Can't get attendee: " + str(ex)}

        if not col_names:
            return {'error': "Can't calculate cost change without the column names"}

        if isinstance(col_names, six.string_types):
            col_names = [col_names]
        if isinstance(new_vals, six.string_types):
            new_vals = [new_vals]
        
        update_col = params.get('update_col', col_names[-1])

        preview_attendee = Attendee(**attendee.to_dict())

        for col_name, new_val in zip(col_names, new_vals):
            column = preview_attendee.__table__.columns.get(col_name)
            if column is not None:
                new_val = preview_attendee.coerce_column_data(column, new_val)
            setattr(preview_attendee, col_name, new_val)

        cost_list = ReceiptManager.process_receipt_change(attendee, update_col,
                                                          who='non-admin',
                                                          new_model=preview_attendee)
        only_change = cost_list[0] if cost_list else ("", 0, 0)
        desc, cost, _ = only_change
        applicable_discount = ('', 0)
        if cost and attendee.active_receipt:
            for discount in attendee.active_receipt.receipt_discounts:
                curr_discount = discount.applicable_discount
                discount, discount_desc, _ = discount.get_upgrade_discount(update_col, preview_attendee)
                if discount > curr_discount:
                    applicable_discount = (discount_desc, discount - curr_discount)
        return {'desc': desc, 'cost': cost, 'discount': applicable_discount}

    @requires_account(Attendee)
    @ajax
    def purchase_upgrades(self, session, id, **params):
        message = ''
        attendee = session.attendee(id)

        try:
            receipt = session.model_receipt(params.get('receipt_id'))
        except Exception:
            return {'error': "Cannot find your receipt, please contact registration"}

        if receipt.open_purchase_items and receipt.current_amount_owed:
            return {'error': "You already have an outstanding balance, please refresh the page to pay \
                    for your current items or contact {}".format(email_only(c.REGDESK_EMAIL))}

        receipt_items = ReceiptManager.auto_update_receipt(session, attendee, session.get_receipt_by_model(attendee),
                                                           params.copy(), who='non-admin')
        if not receipt_items:
            return {'error': "There was an issue with adding your upgrade. Please contact the system administrator."}

        forms = load_forms(params, attendee, ['BadgeExtras'])

        all_errors = validate_model(session, forms, attendee)
        if all_errors:
            # TODO: Make this work with the fields on the upgrade modal instead of flattening it all
            message = ' '.join([item for sublist in all_errors.values() for item in sublist])

        new_amount_extra = forms['badge_extras'].amount_extra.data
        if not message and new_amount_extra != attendee.amount_extra:
            message = _merch_stock_error(session, [(attendee, new_amount_extra)])

        if message:
            return {'error': message}

        for form in forms.values():
            # "is_admin" bypasses the locked fields, which includes purchaseable upgrades
            form.populate_obj(attendee, is_admin=True)

        session.add_all(receipt_items)
        session.commit()
        session.refresh_receipt_and_model(attendee)

        return {'success': True, 'free_upgrade': not receipt.current_amount_owed}

    @ajax
    @credit_card
    @requires_account(Attendee)
    def finish_pending_payment(self, session, id, txn_id, **params):
        attendee = session.attendee(id)
        txn = session.receipt_transaction(txn_id)

        error = txn.check_stripe_id()
        if error:
            return {'error': "Something went wrong with this payment. Please refresh the page and try again."}

        if c.AUTHORIZENET_LOGIN_ID:
            # Authorize.net doesn't actually have a concept of pending transactions,
            # so there's no transaction to resume. Create a new one.
            new_txn_request = TransactionRequest(session, txn.receipt,
                                                 receipt_email=attendee.email, description=txn.desc, amount=txn.amount)
            stripe_intent = new_txn_request.generate_payment_intent()
            txn.intent_id = stripe_intent.id
            session.commit()
        else:
            stripe_intent = txn.get_stripe_intent()

        if not stripe_intent:
            return {'error': "Something went wrong. Please contact us at {}.".format(email_only(c.REGDESK_EMAIL))}

        if not c.AUTHORIZENET_LOGIN_ID and stripe_intent.status == "succeeded":
            return {'error': "This payment has already been finalized!"}

        return {'stripe_intent': stripe_intent,
                'success_url': 'confirm?id={}&message={}'.format(
                    attendee.id,
                    'Your payment has been accepted!'),
                'cancel_url': 'cancel_payment'}

    @ajax
    @credit_card
    @requires_account(Group)
    def finish_pending_group_payment(self, session, id, txn_id, **params):
        group = session.group(id)
        txn = session.receipt_transaction(txn_id)

        error = txn.check_stripe_id()
        if error:
            return {'error': "Something went wrong with this payment. Please refresh the page and try again."}

        if c.AUTHORIZENET_LOGIN_ID:
            # Authorize.net doesn't actually have a concept of pending transactions,
            # so there's no transaction to resume. Create a new one.
            receipt_email = ""
            if group.email:
                receipt_email = group.email
            elif group.leader:
                receipt_email = group.leader.email
            elif group.attendees:
                receipt_email = group.attendees[0].email
            new_txn_request = TransactionRequest(session, txn.receipt,
                                                 receipt_email=receipt_email, description=txn.desc, amount=txn.amount)
            stripe_intent = new_txn_request.generate_payment_intent()
            txn.intent_id = stripe_intent.id
            session.commit()
        else:
            stripe_intent = txn.get_stripe_intent()

        if not stripe_intent:
            return {'error': "Something went wrong. Please contact us at {}.".format(c.REGDESK_EMAIL)}

        if not c.AUTHORIZENET_LOGIN_ID and stripe_intent.status == "succeeded":
            return {'error': "This payment has already been finalized!"}

        return {'stripe_intent': stripe_intent,
                'success_url': 'group_members?id={}&message={}'.format(
                    group.id,
                    'Your payment has been accepted!'),
                'cancel_url': 'cancel_payment'}

    @ajax
    @credit_card
    @requires_account(Attendee)
    def process_attendee_payment(self, session, id, receipt_id, message='', **params):
        receipt = session.model_receipt(receipt_id)
        attendee = session.attendee(id)
        charge_desc = "{}: {}".format(attendee.full_name, receipt.charge_description_list)
        charge = TransactionRequest(session, receipt,
                                    receipt_email=attendee.email, description=charge_desc, who='non-admin')

        message = charge.prepare_payment()
        if message:
            return {'error': message}

        session.add_all(charge.get_receipt_items_to_add())
        session.commit()

        return_to = params.get('return_to')
        if return_to == 'group_members':
            success_url_base = return_to + '?id=' + attendee.group.id + '&'
        else:
            success_url_base = 'confirm?id=' + id + '&' if not return_to or return_to == 'confirm' else return_to + (
                '?' if '?' not in return_to else '&')

        return {'stripe_intent': charge.intent,
                'success_url': '{}message={}'.format(success_url_base, 'Payment accepted!'),
                'cancel_url': params.get('cancel_url', 'cancel_payment')}

    @id_required(Attendee)
    @requires_account(Attendee)
    def new_badge_payment(self, session, id, return_to, message=''):
        if not c.ONLINE_PAYMENT_AVAILABLE:
            raise HTTPRedirect('confirm?id={}&message={}', id, "Please go to Registration to pay for this badge.")
        attendee = session.attendee(id)
        receipt = session.get_receipt_by_model(attendee, who='non-admin', create_if_none="DEFAULT")
        if not receipt.current_amount_owed:
            raise HTTPRedirect('confirm?id={}', attendee.id)
        return {
            'attendee': attendee,
            'receipt': session.get_receipt_by_model(attendee, who='non-admin', create_if_none="DEFAULT"),
            'return_to': return_to,
            'message': message,
        }

    @id_required(Attendee)
    @requires_account(Attendee)
    @csrf_protected
    def reset_receipt(self, session, id, return_to):
        attendee = session.attendee(id)
        message = attendee.undo_extras()

        if not message:
            receipt = session.get_receipt_by_model(attendee)
            receipt.closed = datetime.now()
            session.add(receipt)
            session.commit()

            new_receipt = session.get_receipt_by_model(attendee, who='non-admin', create_if_none="DEFAULT")
            page = ('badge_updated?id=' + attendee.id + '&') if return_to == 'confirm' else (return_to + '?')
            if new_receipt.current_amount_owed:
                raise HTTPRedirect('new_badge_payment?id=' + attendee.id + '&return_to=' + return_to)
            raise HTTPRedirect(page + 'message=Your registration has been confirmed')
        raise HTTPRedirect('new_badge_payment?id=' + attendee.id + '&return_to=' +
                           return_to + "&message=We can't reset your receipt after you've made payments on it.")

    @ajax
    @credit_card
    @requires_account(Attendee)
    def buy_own_group_badge(self, session, id):
        attendee = session.attendee(id)
        if attendee.paid != c.PAID_BY_GROUP:
            return {'error': 'You should already have an individual badge. Please refresh the page.'}

        attendee.paid = c.NOT_PAID
        session.add(attendee)
        session.commit()

        if session.get_receipt_by_model(attendee):
            return {'error': 'You have outstanding purchases. Please refresh the page to pay for them.'}

        receipt, receipt_items = ReceiptManager.create_new_receipt(attendee, who='non-admin', create_model=True)
        session.add(receipt)
        session.add_all(receipt_items)

        session.commit()

        charge_desc = "{}: {}".format(attendee.full_name, receipt.charge_description_list)
        charge = TransactionRequest(session, receipt,
                                    receipt_email=attendee.email, description=charge_desc, who='non-admin')

        message = charge.prepare_payment()
        if message:
            return {'error': message}

        session.add_all(charge.get_receipt_items_to_add())
        session.commit()

        return {'stripe_intent': charge.intent,
                'success_url': 'confirm?id={}&message={}'.format(id, 'Payment accepted!'),
                'cancel_url': 'cancel_payment'}

    @requires_account()
    def update_account(self, session, id, **params):
        if cherrypy.request.method != 'POST':
            raise HTTPRedirect('homepage')

        message = ''
        owner_attendee = None
        account = session.attendee_account(id)
        return_to = params.get('return_to', '../preregistration/homepage')
        page = (return_to + '?message=') if '?' not in return_to else (return_to + '&message=')

        if account != session.current_attendee_account():
            admin = session.current_admin_account()
            if admin and not admin.full_registration_admin:
                raise HTTPRedirect(f'{page}You cannot change attendee account details.')
            elif not admin:
                raise HTTPRedirect(f'{page}This is not your account.')

        if not c.LOCAL_ACCOUNTS_DISABLED:
            owner_id = params.get('owner_id', '')
            if not owner_id and account.valid_adults:
                message = "Please select a registration to be the account owner."
            elif owner_id:
                owner_attendee = session.get(Attendee, owner_id)
            
            if (not owner_attendee or owner_attendee not in account.valid_adults) and account.valid_adults:
                message = "Please select a valid registration over 17 years old to be the account owner."
        else:
            message = message or valid_email(params.get('account_email'))
            if not message:
                account.email = params.get('account_email')
                message = 'Account email updated.'
            raise HTTPRedirect(f'{page}{message}')

        password = params.get('current_password')

        if not password:
            message = 'Please enter your current password to make changes to your account.'
        elif not bcrypt.hashpw(password.encode('utf-8'),
                               account.hashed.encode('utf-8')) == account.hashed.encode('utf-8'):
            message = 'Incorrect password.'

        if not message:
            if params.get('new_password') == '':
                new_password = None
                confirm_password = None
            else:
                new_password = params.get('new_password')
                confirm_password = params.get('confirm_password')
            message = message or check_account(session, params.get('account_email'), new_password, confirm_password,
                                               False, new_password, account.email)

        if not message:
            if new_password:
                account.hashed = create_new_hash(new_password)
            account.email = params.get('account_email')
            account.set_account_owner(owner_attendee)
            message = 'Account information updated successfully.'
        raise HTTPRedirect(f'{page}{message}')

    def reset_password(self, session, **params):
        account_term = f"{c.OIDC_ACCOUNT_NAME} account" if c.OIDC_ACCOUNT_NAME else "account"
        oidc_message = f"Your {account_term} password is not set here."
        if c.LOCAL_ACCOUNTS_DISABLED:
            raise HTTPRedirect(f'../landing/index?message={oidc_message}')

        if 'account_email' in params:
            account_email = params['account_email']
            account = session.query(AttendeeAccount).filter_by(
                normalized_email=normalize_email_legacy(account_email)).first()

            if 'admin_url' in params:
                success_url = "../{}message=Password reset email sent.".format(params['admin_url'])
                sso_url = "../{}message=SSO accounts do not have passwords.".format(params['admin_url'])
            else:
                success_url = "../landing/index?message=Check your email for a password reset link."
                if c.OIDC_ENABLED:
                    sso_url = f'../landing/index?message={oidc_message}'
                else:
                    sso_url = "../landing/index?message=Please log in via the staff login link!"

            if not account:
                if c.OIDC_ENABLED:
                    raise HTTPRedirect(f"../landing/index?message=Please log in with your {account_term}.")
                elif c.SSO_EMAIL_DOMAINS:
                    local, domain = normalize_email(account_email, split_address=True)
                    if domain in c.SSO_EMAIL_DOMAINS:
                        raise HTTPRedirect(sso_url)

                # Avoid letting attendees de facto search for other attendees by email
                raise HTTPRedirect(success_url)

            # No password resets for SSO accounts; if they have a PasswordReset that's their claim token
            if account.is_sso_account:
                raise HTTPRedirect(sso_url)

            if account.password_reset:
                session.delete(account.password_reset)
                session.commit()

            token = secrets.token_urlsafe(64)
            session.add(PasswordReset(attendee_account=account, hashed=token))

            EmailService.queue_email(session, 'attendee_password_reset', account,
                                     data={'token': token}, replace_unsent=True)

            raise HTTPRedirect(success_url)
        return {}

    def new_password_setup(self, session, account_email, token, message='', **params):
        if 'id' in params:
            account = session.attendee_account(params['id'])
        else:
            account = session.query(AttendeeAccount).filter_by(
                normalized_email=normalize_email_legacy(account_email)).first()
        # A claim link is not a password reset. It stores its secret in token and leaves hashed empty, so
        # this page treats an empty hashed as no reset link and requires a non-empty token.
        if not account or not account.password_reset or not account.password_reset.hashed:
            message = 'Invalid link. This link may have already been used or replaced.'
        elif account.password_reset.is_expired:
            message = 'This link has expired. Please use the "forgot password" option to get a new link.'
        elif not token or token != account.password_reset.hashed:
            message = 'Invalid token. Did you copy the URL correctly?'

        if message:
            raise HTTPRedirect('../landing/index?message={}', message)

        if cherrypy.request.method == 'POST':
            account_password = params.get('account_password')
            message = check_account(session, account_email, account_password,
                                    params.get('confirm_password'), False, True, account.email)

            if not message:
                account.email = normalize_email(account_email)
                account.hashed = create_new_hash(account_password)
                session.delete(account.password_reset)
                for attendee in account.attendees:
                    # Make sure only this account manages the attendee if c.ONE_MANAGER_PER_BADGE is set
                    # This lets us keep attendees under the prior account until their new account is confirmed
                    session.add_attendee_to_account(attendee, account)
                cherrypy.session['attendee_account_id'] = account.id
                raise HTTPRedirect('../preregistration/homepage?message={}', "Success!")

        return {
            'is_new': account.hashed == '',
            'message': message,
            'token': token,
            'id': account.id,
            'account_email': account_email,
        }

    def claim_account(self, session, sso_claim_token, message='', **params):
        logged_in_account = session.current_attendee_account()
        sso_id = logged_in_account.sso_id if logged_in_account else None
        try:
            attendee_account, admin_account = OIDC.process_account_claim_token(session, sso_claim_token, sso_id,
                                                                               logged_in_account, dry_run=True)
        except ValueError as e:
            return {
                'logged_in_account': logged_in_account,
                'claim_error': e,
                'message': message,
            }
        
        success_message = f"You have successfully claimed {'your badges' if len(attendee_account.valid_attendees) > 1 else 'your badge'}!"
        if attendee_account and attendee_account.sso_id and (not admin_account or admin_account.sso_id):
            raise HTTPRedirect('homepage?message={}', success_message)
        
        if cherrypy.request.method == 'POST':
            if not logged_in_account:
                message = f'Please create or log into a {c.OIDC_ACCOUNT_NAME} account first.'
            elif not logged_in_account.sso_id:
                message = f"Your {c.OIDC_ACCOUNT_NAME} account is invalid. Please contact us at {email_only(c.CONTACT_EMAIL)}."

            if not message:
                OIDC.process_account_claim_token(session, sso_claim_token, logged_in_account.sso_id, logged_in_account)
                raise HTTPRedirect('homepage?message={}', success_message)

        return {
            'logged_in_account': logged_in_account,
            'attendee_account': attendee_account,
            'admin_account': admin_account,
            'sso_claim_token': sso_claim_token,
            'message': message,
        }
    
    def switch_account(self, session, **params):
        pass

    @id_required(Attendee)
    @requires_account(Attendee)
    def guest_food(self, session, id):
        attendee = session.attendee(id)
        assert attendee.badge_type == c.GUEST_BADGE, 'This form is for guests only'
        raise HTTPRedirect('../staffing/food_restrictions?id={}', id)

    def credit_card_retry(self):
        return {}

    # TODO: figure out if this is the best way to handle the issue of people not getting shirts
    # TODO: this may be all now-dead one-time code (attendee.owed_shirt doesn't exist anymore)
    def shirt_reorder(self, session, message='', **params):
        attendee = session.attendee(params, restricted=True)
        assert attendee.owed_shirt, "There's no record of {} being owed a tshirt".format(attendee.full_name)
        if 'address' in params:
            if attendee.shirt in [c.NO_SHIRT, c.SIZE_UNKNOWN]:
                message = 'Please select a shirt size.'
            elif not attendee.address:
                message = 'Your address is required.'
            else:
                raise HTTPRedirect('shirt?id={}', attendee.id)
        elif attendee.address:
            message = "We've recorded your shirt size and address, which you may update anytime before Jan 31st."

        return {
            'message': message,
            'attendee': attendee
        }
