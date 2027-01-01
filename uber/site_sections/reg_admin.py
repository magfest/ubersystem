from itertools import chain
from uber.models.attendee import AttendeeAccount

import cherrypy
import logging
import math
import pytz
import re
import six
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from sqlalchemy import or_, func, and_
from sqlalchemy.types import String
from sqlalchemy.orm import joinedload, selectinload, subqueryload
from sqlalchemy.orm.exc import NoResultFound

from uber.config import c
from uber.custom_tags import datetime_local_filter, time_day_local, pluralize, format_currency, readable_join
from uber.decorators import ajax, all_renderable, csv_file, not_site_mappable, site_mappable
from uber.errors import HTTPRedirect
from uber.models import AdminAccount, ApiJob, ArtShowApplication, Attendee, BadgeWaitlistSignup, Group, ModelReceipt, ReceiptItem, \
    ReceiptInfo, ReceiptTransaction, Tracking, WorkstationAssignment, EscalationTicket
from uber.site_sections import devtools
from uber.utils import check, get_api_service_from_server, normalize_email, normalize_email_legacy, valid_email, \
    TaskUtils, Order, groupify
from uber.payments import ReceiptManager, RefundRequest


log = logging.getLogger(__name__)


def _search(all_processor_txns, text):
    receipt_txns = all_processor_txns.outerjoin(ReceiptTransaction.receipt_info)
    check_list = []
    
    terms = text.split()
    if len(terms) == 1 \
                    and re.match('^[a-z0-9]{8}-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{12}$', terms[0]):
        id_list = [ReceiptTransaction.id == terms[0],
                   ReceiptTransaction.receipt_id == terms[0],
                   ReceiptTransaction.receipt_info_id == terms[0],
                   ReceiptTransaction.refunded_txn_id == terms[0],
                   ModelReceipt.owner_id == terms[0]
                   ]

        return receipt_txns.filter(or_(*id_list)), ''
    
    for attr in [col for col in ReceiptTransaction().__table__.columns if isinstance(col.type, String)]:
        if attr != ReceiptTransaction.desc:
            check_list.append(attr.ilike('%' + text + '%'))

    check_list.append(ModelReceipt.owner_model == text)
    if terms[0].isdigit() and len(terms[0]) < 5:
        check_list.append(ModelReceipt.invoice_num == text)

    for attr in [ReceiptInfo.terminal_id, ReceiptInfo.reference_id]:
        check_list.append(and_(ReceiptTransaction.receipt_info_id != None, attr.ilike('%' + text + '%')))

    return receipt_txns.filter(or_(*check_list)), ''





def check_custom_receipt_item_txn(params, is_txn=False):
    from decimal import Decimal
    if not params.get('amount'):
        return "You must enter a positive or negative amount."

    try:
        amount = Decimal(params['amount'])
    except Exception:
        return "The amount must be a number."

    if amount > 999999 or amount < -999999:
        return "Please enter a realistic number for the amount."
    if amount == 0:
        return "You cannot enter an amount of 0."

    if is_txn:
        if not params.get('method'):
            return "You must choose a payment method."
        if Decimal(params['amount']) < 0 and not params.get('desc'):
            return "You must enter a description when adding a refund."
    elif not params.get('desc'):
        return "You must describe the item you are adding or crediting."


def revert_receipt_item(session, item):
    receipt = item.receipt
    model = session.get_model_by_receipt(receipt)
    new_model = model.__class__(**model.to_dict())
    for col_name in item.revert_change:
        setattr(new_model, col_name, item.revert_change[col_name])

    for col_name in item.revert_change:
        ReceiptManager.process_receipt_change(model, col_name, receipt=receipt, new_model=new_model)
        model.apply(item.revert_change, restricted=False)

    error = check(model)
    if not error:
        session.add(model)

    return error


def comped_receipt_item(item):
    return ReceiptItem(receipt_id=item.receipt.id,
                       department=item.department,
                       category=c.ITEM_COMP,
                       desc="Credit for " + item.desc,
                       amount=item.amount * -1,
                       count=item.count,
                       who=AdminAccount.admin_name() or 'non-admin',
                       )


def assign_account_by_email(session, attendee, account_email, notify=False):
    """Move a badge to the account for an email, creating the account if none exists.

    With notify, an existing account gets "New Badge Added" and a new SSO account gets its claim email. A new
    local account gets its password setup email either way, from set_up_new_account.
    """
    from uber.auth import OIDC
    from uber.email import EmailService
    from uber.site_sections.preregistration import set_up_new_account

    if attendee.cannot_reassign_reason:
        return "{} was not moved. {}".format(attendee.full_name, attendee.cannot_reassign_reason)

    account = session.query(AttendeeAccount).filter_by(normalized_email=normalize_email_legacy(account_email)).first()

    # It's too confusing for an admin to move someone to a new account and still see them on their old account
    leave_old_accounts = c.ONE_MANAGER_PER_BADGE

    if not account:
        if leave_old_accounts:
            attendee.managers.clear()
        set_up_new_account(session, attendee, account_email)
        message = "New account made for {} under email {}.".format(attendee.full_name, account_email)
        # Read from the badge: the new account is not flushed yet, so a query would not find it
        new_account = next((manager for manager in attendee.managers if manager in session.new), None)
        if notify and c.OIDC_ENABLED and new_account and new_account.is_sso_account:
            OIDC.send_claim_token(session, new_account)
            message += ' A "Claim Your Badge" email was queued.'
        session.commit()
        return message
    else:
        session.add_attendee_to_account(attendee, account)
        if account not in attendee.managers:
            # add_attendee_to_account refuses when the badge's admin account uses a different login
            return "{} was not moved to account {}; the server refused the move. Report this to DevOps.".format(
                attendee.full_name, account_email)
        # Old accounts are removed after the move, so a refused move leaves the badge where it was
        if leave_old_accounts:
            for old_account in [manager for manager in attendee.managers if manager != account]:
                attendee.managers.remove(old_account)
        message = "{} is now being managed by account {}.".format(attendee.full_name, account_email)
        if notify:
            EmailService.queue_email(session, 'attendee_account_attendee_added', account, data={'attendee': attendee})
            message += ' A "New Badge Added" email was queued.'
        session.commit()
        return message


# Pages that move badges between accounts, by Tracking.page. Pages missing here show their path.
MOVE_PAGE_LABELS = {
    '/reg_admin/orphaned_attendees': 'Reassign, or Attendees Without Accounts',
    '/reg_admin/add_multiple_accounts': 'Attendees Without Accounts, selected badges',
    '/reg_admin/add_all_accounts': 'Attendees Without Accounts, all badges',
    '/registration/add_existing_account': 'Badge form, add to an existing account',
    '/guest_admin/open_checklist': 'Open Checklist',
    '/panels_admin/create_badge': 'Panels, Add New Badge',
    '/mits_admin/create_badge': 'MITS, Add New Badge',
    '/preregistration/claim_badge': 'Attendee claimed the badge',
    '/preregistration/start_badge_transfer': 'Badge transfer',
    '/preregistration/transfer_badge': 'Badge transfer',
}


def move_page_label(page):
    """Name the action behind a Tracking.page path. Outside a web request, CherryPy reports the path as '/'."""
    return MOVE_PAGE_LABELS.get(page, page) if page not in ('', '/') else 'Background task or script'


@dataclass
class BadgeMove:
    when: datetime
    added: bool
    badge_name: str
    who: str
    supervisor: str
    page: str
    badge: Attendee | None = None
    badge_recorded: bool = True
    now_on: list = field(default_factory=list)

    @property
    def how(self):
        return move_page_label(self.page)


def _logged_badge(row):
    """Return the badge id and name a collection Tracking row recorded.

    Rows logged before February 2026 hold only the repr, with no links and no id. The repr switches to double
    quotes when a name holds an apostrophe.
    """
    badge_id = row.links[len('attendee('):-1] if row.links.startswith('attendee(') else None
    name = re.match(r"""<Attendee full_name=(['"])(.*?)\1>""", row.data)
    return badge_id, name.group(2) if name else ''


def account_badge_moves(session, account):
    """List badges added to or removed from an account, newest first.

    Reads the collection Tracking rows filed under the account (indexed by fk_id), not a links search, which
    scans the whole table. A deleted badge keeps the name its log entry recorded.
    """
    rows = session.query(Tracking).filter(Tracking.model == 'AttendeeAccount', Tracking.fk_id == account.id,
                                          Tracking.action.in_([c.ITEM_ADDED, c.ITEM_REMOVED])
                                          ).order_by(Tracking.when.desc()).all()
    logged = {row.id: _logged_badge(row) for row in rows}
    badge_ids = {badge_id for badge_id, _ in logged.values() if badge_id}
    badges = {badge.id: badge for badge in session.query(Attendee).filter(Attendee.id.in_(badge_ids)
                                                                          ).options(selectinload(Attendee.managers))}

    moves = []
    for row in rows:
        badge_id, logged_name = logged[row.id]
        badge = badges.get(badge_id)
        moves.append(BadgeMove(
            when=row.when, added=row.action == c.ITEM_ADDED, who=row.who, supervisor=row.supervisor, page=row.page,
            badge=badge, badge_name=badge.full_name if badge else logged_name, badge_recorded=bool(badge_id),
            now_on=list(badge.managers) if badge else []))
    return moves


def _waitlist_signup_search(search_text):
    return or_(*[column.ilike('%' + search_text + '%') for column in (
        BadgeWaitlistSignup.email, BadgeWaitlistSignup.first_name,
        BadgeWaitlistSignup.last_name, BadgeWaitlistSignup.legal_name)])


@all_renderable()
class Root:
    def automated_transactions(self, session, message='', page='0',
                               search_text='', order='-added', closed='', on_hold=''):
        if c.DEV_BOX and not int(page):
            page = 1

        all_processor_txns = session.query(ReceiptTransaction).filter(or_(
            ReceiptTransaction.intent_id != '',
            ReceiptTransaction.charge_id != '',
            ReceiptTransaction.refund_id != ''))
        if on_hold:
            all_processor_txns = all_processor_txns.filter(ReceiptTransaction.on_hold == True)
        elif not closed:
            all_processor_txns = all_processor_txns.join(ModelReceipt).filter(ModelReceipt.closed == None)
        total_count = all_processor_txns.count()
        payment_count = all_processor_txns.filter(ReceiptTransaction.amount > 0).count()
        refund_count = all_processor_txns.filter(ReceiptTransaction.amount < 0).count()
        count = 0
        search_text = search_text.strip()
        if search_text:
            search_results, message = _search(all_processor_txns, search_text)
            if search_results and search_results.count():
                receipt_txns = search_results
                count = receipt_txns.count()
                if count == total_count:
                    message = 'Every transaction matched this search.'
            elif not message:
                message = 'No matches found.'
        if not count:
            receipt_txns = all_processor_txns.outerjoin(ReceiptTransaction.receipt_info)
            count = receipt_txns.count()

        receipt_txns = receipt_txns.order(order)

        page = int(page)
        if search_text:
            page = page or 1

        pages = range(1, int(math.ceil(count / 100)) + 1)
        receipt_txns = receipt_txns[-100 + 100*page: 100*page] if page else []

        return {
            'message':        message if isinstance(message, str) else message[-1],
            'page':           page,
            'pages':          pages,
            'closed': closed,
            'on_hold': on_hold,
            'search_text':    search_text,
            'search_results': bool(search_text),
            'receipt_txns':   receipt_txns,
            'order':          Order(order),
            'search_count':   count,
            'total_count':    total_count,
            'payment_count': payment_count,
            'refund_count': refund_count,
            'processors': {
                c.STRIPE: "Authorize.net" if c.AUTHORIZENET_LOGIN_ID else "Stripe",
                c.SQUARE: "SPIn" if c.SPIN_TERMINAL_AUTH_KEY else "Square",
                c.MANUAL: "Stripe"},
        }
    
    def escalation_tickets(self, session, message='', closed=''):
        escalation_tickets = session.query(EscalationTicket)
        if not closed:
            escalation_tickets = escalation_tickets.filter(EscalationTicket.resolved == None)
        return {
            'message': message,
            'closed': closed,
            'total_count': escalation_tickets.count(),
            'tickets': escalation_tickets.options(joinedload(EscalationTicket.attendees))
        }

    @ajax
    def update_escalation_ticket(self, session, id, resolve=None, unresolve=None, **params):
        try:
            ticket = session.escalation_ticket(id)
        except NoResultFound:
            return {'success': False, 'message': "Ticket not found!"}
        
        ticket.apply(params)
        message = "Ticket updated"
        if resolve:
            ticket.resolved = datetime.now()
            message = message + " and resolved"
        elif unresolve:
            ticket.resolved = None
            message = message + " and marked as unresolved"

        session.commit()

        return {
            'success': True,
            'message': message + ".",
            'resolved': '' if not ticket.resolved else f"Resolved {time_day_local(ticket.resolved)}"
            }
    
    @ajax
    def delete_escalation_ticket(self, session, id, **params):
        try:
            ticket = session.escalation_ticket(id)
        except NoResultFound:
            return {'success': False, 'message': "Ticket not found!"}
        
        session.delete(ticket)
        session.commit()
        return {'success': True, 'message': "Ticket deleted."}
    
    def receipt_items(self, session, id, message='', highlight_id=''):
        group_leader_receipt = None
        group_processing_fee = 0
        refund_txn_candidates = []

        try:
            model = session.attendee(id)
            if model.in_promo_code_group and model.promo_code.group.buyer:
                group_leader_receipt = session.get_receipt_by_model(model.promo_code.group.buyer)
                potential_refund_amount = model.promo_code.cost * 100
                if group_leader_receipt:
                    refundable_txns = sorted([txn for txn in group_leader_receipt.refundable_txns
                                              if txn.amount_left >= potential_refund_amount], key=lambda x: x.added)
                    if refundable_txns:
                        group_processing_fee = refundable_txns[0].calc_processing_fee(potential_refund_amount)
        except NoResultFound:
            try:
                model = session.group(id)
            except NoResultFound:
                model = session.art_show_application(id)

        options = [joinedload(ModelReceipt.receipt_items),
                   joinedload(ModelReceipt.receipt_txns).joinedload(ReceiptTransaction.receipt_info)]

        receipt = session.get_receipt_by_model(model, options=options)
        if receipt:
            receipt.changes = session.query(Tracking).filter(
                or_(Tracking.links.like('%model_receipt({})%'
                                        .format(receipt.id)),
                    and_(Tracking.model == 'ModelReceipt',
                    Tracking.fk_id == receipt.id))).order_by(Tracking.when).all()
            if receipt.current_receipt_amount < 0:
                refund_amount = receipt.current_receipt_amount * -1
                for txn in receipt.refundable_txns:
                    if txn.amount_left >= refund_amount:
                        refund_txn_candidates.append(txn.id)

        other_receipts = set()
        if isinstance(model, Attendee):
            other_receipt = session.get_receipt_by_model(model.art_show_application, options=options)
            if other_receipt:
                other_receipt.changes = session.query(Tracking).filter(
                    or_(Tracking.links.like('%model_receipt({})%'
                                            .format(other_receipt.id)),
                        and_(Tracking.model == 'ModelReceipt',
                        Tracking.fk_id == other_receipt.id))).order_by(Tracking.when).all()
                other_receipts.add(other_receipt)

        closed_receipts = set()
        closed_receipt_query = session.query(ModelReceipt).filter(ModelReceipt.owner_id == id,
                                                             ModelReceipt.owner_model == model.__class__.__name__,
                                                             ModelReceipt.closed != None).options(*options)  # noqa: E711
        for closed_receipt in closed_receipt_query:
            closed_receipt.changes = session.query(Tracking).filter(
                or_(Tracking.links.like('%model_receipt({})%'
                                        .format(closed_receipt.id)),
                    and_(Tracking.model == 'ModelReceipt',
                    Tracking.fk_id == closed_receipt.id))).order_by(Tracking.when).all()
            closed_receipts.add(closed_receipt)

        return {
            'attendee': model if isinstance(model, Attendee) else None,
            'group': model if isinstance(model, Group) else None,
            'art_show_app': model if isinstance(model, ArtShowApplication) else None,
            'group_leader_receipt_id': group_leader_receipt.id if group_leader_receipt else None,
            'group_processing_fee': group_processing_fee,
            'active_receipt': receipt,
            'other_receipts': other_receipts,
            'closed_receipts': closed_receipts,
            'message': message,
            'highlight_id': highlight_id,
            'processors': {
                c.STRIPE: "Authorize.net" if c.AUTHORIZENET_LOGIN_ID else "Stripe",
                c.SQUARE: "SPIn" if c.SPIN_TERMINAL_AUTH_KEY else "Square",
                c.MANUAL: "Stripe"},
            'refund_txn_candidates': refund_txn_candidates,
        }
    
    def receipt_items_guide(self, session, message=''):
        return {
            'message': message,
            'processors': {
                c.STRIPE: "Authorize.net" if c.AUTHORIZENET_LOGIN_ID else "Stripe",
                c.SQUARE: "SPIn" if c.SPIN_TERMINAL_AUTH_KEY else "Square",
                c.MANUAL: "Stripe"}
        }

    @not_site_mappable
    def create_receipt(self, session, id='', blank=False):
        try:
            model = session.attendee(id)
        except NoResultFound:
            try:
                model = session.group(id)
            except NoResultFound:
                model = session.art_show_application(id)
        session.get_receipt_by_model(model, create_if_none="BLANK" if blank else "DEFAULT")

        raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}', model.id,
                           "{} receipt created.".format("Blank" if blank else "Default"))
    
    def edit_receipt_item(self, session, **params):
        item = session.receipt_item(params)
        txn_id = params.get('receipt_txn_id', None)

        if txn_id:
            receipt_txn = session.receipt_transaction(params.get('receipt_txn_id'))
            item.receipt_txn = receipt_txn
            if not item.closed:
                item.closed = receipt_txn.added
        elif txn_id == '':
            item.closed = None
            item.receipt_txn = None
        
        message = check(item)
        if message:
            session.rollback()
        else:
            message = "Receipt item updated."

        model = session.get_model_by_receipt(item.receipt)
        raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}', model.id, message)

    @ajax
    def add_receipt_item(self, session, id='', **params):
        from decimal import Decimal

        receipt = session.model_receipt(id)

        message = check_custom_receipt_item_txn(params)
        if message:
            return {'error': message}

        amount = Decimal(params.get('amount', 0))

        if params.get('item_type', '') == 'credit':
            amount = amount * -1

        count = params.get('count')
        if count:
            try:
                count = int(params['count'])
            except Exception:
                return {'error': "The count must be a number."}

        session.add(ReceiptItem(purchaser_id=ReceiptManager.get_purchaser_id(receipt) if amount > 0 else None,
                                receipt_id=receipt.id,
                                department=params.get('department', c.OTHER_RECEIPT_ITEM),
                                category=params.get('category', c.OTHER),
                                desc=params['desc'],
                                amount=amount * 100,
                                count=int(count or 1),
                                who=AdminAccount.admin_name() or 'non-admin'
                                ))

        try:
            session.commit()
        except Exception:
            return {'error': "Encountered an exception while trying to save item."}

        return {'success': True}

    @ajax
    def remove_receipt_item(self, session, id='', **params):
        try:
            item_or_txn = session.receipt_item(id)
        except NoResultFound:
            item_or_txn = session.receipt_transaction(id)

        if item_or_txn.cannot_delete_reason:
            return {'error': item_or_txn.cannot_delete_reason}

        if isinstance(item_or_txn, ReceiptTransaction):
            for item in item_or_txn.receipt_items:
                item.closed = None
                item.receipt_txn = None
                session.add(item)

        receipt = item_or_txn.receipt

        session.delete(item_or_txn)
        session.commit()

        return {
            'removed': id,
            'new_total': receipt.total_str,
        }

    @ajax
    def comp_receipt_item(self, session, id='', **params):
        item = session.receipt_item(id)
        credit_item = comped_receipt_item(item)
        session.add(credit_item)
        item.comped = True
        session.commit()

        return {'success': True}

    @ajax
    def undo_receipt_item(self, session, id='', **params):
        item = session.receipt_item(id)
        message = revert_receipt_item(session, item)

        if message:
            session.rollback()
            return {'error': message}

        item.reverted = True
        session.commit()

        return {'success': True}

    @ajax
    def comp_refund_receipt_item(self, session, id='', **params):
        item = session.receipt_item(id)

        if item.receipt_txn and item.receipt_txn.amount_left:
            refund_amount = min(item.amount * item.count, item.receipt_txn.amount_left)
            try:
                refund = RefundRequest(session, item.receipt_txn, amount=refund_amount,
                                       method=item.receipt_txn.method, who=AdminAccount.admin_name())
            except ValueError as e:
                return {'error': e}

            # Add credit item first so that the refund is attached to it
            credit_item = comped_receipt_item(item)
            session.add(credit_item)
            session.commit()
            session.refresh(item.receipt)

            error = refund.process_refund(department=item.receipt_txn.department)
            if error:
                session.rollback()
                session.add_all(refund.items_to_add)
                return {'error': error}

            model = session.get_model_by_receipt(item.receipt)
            if isinstance(model, Attendee) and model.paid == c.HAS_PAID:
                model.paid = c.REFUNDED
                session.merge(model)

            if refund.refund_str == 'voided':
                # We had to void the payment so we need to update all other matching transactions and their receipts
                matching_txns = session.query(ReceiptTransaction).filter_by(
                    intent_id=item.receipt_txn.intent_id).filter(ReceiptTransaction.id != item.receipt_txn.id)
                for txn in matching_txns:
                    session.add(txn)
                    txn.refunded = txn.amount
                    refund_id = str(refund.response_id) or getattr(refund, 'ref_id')
                    refund.receipt_manager.create_refund_transaction(txn,
                                                                     "Automatic void of transaction " +
                                                                     txn.stripe_id, refund_id,
                                                                     txn.amount, method=refund.method)
                    refund.receipt_manager.update_transaction_refund(txn, txn.amount)
                    for voided_item in txn.receipt_items:
                        # We don't do this in other refund cases, but
                        # voiding is roughly equivalent to cancelling
                        session.add(voided_item)
                        voided_item.closed = None
                        voided_item.receipt_txn = None

            message_add = f" and its transaction {refund.refund_str}."
            session.add_all(refund.items_to_add)
        else:
            message_add = ". Its corresponding transaction was already fully refunded."

        item.comped = True
        session.commit()
        session.check_receipt_closed(item.receipt)

        return {'message': "Item comped{}".format(message_add)}

    @ajax
    def undo_refund_receipt_item(self, session, id='', **params):
        item = session.receipt_item(id)
        message = revert_receipt_item(session, item)

        if message:
            session.rollback()
            return {'error': message}
        
        session.commit()
        session.refresh(item.receipt)

        if item.receipt_txn and item.receipt_txn.amount_left:
            refund_amount = min(item.amount * item.count, item.receipt_txn.amount_left)
            if params.get('exclude_fees') and params['exclude_fees'].strip().lower() not in ('f', 'false', 'n', 'no', '0'):
                processing_fees = item.receipt_txn.calc_processing_fee(refund_amount)
                session.add(ReceiptItem(
                    purchaser_id=ReceiptManager.get_purchaser_id(item.receipt),
                    receipt_id=item.receipt.id,
                    department=c.OTHER_RECEIPT_ITEM,
                    category=c.PROCESSING_FEES,
                    desc=f"Processing Fees for Refunding {item.desc}",
                    amount=processing_fees,
                    who=AdminAccount.admin_name() or 'non-admin',
                    txn_id=item.txn_id,
                    closed=datetime.now()
                ))
                refund_amount -= processing_fees

            try:
                refund = RefundRequest(session, item.receipt_txn, amount=refund_amount,
                                       method=item.receipt_txn.method, who=AdminAccount.admin_name())
            except ValueError as e:
                return {'error': e}

            error = refund.process_refund(department=item.receipt_txn.department)
            if error:
                session.rollback()
                session.add_all(refund.items_to_add)
                return {'error': error}

            model = session.get_model_by_receipt(item.receipt)
            if isinstance(model, Attendee) and model.paid == c.HAS_PAID:
                model.paid = c.REFUNDED
                session.merge(model)

            message_add = f" and its transaction {refund.refund_str}."
            session.add_all(refund.items_to_add)
        else:
            message_add = ". Its corresponding transaction was already fully refunded."

        item.reverted = True
        session.commit()
        session.check_receipt_closed(item.receipt)

        return {'message': "Item reverted{}".format(message_add)}

    @ajax
    def add_receipt_txn(self, session, id='', **params):
        from decimal import Decimal

        receipt = session.model_receipt(id)
        model = session.get_model_by_receipt(receipt)

        message = check_custom_receipt_item_txn(params, is_txn=True)
        if message:
            return {'error': message}

        amount = Decimal(params.get('amount', 0))

        if params.get('txn_type', '') == 'refund':
            amount = amount * -1
            if isinstance(model, Attendee) and model.paid == c.HAS_PAID:
                model.paid = c.REFUNDED
                session.add(model)

        new_txn = ReceiptTransaction(receipt_id=receipt.id,
                                     department=receipt.default_department,
                                     amount=amount * 100,
                                     method=params.get('method'),
                                     desc=params['desc'],
                                     who=AdminAccount.admin_name() or 'non-admin'
                                     )
        session.add(new_txn)

        try:
            session.commit()
        except Exception:
            session.rollback()
            return {'error': "Encountered an exception while trying to save transaction."}

        session.refresh(receipt)
        if receipt.current_amount_owed == 0:
            for item in receipt.open_receipt_items:
                if item.receipt_txn:
                    item.closed = item.receipt_txn.added
                else:
                    item.txn_id = new_txn.id
                    item.closed = new_txn.added
                session.add(item)
            if isinstance(model, Attendee) and model.paid == c.NOT_PAID:
                model.paid = c.HAS_PAID

            session.commit()

        return {'success': True}

    @ajax
    def cancel_receipt_txn(self, session, id='', **params):
        txn = session.receipt_transaction(id)

        if txn.charge_id:
            return {'error': "You cannot cancel a completed Stripe payment."}

        if txn.intent_id and not c.AUTHORIZENET_LOGIN_ID:
            error = txn.check_stripe_id()
            if error:
                return {'error': "Error while checking this transaction: " + error}
            charge_id = txn.check_paid_from_stripe(session)
            if charge_id:
                return {'error': "Stripe indicates that this payment has already completed."}

        txn.cancelled = datetime.now()
        for item in txn.receipt_items:
            item.closed = None
            item.txn_id = None
            session.add(item)
        txn.receipt_items = []
        session.commit()

        return {
            'cancelled': id,
            'time': datetime_local_filter(txn.cancelled),
            'new_total': txn.receipt.total_str,
        }

    @ajax
    def refresh_receipt_txn(self, session, id='', **params):
        txn = session.receipt_transaction(id)
        messages = []

        error = txn.check_stripe_id()
        if not error:
            if txn.intent_id and not txn.charge_id:
                charge_id = txn.check_paid_from_stripe(session)
                if charge_id:
                    messages.append("Transaction marked as paid from Stripe.")

            if txn.amount_left > 0:
                prior_amount = txn.amount - txn.amount_left
                new_amount, last_refund_id = txn.update_amount_refunded()
                if prior_amount < new_amount:
                    messages.append("Refund amount updated from {} to {}.".format(format_currency(prior_amount / 100),
                                                                                  format_currency(new_amount / 100)))
                    session.add(ReceiptTransaction(
                        receipt_id=txn.receipt_id,
                        refund_id=last_refund_id,
                        department=txn.receipt.default_department,
                        amount=(new_amount - prior_amount) * -1,
                        receipt_items=txn.receipt.open_credit_items,
                        desc="Automatic refund of Stripe transaction " + txn.stripe_id,
                        who=AdminAccount.admin_name() or 'non-admin'
                    ))
                    for item in txn.receipt.open_credit_items:
                        item.closed = datetime.now()

            session.commit()
        else:
            messages.append("Error while refreshing from Stripe: " + error)

        return {
            'refresh': bool(messages),
            'message': ' '.join(messages) if messages else "Transaction already up-to-date.",
        }

    @ajax
    def resend_receipt(self, session, id, **params):
        from uber.tasks.registration import send_receipt_email
        txn = session.receipt_transaction(id)
        if not txn.receipt_info:
            return {'error': "There is no receipt info for this transaction!"}

        send_receipt_email.delay(txn.receipt_info.id)
        return {}

    @not_site_mappable
    def settle_up(self, session, id=''):
        txn = session.receipt_transaction(id)
        receipt = txn.receipt
        refund_amount = receipt.current_receipt_amount * -1
        if refund_amount <= 0:
            raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}',
                               session.get_model_by_receipt(receipt).id,
                               "We do not owe any money on this receipt!")
        elif not txn.refundable:
            raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}',
                               session.get_model_by_receipt(receipt).id,
                               "This transaction cannot be refunded automatically.")
        elif txn.amount_left < refund_amount:
            raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}',
                               session.get_model_by_receipt(receipt).id,
                               f"This transaction does not have {format_currency(refund_amount / 100)}"
                               " left to refund!")

        error = ''
        try:
            refund = RefundRequest(session, txn, amount=refund_amount,
                                   method=txn.method, who=AdminAccount.admin_name())
        except ValueError as e:
            error = e

        if not error:
            error = refund.process_refund(department=txn.department)
        if error:
            session.rollback()
            session.add_all(refund.items_to_add)
            raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}',
                               session.get_model_by_receipt(receipt).id, error)

        session.add_all(refund.items_to_add)
        session.commit()
        session.check_receipt_closed(receipt)

        raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}',
                           session.get_model_by_receipt(receipt).id,
                           f"{format_currency(refund_amount / 100)} refunded.")

    @not_site_mappable
    def process_full_refund(self, session, id='', attendee_id='', group_id='', exclude_fees=False):
        receipt = session.model_receipt(id)
        refund_total = 0
        group_leader_receipt = None
        group_refund_amount = 0

        if attendee_id:
            model = session.attendee(attendee_id)
            if model.in_promo_code_group and model.promo_code.group.buyer:
                group_leader_receipt = session.get_receipt_by_model(model.promo_code.group.buyer)
                group_refund_amount = model.promo_code.cost * 100
        elif group_id:
            model = session.group(group_id)

        if session.get_receipt_by_model(model) == receipt:
            refund_total, error = receipt.process_full_refund(
                session, model, who=AdminAccount.admin_name() or 'non-admin', exclude_fees=exclude_fees)

            if error:
                raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}',
                                   attendee_id or group_id,
                                   f"Error while cancelling {model.full_name if attendee_id else model.name}: {error}")

            receipt.closed = datetime.now()
            session.add(receipt)

        if attendee_id:
            model.badge_status = c.REFUNDED_STATUS
            model.paid = c.REFUNDED

        if group_id:
            model.status = c.CANCELLED

        session.add(model)
        session.commit()

        if group_refund_amount:
            if refund_total:
                error_start = f"This attendee was refunded {format_currency(refund_total / 100)}, but their"
            else:
                error_start = "This attendee's"

            txn = sorted([txn for txn in group_leader_receipt.refundable_txns
                          if txn.amount_left >= group_refund_amount], key=lambda x: x.added)[0]
            if not txn:
                message = f"{error_start} group leader could not be refunded because "\
                    f"there wasn't a transaction with enough money left on it for {model.full_name}'s badge."
                raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}', attendee_id or group_id, message)

            session.add(ReceiptItem(
                receipt_id=txn.receipt.id,
                department=c.REG_RECEIPT_ITEM,
                category=c.CANCEL_ITEM,
                desc=f"Refunding {model.full_name}'s Promo Code",
                amount=-group_refund_amount,
                who=AdminAccount.admin_name() or 'non-admin',
            ))

            if exclude_fees:
                processing_fees = txn.calc_processing_fee(group_refund_amount)
                session.add(ReceiptItem(
                    purchaser_id=ReceiptManager.get_purchaser_id(receipt),
                    receipt_id=txn.receipt.id,
                    department=c.OTHER_RECEIPT_ITEM,
                    category=c.PROCESSING_FEES,
                    desc=f"Processing Fees for Refund of {model.full_name}'s Promo Code",
                    amount=processing_fees,
                    who=AdminAccount.admin_name() or 'non-admin',
                ))
                group_refund_amount -= processing_fees
            
            session.commit()
            session.refresh(txn.receipt)

            error = ''
            try:
                refund = RefundRequest(session, txn, amount=group_refund_amount, who=AdminAccount.admin_name())
            except ValueError as e:
                error = e

            if not error:
                error = refund.process_refund(department=txn.department)
            if error:
                session.rollback()
                session.add_all(refund.items_to_add)
                message = f"{error_start} group leader could not be refunded: {error}"
                raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}', attendee_id or group_id, message)
            session.add_all(refund.items_to_add)
            session.commit()
            session.check_receipt_closed(receipt)

        message_end = f" Their group leader was refunded {format_currency(group_refund_amount / 100)}."\
            if group_refund_amount else ""
        raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}',
                           attendee_id or group_id,
                           "{}'s registration has been cancelled and they have been refunded {}.{}".format(
                               getattr(model, 'full_name', None) or model.name, format_currency(refund_total / 100),
                               message_end
                               ))

    @not_site_mappable
    def close_receipt(self, session, id='', **params):
        receipt = session.model_receipt(id)
        receipt.closed = datetime.now()
        raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}',
                           receipt.owner_id, "Active receipt closed.")

    @not_site_mappable
    def move_to_active_receipt(self, session, id='', **params):
        try:
            item = session.receipt_item(id)
        except NoResultFound:
            item = session.receipt_transaction(id)
        
        model = session.get_model_by_receipt(item.receipt)
        if not model.active_receipt:
            raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}',
                           model.id, "No active receipt found.")
        item.receipt = model.active_receipt
        item_name = "Receipt item" if isinstance(item, ReceiptItem) else "Transaction"
        raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}',
                           model.id, f"{item_name} successfully moved to active receipt.")
    
    def transfer_receipt(self, session, id, from_id):
        try:
            model = session.attendee(id)
        except NoResultFound:
            try:
                model = session.group(id)
            except NoResultFound:
                model = session.art_show_application(id)

        if model.active_receipt:
            raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}',
                               model.id, f"This registration/application already has an existing active receipt.")
        
        from_model = session.get(model.__class__, from_id)
        if from_model:
            receipt = from_model.active_receipt
        else:
            receipt = session.get(ModelReceipt, from_id)

        if not receipt:
            raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}',
                               model.id, f"No valid active receipt found for id {from_id}.")
        
        receipt.owner_id = model.id
        raise HTTPRedirect('../reg_admin/receipt_items?id={}&message={}',
                               model.id, f"Receipt transferred!")

    def cancel_multiple(self, session, account_id, refund_ids=[], message='', **params):
        success_names = set()
        skipped_names = set()
        refunded_attendees = set()
        errors_by_attendee = defaultdict(set)

        if isinstance(refund_ids, str):
            refund_ids = [refund_ids]

        receipt_managers = {}
        txn_attendees = {}  # Dumb, but avoids a lot of DB calls
        all_refunds = defaultdict(lambda: [0, []])

        for id in refund_ids:
            attendee = session.get(Attendee, id)
            if attendee.active_receipt:
                receipt_manager = ReceiptManager(attendee.active_receipt,
                                                 AdminAccount.admin_name() or 'non-admin')

                refunds = receipt_manager.cancel_and_refund(
                    attendee, exclude_fees=c.EXCLUDE_FEES_FROM_REFUNDS and not c.AUTHORIZENET_LOGIN_ID)

                if receipt_manager.error_message:
                    message = f"Error while preparing refunds for {attendee.full_name}: {receipt_manager.error_message}"
                    raise HTTPRedirect("../reg_admin/attendee_account_form?id={}&message={}",
                                       account_id, message)
                else:
                    if not refunds:
                        # Nothing left to refund, we'll just do the bookkeeping
                        skipped_names.add(attendee.full_name)
                        session.add_all(receipt_manager.items_to_add)
                        attendee.active_receipt.closed = datetime.now()
                        attendee.badge_status = c.REFUNDED_STATUS
                        attendee.paid = c.REFUNDED

                    for charge_id, (refund_amount, txns) in refunds.items():
                        all_refunds[charge_id][0] += refund_amount
                        all_refunds[charge_id][1].extend(txns)
                        for txn in txns:
                            txn_attendees[txn.id] = attendee
                receipt_managers[attendee] = receipt_manager

        for charge_id, (refund_amount, txns) in all_refunds.items():
            refund = RefundRequest(session, txns, refund_amount, skip_errors=True, who=AdminAccount.admin_name())

            error = refund.process_refund()
            if error:
                for txn in txns:
                    errors_by_attendee[txn_attendees[txn.id]].add(error)
            else:
                for txn in txns:
                    refunded_attendees.add(txn_attendees[txn.id])
                session.add_all(refund.items_to_add)
                session.commit()

        for attendee, manager in receipt_managers.items():
            if attendee in refunded_attendees:
                session.add_all(manager.items_to_add)

                if attendee not in errors_by_attendee.keys():
                    success_names.add(attendee.full_name)
                    session.add(attendee.active_receipt)
                    attendee.active_receipt.closed = datetime.now()
                    attendee.badge_status = c.REFUNDED_STATUS
                    attendee.paid = c.REFUNDED

        messages = []
        if success_names:
            messages.append(f"Badges successfully refunded: {readable_join(success_names)}.")
        if skipped_names:
            messages.append(f"{readable_join(skipped_names)} were refunded $0.")
        if errors_by_attendee:
            error_messages = []
            for attendee, errors in errors_by_attendee.items():
                error_messages.append(f"{attendee.full_name} ({'; '.join(errors)})")
            messages.append(f"Failed badges: {'; '.join(error_messages)}")

        raise HTTPRedirect("../reg_admin/attendee_account_form?id={}&message={}",
                           account_id, ' '.join(messages))

    def refresh_waitlist_offers(self, session, account_id, signup_ids=[], message='', **params):
        if isinstance(signup_ids, str):
            signup_ids = [signup_ids]

        signup_count = 0

        for id in signup_ids:
            signup = session.get(BadgeWaitlistSignup, id)
            if not signup.attendee and signup.offered_badge and signup.status in [c.PENDING, c.EXPIRED]:
                signup.offered_badge = datetime.now(pytz.UTC)
                signup.status = c.PENDING
                session.add(signup)
                signup_count += 1

        if not signup_count:
            message = "None of the signups selected had a badge offer to refresh."
        else:
            message = f"Refreshed {signup_count} badge offers."

        raise HTTPRedirect("../reg_admin/attendee_account_form?id={}&message={}",
                           account_id, message)

    def remove_waitlist_signups(self, session, account_id, signup_ids=[], message='', **params):
        if isinstance(signup_ids, str):
            signup_ids = [signup_ids]

        signup_count = 0

        for id in signup_ids:
            signup = session.get(BadgeWaitlistSignup, id)
            if not signup.attendee and signup.status == c.PENDING:
                signup.status = c.REMOVED
                signup.refund_badge = None
                session.add(signup)
                signup_count += 1

        if not signup_count:
            message = "None of the signups selected could be cancelled."
        else:
            message = f"Cancelled {signup_count} signups."

        raise HTTPRedirect("../reg_admin/attendee_account_form?id={}&message={}",
                        account_id, message)

    @ajax
    def refresh_model_receipt(self, session, id=''):
        try:
            model = session.attendee(id)
        except NoResultFound:
            try:
                model = session.group(id)
            except NoResultFound:
                model = session.art_show_application(id)

        receipt = session.get_receipt_by_model(model)

        old_cost = getattr(model, 'default_cost', getattr(model, 'cost', -1)) * 100
        old_receipt_total = receipt.item_total

        session.refresh_receipt_and_model(model)

        new_cost = getattr(model, 'default_cost', getattr(model, 'cost', -1)) * 100
        new_receipt_total = receipt.item_total
        formatted_new_cost = format_currency(new_cost / 100)
        formatted_new_receipt_total = format_currency(new_receipt_total / 100)

        if new_cost == old_cost and new_receipt_total == old_receipt_total:
            message = 'Model and receipt refreshed, but nothing changed.'
        elif new_cost == new_receipt_total:
            return {'message': 'Model and receipt refreshed and all discrepancies resolved!'}
        elif new_cost != old_cost and new_receipt_total != old_receipt_total:
            message = 'Model\'s default cost and receipt total updated.'
        else:
            message = "{} updated.".format('Model\'s default cost' if new_cost != old_cost else 'Receipt total')
        return {'new_cost': formatted_new_cost, 'new_receipt_total': formatted_new_receipt_total, 'message': message}

    @not_site_mappable
    def remove_promo_code(self, session, id=''):
        attendee = session.attendee(id)
        receipt = session.get_receipt_by_model(attendee)
        if attendee.paid == c.NEED_NOT_PAY:
            attendee.paid = c.NOT_PAID
        attendee.overridden_price = None
        if receipt:
            ReceiptManager.auto_update_receipt(session, attendee, receipt, {'promo_code_code': ''})

        attendee.promo_code = None
        attendee.badge_status = c.NEW_STATUS
        raise HTTPRedirect('../registration/form?id={}&message={}', id, "Promo code removed.")

    def attendee_accounts(self, session, message='', page='1', search_text='', order='email', empty='1'):
        filter = [AttendeeAccount.attendees] if not empty else []
        total_count = session.query(AttendeeAccount.id).filter(*filter).count()

        count = 0
        search_text = search_text.strip()
        if search_text:
            search_results = session.query(AttendeeAccount).outerjoin(AttendeeAccount.attendees).filter(*filter).filter(or_(
                AttendeeAccount.email.ilike('%' + search_text + '%'),
                Attendee.first_name.ilike('%' + search_text + '%'),
                Attendee.last_name.ilike('%' + search_text + '%'),
                Attendee.legal_name.ilike('%' + search_text + '%'),
                Attendee.email.ilike('%' + search_text + '%'),
            ))
            if search_results and search_results.count():
                accounts = search_results
                count = accounts.count()
                if count == total_count:
                    message = 'Every attendee account matched this search.'
            elif not message:
                message = 'No matches found.'
        if not count:
            accounts = session.query(AttendeeAccount).filter(*filter).options(selectinload(AttendeeAccount.attendees))
            count = accounts.count()
        
        accounts = accounts.order(order)

        page = int(page)
        if search_text:
            page = page or 1
            if count == 1:
                raise HTTPRedirect('attendee_account_form?id={}&message={}', accounts.one().id,
                                   'This account was the only search result')
            
        pages = range(1, int(math.ceil(count / 100)) + 1)
        accounts = accounts[-100 + 100*page: 100*page] if page else []

        return {
            'message': message,
            'page':           page,
            'pages':          pages,
            'search_text':    search_text,
            'search_results': bool(search_text),
            'accounts':      accounts,
            'order':          Order(order),
            'empty': empty,
            'search_count':   count,
            'account_count': total_count,
        }

    def delete_attendee_account(self, session, id, message='', **params):
        account = session.attendee_account(id)
        if not account:
            message = "No account found!"
        else:
            session.delete(account)
        raise HTTPRedirect('attendee_accounts?message={}', message or 'Account deleted.')
    
    def set_owner(self, session, id, account_id, message='', **params):
        account = session.get(AttendeeAccount, account_id)
        if not account:
            message = "Account not found."

        attendee = session.get(Attendee, id)
        if not attendee:
            message = "Could not find this attendee."
        
        if not message:
            account.set_account_owner(attendee)

        raise HTTPRedirect('attendee_account_form?id={}&message={}', account_id, message or 'Account owner set.')

    @ajax
    def reassign_account_lookup(self, session, account_email, account_id, **params):
        """Describe where a Reassign would send a badge, so the confirm dialog can catch a mistyped email."""
        account_email = account_email.strip()
        message = valid_email(account_email)
        if message:
            return {'success': False, 'message': message}

        account = session.query(AttendeeAccount).filter_by(normalized_email=normalize_email_legacy(account_email)).first()
        # Only SSO accounts get the claim email; a new local account always gets its password setup email
        claim_email = bool(c.OIDC_ENABLED and AttendeeAccount(email=account_email).is_sso_account)
        return {
            'success': True,
            'exists': bool(account),
            'same_account': bool(account) and account.id == account_id,
            'badge_count': len(account.valid_attendees) if account else 0,
            'claim_email': claim_email,
        }

    @site_mappable
    def orphaned_attendees(self, session, message='', **params):
        attendees = session.query(Attendee).filter(~Attendee.managers.any())

        for domain in c.SSO_EMAIL_DOMAINS:
            attendees = attendees.filter(~Attendee.email.ilike(f"%{domain}%"))

        if not params.get('show_all'):
            attendees = attendees.filter_by(is_valid=True, is_unassigned=False)

        if cherrypy.request.method == 'POST':
            account_email = params.get('account_email').strip()
            attendee = session.attendee(params.get('id'))

            if not attendee:
                message = "Attendee not found!"
            elif not account_email:
                if 'account_id' in params:
                    message = "Please enter an email address."
                elif attendee.group_leader_account:
                    account_email = attendee.group_leader_account.email
                else:
                    account_email = attendee.email

            if not message:
                message = valid_email(account_email)
            if not message:
                message = assign_account_by_email(session, attendee, account_email,
                                                  notify=params.get('notify') == 'true')

            if 'account_id' in params:
                raise HTTPRedirect('attendee_account_form?id={}&message={}', params.get('account_id'), message)

        return {
            'message': message,
            'attendees': attendees.options(joinedload(Attendee.group)).all(),
            'show_all': params.get('show_all', ''),
        }

    def add_multiple_accounts(self, session, **params):
        attendee_ids = params.get('attendee_ids', '').split(',')
        account_emails = params.get('account_emails', '').split(',')
        tuple_list = zip(attendee_ids, account_emails)

        no_attendee = 0
        invalid_email = 0
        new_account = 0
        assigned = 0
        for id, account_email in tuple_list:
            attendee = session.attendee(id)
            if not attendee:
                no_attendee += 1
                break
            elif not account_email:
                account_email = attendee.group_leader_account.email if attendee.group_leader_account \
                    else attendee.email
            if valid_email(account_email):
                invalid_email += 1
                break

            message = assign_account_by_email(session, attendee, account_email)
            if 'New account' in message:
                new_account += 1
            else:
                assigned += 1

        messages = []
        if no_attendee:
            messages.append("{} attendee(s) could not be found.".format(no_attendee))
        if invalid_email:
            messages.append("{} email(s) entered were invalid.".format(invalid_email))
        if new_account:
            messages.append("{} new account(s) were created.".format(new_account))
        if assigned:
            messages.append("{} attendee(s) were assigned to existing accounts.".format(assigned))

        return " ".join(messages)

    def add_all_accounts(self, session, show_all='', email_contains='', **params):
        attendees = session.query(Attendee).filter(~Attendee.managers.any())

        if not show_all:
            attendees = attendees.filter_by(is_valid=True, is_unassigned=False)
        if email_contains:
            attendees = attendees.filter(Attendee.normalized_email.contains(normalize_email_legacy(email_contains)))

        new_account = 0
        assigned = 0

        for attendee in attendees:
            message = assign_account_by_email(session, attendee, attendee.email)
            if 'New account' in message:
                new_account += 1
            else:
                assigned += 1

        messages = []
        if new_account:
            messages.append("{} new account(s) were created.".format(new_account))
        if assigned:
            messages.append("{} attendee(s) were assigned to existing accounts.".format(assigned))

        raise HTTPRedirect('orphaned_attendees?show_all={}&message={}', show_all, ' '.join(messages))

    def waitlist_signups(self, session, message='', page='1', search_text='', order='waitlist_position', all=''):
        filter = [BadgeWaitlistSignup.status == c.PENDING, BadgeWaitlistSignup.attendee == None] if not all else []
        total_count = session.query(BadgeWaitlistSignup.id).filter(*filter).count()

        count = 0
        search_text = search_text.strip()
        if search_text:
            search_results = session.query(BadgeWaitlistSignup).filter(*filter).filter(
                _waitlist_signup_search(search_text))
            if search_results and search_results.count():
                signups = search_results
                count = signups.count()
                if count == total_count:
                    message = 'Every waitlist signup matched this search.'
            elif not message:
                message = 'No matches found.'
        if not count:
            signups = session.query(BadgeWaitlistSignup).filter(*filter).options(joinedload(BadgeWaitlistSignup.attendee),
                                                                                 joinedload(BadgeWaitlistSignup.refund_badge),
                                                                                 joinedload(BadgeWaitlistSignup.attendee_account))
            count = signups.count()

        if isinstance(order, six.string_types) and '&order=' in order:
            order = order.split('&order=')

        signups = signups.order(order)

        page = int(page)
            
        pages = range(1, int(math.ceil(count / 100)) + 1)
        signups = signups[-100 + 100*page: 100*page] if page else []

        return {
            'message': message,
            'page':           page,
            'pages':          pages,
            'search_text':    search_text,
            'search_results': bool(search_text),
            'signups':      signups,
            'order':          Order(order),
            'all': all,
            'search_count':   count,
            'account_count': total_count,
            'positions': BadgeWaitlistSignup.current_positions(session, signups),
        }

    @csv_file
    @not_site_mappable
    def waitlist_signups_export(self, out, session, search_text='', all=''):
        """Export the signups the waitlist_signups page would list, across all pages, with full timestamps."""
        signups = session.query(BadgeWaitlistSignup).options(
            joinedload(BadgeWaitlistSignup.attendee),
            joinedload(BadgeWaitlistSignup.refund_badge),
            joinedload(BadgeWaitlistSignup.attendee_account),
        ).order_by(BadgeWaitlistSignup.signup_time, BadgeWaitlistSignup.signup_order,
                   BadgeWaitlistSignup.waitlist_type, BadgeWaitlistSignup.id)
        if not all:
            signups = signups.filter(BadgeWaitlistSignup.status == c.PENDING,
                                     BadgeWaitlistSignup.attendee == None)  # noqa: E711
        if search_text.strip():
            signups = signups.filter(_waitlist_signup_search(search_text.strip()))

        signups = signups.all()
        positions = BadgeWaitlistSignup.current_positions(session, signups)

        def local_time(dt):
            return dt.astimezone(c.EVENT_TIMEZONE).strftime('%Y-%m-%d %H:%M:%S.%f') if dt else ''

        out.writerow([
            'Account Email', f'Signed Up ({c.EVENT_TIMEZONE})', 'Status', 'Offered', 'Purchased', 'Payment Pending',
            'Name', 'Legal Name', 'Badge Name Now', 'Email', 'Birthdate', 'Waitlist Type', 'Queue Number',
            'Current Position', 'Refund Badge', 'Offer Without Adult',
        ])
        for signup in signups:
            attendee = signup.attendee
            purchased = attendee and attendee.badge_status != c.PENDING_STATUS
            if purchased:
                status = 'Purchased'
            elif signup.offered_badge and signup.status == c.PENDING:
                status = 'Offered'
            else:
                status = signup.status_label

            out.writerow([
                signup.attendee_account.email if signup.attendee_account else '',
                local_time(signup.signup_time),
                status,
                local_time(signup.offered_badge),
                local_time(attendee.registered) if purchased else '',
                'Yes' if attendee and not purchased else '',
                signup.full_name,
                signup.legal_name,
                attendee.full_name if attendee else '',
                signup.email,
                signup.birthdate.isoformat() if signup.birthdate else '',
                c.WAITLIST_BADGE_LABELS[signup.waitlist_type],
                signup.waitlist_position or '',
                positions.get(signup.id, 'N/A'),
                signup.refund_badge.full_name if signup.refund_badge else '',
                ('Yes' if signup.offer_without_adult else 'No') if signup.waitlist_type == c.CHILD_BADGE else 'N/A',
            ])

    def payment_pending_attendees(self, session):
        possibles = session.possible_match_list()
        attendees = []
        pending = session.query(Attendee).filter_by(paid=c.PENDING).filter(Attendee.badge_status != c.INVALID_STATUS)
        for attendee in pending:
            attendees.append([attendee, set(possibles[attendee.email.lower()] +
                                            possibles[attendee.first_name, attendee.last_name])])
        return {
            'attendees': attendees,
        }

    @ajax
    def invalidate_badge(self, session, id):
        attendee = session.attendee(id)
        attendee.badge_status = c.INVALID_STATUS
        session.add(attendee)

        session.commit()

        return {'invalidated': id}

    @site_mappable
    def manage_workstations(self, session, message='', **params):
        if cherrypy.request.method == 'POST':
            skipped_reg_stations = []
            terminal_ids = []
            unmatched_terminal_ids = []
            new_workstation_params = []
            extra_warning = ""

            workstation_ids = [key.split('_', 1)[0] for key in params.keys()
                               if key.endswith('_reg_station_id') and not key.startswith('new')]
            for id in workstation_ids:
                specific_params = {key.split('_', 1)[1]: val for key, val in params.items() if key.startswith(id)}
                workstation = session.workstation_assignment(id)
                if not specific_params.get('reg_station_id'):
                    session.delete(workstation)
                else:
                    workstation.apply(specific_params)

                if specific_params.get('terminal_id'):
                    terminal_ids.append(specific_params['terminal_id'])

            if params.get('new_reg_station_id'):
                if isinstance(params['new_reg_station_id'], str):
                    new_workstation_params = [{key.split('_', 1)[1]: val for key, val in params.items()
                                              if key.startswith('new')}]
                else:
                    new_workstation_params = [{key.split('_', 1)[1]: val[i] for key, val in params.items()
                                              if key.startswith('new')}
                                              for i in range(len(params['new_reg_station_id']))]

            for new_params in new_workstation_params:
                reg_station_id = new_params['reg_station_id']
                if session.query(WorkstationAssignment).filter_by(reg_station_id=reg_station_id or -1).first():
                    skipped_reg_stations.append(new_params['reg_station_id'])
                else:
                    if new_params.get('terminal_id'):
                        terminal_ids.append(new_params['terminal_id'])
                    new_workstation = WorkstationAssignment()
                    session.add(new_workstation)
                    new_workstation.apply(new_params)

            for terminal_id in terminal_ids:
                terminal_lookup_key = terminal_id.lower().replace('-', '')
                if terminal_lookup_key not in c.TERMINAL_ID_TABLE:
                    unmatched_terminal_ids.append(terminal_id)

            if skipped_reg_stations:
                extra_warning += f" Station(s) {readable_join(skipped_reg_stations)} "\
                    "skipped because those assignments already exist."

            if unmatched_terminal_ids:
                extra_warning += " We could not find terminal ID(s) "\
                    f"{readable_join(unmatched_terminal_ids)} in our terminal lookup table."

            raise HTTPRedirect('manage_workstations?message={}', f"Workstations updated.{extra_warning}")

        return {
            'workstation_assignments': session.query(WorkstationAssignment).all(),
            'settlements': session.get_terminal_settlements(),
            'message': message,
        }

    def delete_workstation(self, session, id):
        try:
            workstation = session.workstation_assignment(id)
        except NoResultFound:
            raise HTTPRedirect('manage_workstations?message={}', f"Workstation {id} not found!")

        message = f"Workstation {workstation.reg_station_id} assignment deleted."
        session.delete(workstation)
        raise HTTPRedirect('manage_workstations?message={}', message)

    @ajax
    def update_workstation(self, session, id, **params):
        try:
            workstation = session.workstation_assignment(id)
        except NoResultFound:
            return {'success': False, 'message': "Workstation not found!"}

        workstation.reg_station_id = params.get('reg_station_id', '')
        workstation.terminal_id = params.get('terminal_id', '')
        workstation.printer_id = params.get('printer_id', '')
        workstation.minor_printer_id = params.get('minor_printer_id', '')
        session.commit()
        return {'success': True, 'message': "Workstation assignment updated."}

    def close_out_terminals(self, session, **params):
        from uber.tasks.registration import close_out_terminals

        if not params.get('workstation_ids'):
            raise HTTPRedirect('manage_workstations?message={}',
                               "Please enter one or more workstation IDs to close out.")

        expanded_ids = re.sub(
            r'(\d+)-(\d+)',
            lambda match: ','.join(
                str(i) for i in range(
                    int(match.group(1)),
                    int(match.group(2)) + 1
                )
            ), params['workstation_ids']
        )
        id_list = [id.strip() for id in expanded_ids.split(',')]

        workstation_and_terminal_ids = []
        missing_terminals = []
        unmatched_terminals = []
        no_matching_workstations = True
        no_valid_workstations = True
        extra_warning = ""

        for id in id_list:
            terminal_id = ""
            workstation_assignment = session.query(WorkstationAssignment).filter_by(reg_station_id=id).first()
            if not workstation_assignment:
                pass
            elif not workstation_assignment.terminal_id:
                missing_terminals.append(id)
            else:
                lookup_key = workstation_assignment.terminal_id.lower().replace('-', '')
                if lookup_key not in c.TERMINAL_ID_TABLE:
                    unmatched_terminals.append(id)
                else:
                    terminal_id = c.TERMINAL_ID_TABLE[lookup_key]

            if workstation_assignment:
                no_matching_workstations = False

            if terminal_id:
                no_valid_workstations = False
                workstation_and_terminal_ids.append((id, terminal_id))

        close_out_terminals.delay(workstation_and_terminal_ids, AdminAccount.admin_name())

        if no_matching_workstations:
            raise HTTPRedirect('manage_workstations?message={}',
                               f"No workstations found matching ID(s) {params.get('workstation_ids')}")

        if missing_terminals:
            extra_warning += f" Workstation(s) {readable_join(missing_terminals)} did not have terminals assigned."
        if unmatched_terminals:
            extra_warning += " We could not find the terminals for workstation(s) "\
                f"{readable_join(unmatched_terminals)} in our lookup table."

        if no_valid_workstations:
            raise HTTPRedirect('manage_workstations?message={}',
                               "No workstations matching ID(s) "
                               f"{params.get('workstation_ids')} could be closed out.{extra_warning}")

        raise HTTPRedirect('manage_workstations?message={}',
                           "Started closeout for workstations matching ID(s) "
                           f"{params.get('workstation_ids')}.{extra_warning}")

    @not_site_mappable
    def create_sso_accounts(self, session, search_text='', order='last_first', invalid=''):
        from uber.tasks.registration import create_sso_accounts
        filter = Attendee.badge_status.in_([c.NEW_STATUS, c.COMPLETED_STATUS, c.WATCHED_STATUS])

        search_text = search_text.strip()
        if search_text:
            attendees, error = session.search(search_text) if invalid else session.search(search_text, filter)

        if error:
            raise HTTPRedirect('../registration/index?search_text={}&order={}&invalid={}&message={}',
                               search_text, order, invalid, error)
        
        create_sso_accounts.delay([attendee.id for attendee in attendees])

        raise HTTPRedirect('../registration/index?search_text={}&order={}&invalid={}&message={}',
                           search_text, order, invalid, 'Account creation started; this may take several minutes to complete.')

    @csv_file
    @not_site_mappable
    def attendee_search_export(self, out, session, search_text='', order='last_first', invalid=''):
        filter = Attendee.badge_status.in_([c.NEW_STATUS, c.COMPLETED_STATUS, c.WATCHED_STATUS]
                                           ) if not invalid else None

        search_text = search_text.strip()
        if search_text:
            attendees, error = session.search(search_text) if invalid else session.search(search_text, filter)

        if error:
            raise HTTPRedirect('../registration/index?search_text={}&order={}&invalid={}&message={}'.format(
                search_text, order, invalid, error))
        attendees = attendees.order(order)

        rows = devtools.prepare_model_export(Attendee, filtered_models=attendees)
        for row in rows:
            out.writerow(row)

    def attendee_account_form(self, session, id, message='', **params):
        account = session.attendee_account(id)

        new_email = params.get('new_account_email', '')
        if cherrypy.request.method == 'POST' and new_email:
            normalized_new_email = normalize_email(new_email)
            if normalize_email_legacy(normalized_new_email) == normalize_email_legacy(account.normalized_email):
                message = "That is already the email address for this account!"
            else:
                existing_account = session.query(AttendeeAccount).filter_by(
                    normalized_email=normalize_email_legacy(normalized_new_email)).first()
                if existing_account:
                    message = "That account already exists. You can instead reassign this account's attendees."
                else:
                    message = valid_email(new_email)
                    if not message:
                        account.email = new_email
                        session.add(account)
                        raise HTTPRedirect('attendee_account_form?id={}&message={}', account.id,
                                           "Account email updated!")

        other_purchased_badges = []
        attendee_ids = [a.id for a in account.valid_attendees]
        for purchaser_receipt in session.query(ModelReceipt).join(ReceiptItem).filter(ReceiptItem.purchaser_id == account.id):
            if purchaser_receipt.owner_id not in attendee_ids:
                other_purchased_badges.append(session.get_model_by_receipt(purchaser_receipt))

        return {
            'message': message,
            'account': account,
            'new_email': new_email,
            'other_purchased_badges': other_purchased_badges,
            'positions': BadgeWaitlistSignup.current_positions(session, account.waitlist_signups),
            'badge_moves': account_badge_moves(session, account),
        }

    @site_mappable
    def import_attendees(self, session, target_server='', api_token='',
                         query='', message='', which_import='', **params):
        from uber.tasks.registration import import_attendee_accounts
        service, service_message, target_url = get_api_service_from_server(target_server, api_token)
        message = message or service_message

        attendees, existing_attendees, results = {}, {}, {}
        accounts, existing_accounts = {}, {}
        groups, existing_groups = {}, {}
        results_name, href_base = '', ''

        if service and which_import:
            try:
                if which_import == 'attendees':
                    results = service.attendee.export(query=query)
                    results_name = 'attendees'
                    href_base = '{}/reg_admin/attendee_account_form?id={}'
                elif which_import == 'accounts':
                    all_accounts = params.get('all', False)
                    if all_accounts:
                        results = service.attendee_account.count()
                    else:
                        results = service.attendee_account.export(query=query, all=all_accounts)
                    results_name = 'accounts'
                    href_base = '{}/registration/form?id={}'
                elif which_import == 'groups':
                    if params.get('dealers', ''):
                        if params.get('dealer_status', ''):
                            status = c.DEALER_STATUS.get(int(params.get('dealer_status', 0)), None)
                            results = service.group.dealers(status=status)
                        else:
                            results = service.group.dealers()
                    else:
                        results = service.group.export(query=query)
                    results_name = 'groups'
                    href_base = '{}/group_admin/form?id={}'

            except Exception as ex:
                message = str(ex)

        if cherrypy.request.method == 'POST' and not message:
            models = results.get(results_name, [])
            for model in models:
                model['href'] = href_base.format(target_url, model['id'])

            if models and which_import == 'attendees':
                attendees = models
                attendees_by_name_email = groupify(attendees, lambda a: (
                    a['first_name'].lower(),
                    a['last_name'].lower(),
                    normalize_email_legacy(a['email']),
                ))

                filters = [
                    and_(
                        func.lower(Attendee.first_name) == first,
                        func.lower(Attendee.last_name) == last,
                        Attendee.normalized_email == email,
                    )
                    for first, last, email in attendees_by_name_email.keys()
                ]

                existing_attendees = session.query(Attendee).filter(or_(*filters)).all()
                for attendee in existing_attendees:
                    existing_key = (attendee.first_name.lower(), attendee.last_name.lower(), attendee.normalized_email)
                    attendees_by_name_email.pop(existing_key, {})
                attendees = list(chain(*attendees_by_name_email.values()))

            if which_import == 'accounts':
                admin_id = cherrypy.session.get('account_id', getattr(cherrypy.request, 'admin_account', None))
                admin_name = session.admin_attendee().full_name
                if models:
                    account_count = len(models)
                    import_attendee_accounts.delay(admin_id, admin_name, target_server, api_token, models=models)
                else:
                    account_count = results.get('count', 0)
                    import_attendee_accounts.delay(admin_id, admin_name, target_server, api_token, model_count=account_count)
                message = f"{account_count} attendee accounts set up to be queued for import. \
                    Existing accounts and pending imports will be skipped."

            if models and which_import == 'groups':
                groups = models
                groups_by_name = groupify(groups, lambda g: g['name'])

                existing_groups = session.query(Group).filter(Group.name.in_(groups_by_name.keys())) \
                    .options(subqueryload(Group.attendees)).all()
                for group in existing_groups:
                    existing_key = group.name
                    groups_by_name.pop(existing_key, {})
                groups = list(chain(*groups_by_name.values()))

        return {
            'target_server': target_server,
            'api_token': api_token,
            'query': query,
            'message': message,
            'which_import': which_import,
            'unknown_ids': results.get('unknown_ids', []),
            'unknown_emails': results.get('unknown_emails', []),
            'unknown_names': results.get('unknown_names', []),
            'unknown_names_and_emails': results.get('unknown_names_and_emails', []),
            'attendees': attendees,
            'existing_attendees': existing_attendees,
            'accounts': accounts,
            'existing_accounts': existing_accounts,
            'groups': groups,
            'existing_groups': existing_groups,
        }

    def confirm_import_attendees(self, session, badge_type, badge_status,
                                 admin_notes, target_server, api_token, query, attendee_ids, **params):
        if cherrypy.request.method != 'POST':
            raise HTTPRedirect('import_attendees?target_server={}&api_token={}&query={}',
                               target_server,
                               api_token,
                               query)

        admin_id = cherrypy.session.get('account_id', getattr(cherrypy.request, 'admin_account', None))
        admin_name = session.admin_attendee().full_name
        already_queued = 0
        attendee_ids = attendee_ids if isinstance(attendee_ids, list) else [attendee_ids]

        for id in attendee_ids:
            existing_import = session.query(ApiJob).filter(ApiJob.job_name == "attendee_import",
                                                           ApiJob.query == id,
                                                           ApiJob.cancelled == None,  # noqa: E711
                                                           ApiJob.completed == None,  # noqa: E711
                                                           ApiJob.errors == '').count()
            if existing_import:
                already_queued += 1
            else:
                json_data = {'badge_type': badge_type, 'admin_notes': admin_notes,
                             'badge_status': badge_status, 'full': True}
                if params.get('comped', False):
                    json_data['paid'] = c.NEED_NOT_PAY
                import_job = ApiJob(
                    admin_id=admin_id,
                    admin_name=admin_name,
                    job_name="attendee_import",
                    target_server=target_server,
                    api_token=api_token,
                    query=id,
                    json_data=json_data,
                )
                if len(attendee_ids) < 25:
                    TaskUtils.attendee_import(import_job)
                else:
                    session.add(import_job)
        session.commit()

        attendee_count = len(attendee_ids) - already_queued
        badge_label = c.BADGES[int(badge_type)].lower()

        if len(attendee_ids) > 100:
            query = ''  # Clear very large queries to prevent 502 errors

        raise HTTPRedirect(
            'import_attendees?target_server={}&api_token={}&query={}&message={}',
            target_server,
            api_token,
            query,
            '{count} attendee{s} imported with {a}{badge_label} badge{s}.{queued}'.format(
                count=attendee_count,
                s=pluralize(attendee_count),
                a=pluralize(attendee_count, singular='an ' if badge_label.startswith('a') else 'a ', plural=''),
                badge_label=badge_label,
                queued='' if not already_queued else ' {} badges are already queued for import.'.format(already_queued),
            )
        )

    def confirm_import_groups(self, session, target_server, api_token, query, group_ids):
        if cherrypy.request.method != 'POST':
            raise HTTPRedirect('import_attendees?target_server={}&api_token={}&query={}&which_import={}',
                               target_server,
                               api_token,
                               query,
                               'groups')

        admin_id = cherrypy.session.get('account_id', getattr(cherrypy.request, 'admin_account', None))
        admin_name = session.admin_attendee().full_name
        already_queued = 0
        group_ids = group_ids if isinstance(group_ids, list) else [group_ids]

        for id in group_ids:
            existing_import = session.query(ApiJob).filter(ApiJob.job_name == "group_import",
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
                    job_name="group_import",
                    target_server=target_server,
                    api_token=api_token,
                    query=id,
                    json_data={'all': True}
                )
                if len(group_ids) < 25:
                    TaskUtils.group_import(import_job)
                else:
                    session.add(import_job)
        session.commit()

        attendee_count = len(group_ids) - already_queued

        if len(group_ids) > 100:
            query = ''  # Clear very large queries to prevent 502 errors

        raise HTTPRedirect(
            'import_attendees?target_server={}&api_token={}&query={}&message={}&which_import={}',
            target_server,
            api_token,
            query,
            '{count} group{s} queued for import.{queued}'.format(
                count=attendee_count,
                s=pluralize(attendee_count),
                queued='' if not already_queued else ' {} groups are already queued for import.'.format(already_queued),
            ),
            'groups',
        )
