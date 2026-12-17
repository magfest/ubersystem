import cherrypy
import logging

from collections import defaultdict
from datetime import datetime
from pytz import UTC
from sqlalchemy import and_, or_
from sqlalchemy.orm import joinedload

from uber.config import c
from uber.custom_tags import format_currency, readable_join
from uber.decorators import ajax, any_admin_access, all_renderable, csrf_protected, log_pageview
from uber.email import EmailService
from uber.errors import HTTPRedirect
from uber.files import FileService
from uber.forms import load_forms
from uber.models import AdminAccount, Attendee, Email, DeptMembership, Group, GuestGroup, PageViewTracking, Tracking, WorkstationAssignment
from uber.utils import check, validate_model, add_opt, SignNowRequest
from uber.payments import ReceiptManager

log = logging.getLogger(__name__)


def _checklist_filters(admin):
    filters = []

    for access in AdminAccount.checklist_access_matrix.keys():
        if access in admin.read_or_write_access_set:
            filters.append(GuestGroup.group_type.in_(AdminAccount.checklist_access_matrix[access]))
    
    return filters


def _query_from_group_type(session, admin, group_type):
    queries = {
        'dealer': session.query(Group).filter(Group.is_dealer),
        'checklist': session.query(Group).join(GuestGroup, Group.id == GuestGroup.group_id),
        'staff': session.query(Group).join(Group.leader).filter(Attendee.badge_type.in_([c.STAFF_BADGE,
                                                                                         c.CONTRACTOR_BADGE])),
        'other': session.query(Group).filter(
            Group.is_dealer == False, Group.guest == None,
            or_(Group.leader == None,
                ~Group.attendees.any(and_(Attendee.id == Group.leader_id,
                                          Attendee.badge_type.in_([c.STAFF_BADGE, c.CONTRACTOR_BADGE])))))
    }

    if group_type not in queries:
        return session.viewable_groups().options(joinedload(Group.attendees))
    elif group_type == 'staff':
        if admin.full_shifts_admin:
            return queries[group_type]
        else:
            dept_ids = [membership.department_id for membership in admin.attendee.dept_memberships_with_inherent_role]
            return queries[group_type].filter(Attendee.dept_memberships.any(DeptMembership.department_id.in_(dept_ids)))
    elif group_type == 'checklist':
        filters = _checklist_filters(admin)
        if filters:
            return queries[group_type].filter(or_(*filters))
        return
    return queries.get(group_type, None)


@all_renderable()
class Root:
    def _required_message(self, params, fields):
        missing = [s for s in fields if not params.get(s, '').strip() or params.get(s, '') == "0"]
        if missing:
            return '{} {} required field{}'.format(
                readable_join([s.replace('_', ' ').title() for s in missing]),
                'is a' if len(missing) == 1 else 'are',
                's' if len(missing) > 1 else '')
        return ''

    def index(self, session, message='', group_type='all', show_all=False):
        admin = session.current_admin_account()
        current_admin_access = admin.read_or_write_access_set

        group_type_permissions = {
            'dealer': 'dealer_admin' in current_admin_access,
            'checklist': _checklist_filters(admin),
            'staff': 'shifts_admin' in current_admin_access,
            'other': True,
            'all': True,
        }

        group_type_labels = {
            'dealer': c.DEALER_TERM.title(),
            'checklist': 'Checklist',
            'staff': 'Staff + Contractor',
            'other': 'Other',
        }

        if group_type not in group_type_permissions:
            group_type = 'all'

        if not group_type_permissions[group_type]:
            message = f"You do not have permission to view {group_type_labels[group_type].lower()} groups."
            raise HTTPRedirect('index?group_type=all&message={}', message)
        
        groups = _query_from_group_type(session, admin, group_type)

        if not show_all:
            groups = groups.filter(Group.status != c.IMPORTED)

        dealer_counts = defaultdict(int)
        checklist_counts = {}
        checklist_items = {}
        if group_type == 'dealer':
            dealer_counts['total'] = groups.count()
            for group in groups:
                dealer_counts['tables'] += group.tables
                dealer_counts['badges'] += group.badges
                match group.status:
                    case c.UNAPPROVED:
                        dealer_counts['unapproved'] += group.tables
                    case c.WAITLISTED:
                        dealer_counts['waitlisted'] += group.tables
                    case c.APPROVED:
                        dealer_counts['approved'] += group.tables
                    case c.SHARED:
                        dealer_counts['approved'] += group.tables
            groups = groups.options(joinedload(Group.attendees), joinedload(Group.active_receipt))
        elif group_type == 'checklist':
            for g_type in c.GROUP_TYPES:
                count = groups.filter(GuestGroup.group_type == g_type).count()
                if count:
                    checklist_counts[g_type] = count
                    checklist_items[g_type] = GuestGroup(group_type=g_type).sorted_checklist_items
            groups = groups.options(joinedload(Group.guest))

        return {
            'message': message,
            'show_all': show_all,
            'groups': groups,
            'group_type': group_type,
            'group_type_labels': group_type_labels,
            'group_type_permissions': group_type_permissions,
            'dealer_counts': dealer_counts,
            'checklist_counts': checklist_counts,
            'checklist_items': checklist_items,
        }

    def new_group_from_attendee(self, session, id):
        attendee = session.attendee(id)
        if attendee.group or not c.CURRENT_ADMIN['can_create_badges']:
            if c.HAS_REGISTRATION_ACCESS:
                link = '../registration/form?id={}&'.format(attendee.id)
            else:
                link = '../accounts/homepage?'
            message = "That attendee is already in a group!" if attendee.group else "You do not have permission to create badges."
            raise HTTPRedirect('{}message={}', link, message)
        group = Group(name="{}'s Group".format(attendee.full_name))
        attendee.group = group
        group.leader = attendee
        session.add(group)

        raise HTTPRedirect('form?id={}&message={}', group.id, "Group successfully created.")

    @log_pageview
    def form(self, session, new_dealer='', message='', **params):
        reg_station_id = cherrypy.session.get('reg_station', '')

        if params.get('id') not in [None, '', 'None']:
            group = session.group(params.get('id'))
            if not session.admin_group_max_access(group):
                raise HTTPRedirect('index?message={}', f"You are not allowed to view this group. If you think this is an error, \
                                   please email us at {c.DEVELOPER_EMAIL}")
            if cherrypy.request.method == 'POST':
                ReceiptManager.auto_update_receipt(session, group, session.get_receipt_by_model(group), params.copy())
        else:
            if not c.CURRENT_ADMIN['can_create_badges']:
                group_type = 'dealer' if new_dealer else 'all'
                raise HTTPRedirect('index?group_type={}&message={}', group_type, "You do not have permission to create badges.")
            group = Group(is_dealer=True, tables=1) if new_dealer else Group()

        if group.is_dealer:
            form_list = ['AdminTableInfo', 'ContactInfo']
        else:
            form_list = ['AdminGroupInfo']

        if group.is_new:
            form_list.append('LeaderInfo')

        reg_station_id = cherrypy.session.get('reg_station', '')
        workstation_assignment = session.query(WorkstationAssignment
                                                ).filter_by(reg_station_id=reg_station_id or -1).first()

        forms = load_forms(params, group, form_list)
        for form in forms.values():
            if cherrypy.request.method != 'POST':
                if hasattr(form, 'new_badge_type') and not params.get('new_badge_type'):
                    form['new_badge_type'].data = group.leader.badge_type if group.leader else c.ATTENDEE_BADGE
                if hasattr(form, 'new_ribbons') and not params.get('new_ribbons'):
                    form['new_ribbons'].data = group.leader.ribbon_ints if group.leader else []
                if hasattr(form, 'guest_group_type') and not params.get('guest_group_type') and group.guest:
                    form['guest_group_type'].data = group.guest.group_type
            else:
                form.populate_obj(group, is_admin=True)

        signnow_last_emailed = None
        signnow_signed = False
        if group.is_dealer and c.SIGNNOW_DEALER_TEMPLATE_ID and group.is_valid and group.status in c.DEALER_ACCEPTED_STATUSES:
            if cherrypy.request.method == 'POST':
                signnow_request = SignNowRequest(session=session, model=group,
                                                 ident="terms_and_conditions", create_if_none=True)
            else:
                signnow_request = SignNowRequest(session=session, model=group)

            if not signnow_request.error_message and signnow_request.document:
                session.add(signnow_request.document)

                signnow_signed = signnow_request.document.signed
                if not signnow_signed:
                    signnow_signed = signnow_request.get_doc_signed_timestamp()
                    if signnow_signed:
                        signnow_signed = datetime.fromtimestamp(int(signnow_signed))
                        signnow_request.document.signed = signnow_signed
                        signnow_link = ''
                        signnow_request.document.link = signnow_link

                signnow_last_emailed = signnow_request.document.last_emailed
                session.commit()

        group_info_form = forms.get('group_info', forms.get('table_info'))

        if cherrypy.request.method == 'POST':
            session.add(group)

            if group.is_new and group.guest_group_type:
                group.auto_recalc = False

            if group.is_new or group.badges != group_info_form.badges.data and c.CURRENT_ADMIN['can_create_badges']:
                if c.ADMIN_BADGES_NEED_APPROVAL and not session.current_admin_account().full_registration_admin:
                    new_badge_status = c.PENDING_STATUS
                else:
                    new_badge_status = c.NEW_STATUS
                message = session.assign_badges(
                    group,
                    group_info_form.badges.data or int(bool(group.leader_first_name)),
                    new_badge_type=group.new_badge_type,
                    new_ribbon_type=group.new_ribbons,
                    badge_status=new_badge_status,
                    )

            if group.is_dealer and group.status == c.SHARED:
                if group.table_shares:
                    message = ("This group has shared tables connected to it. "
                               "If there are more than two tables sharing a spot, "
                               "please connect the other tables to this group instead.")
                if not message and 'shared_with_name' in params:
                    shared_with_name = params.pop('shared_with_name')
                    if shared_with_name != group.shared_with_name:
                        try:
                            group.set_shared_with_name(shared_with_name)
                        except ValueError as e:
                            message = str(e)

            if not message and group.is_new and group.leader_first_name and group.badges > 0:
                session.commit()
                leader = group.leader = group.attendees[0]
                leader.placeholder = True
                leader.badge_type = group.new_badge_type
                leader.ribbon_ints = group.new_ribbons
                leader_params = {key[7:]: val for key, val in params.items() if key.startswith('leader_')}
                leader_forms = load_forms(leader_params, leader, ['PersonalInfo'])
                all_errors = validate_model(session, leader_forms, leader, is_admin=True)
                if all_errors:
                    session.delete(group)
                    session.commit()
                    message = ' '.join([item for sublist in all_errors.values() for item in sublist])
                else:
                    forms['personal_info'] = leader_forms['personal_info']
                    forms['personal_info'].populate_obj(leader, is_admin=True)

            if not message:
                if group.guest_group_type:
                    group.guest = group.guest or GuestGroup()
                    group.guest.group_type = group.guest_group_type
                    group.guest.payment = 1 if params.get('payment', None) else 0
                    group.guest.hotel_included = True if params.get('hotel_included', None) else False
                elif group.guest:
                    session.delete(group.guest)

                if group.is_new and group.is_dealer:
                    if group.status in c.DEALER_ACCEPTED_STATUSES and group.amount_unpaid:
                        raise HTTPRedirect('../preregistration/group_members?id={}', group.id)
                    elif group.status == c.APPROVED:
                        raise HTTPRedirect(
                            'index?message={}', group.name + ' has been uploaded and approved')
                    else:
                        raise HTTPRedirect(
                            'index?message={}', group.name + ' is uploaded as ' + group.status_label)
                elif group.is_dealer:
                    if group.status in c.DEALER_ACCEPTED_STATUSES and group.orig_value_of('status') not in [c.APPROVED,
                                                                                                        c.SHARED]:
                        for attendee in group.attendees:
                            attendee.ribbon = add_opt(attendee.ribbon_ints, c.DEALER_RIBBON)
                            session.add(attendee)

                raise HTTPRedirect('form?id={}&message={}', group.id, message or (group.name + " has been saved"))

        receipt = session.get_receipt_by_model(group) if not group.is_new else None

        return {
            'message': message,
            'group': group,
            'receipt': receipt,
            'forms': forms,
            'signnow_last_emailed': signnow_last_emailed,
            'signnow_signed': signnow_signed,
            'new_dealer': new_dealer,
            'payment_enabled': True if reg_station_id else False,
            'workstation_assignment': workstation_assignment,
        }

    @ajax
    @any_admin_access
    def validate_group(self, session, form_list=[], new_dealer='', **params):
        if params.get('id') in [None, '', 'None']:
            group = Group()
        else:
            group = session.group(params.get('id'))

        if not form_list:
            if group.is_dealer or new_dealer:
                form_list = ['AdminTableInfo', 'ContactInfo']
            else:
                form_list = ['AdminGroupInfo']

            if group.is_new:
                form_list.append('LeaderInfo')
        elif isinstance(form_list, str):
            form_list = [form_list]
        forms = load_forms(params, group, form_list)

        all_errors = validate_model(session, forms, group, is_admin=True)
        if all_errors:
            return {"error": all_errors}

        return {"success": True}

    def paid_with_cash(self, session, id):
        if not cherrypy.session.get('reg_station'):
            raise HTTPRedirect('form?id={}&message={}', id, 'You must set a workstation ID to take payments.')

        group = session.group(id)
        receipt = session.get_receipt_by_model(group, create_if_none="DEFAULT")
        amount_owed = receipt.current_amount_owed
        if not amount_owed:
            raise HTTPRedirect('form?id={}&message={}', id, "This group does not owe any money.")

        receipt_manager = ReceiptManager(receipt)
        error = receipt_manager.create_payment_transaction(f"Marked as paid with cash by {AdminAccount.admin_name()}",
                                                           amount=amount_owed, method=c.CASH)
        if error:
            session.rollback()
            raise HTTPRedirect('form?id={}&message={}', id, f"An error occurred: {error}")

        session.add_all(receipt_manager.items_to_add)
        session.commit()
        session.check_receipt_closed(receipt)
        raise HTTPRedirect('form?id={}&message={}', id,
                           f"Cash payment of {format_currency(amount_owed / 100)} recorded.")

    def history(self, session, id):
        group = session.group(id)

        return {
            'group': group,
            'changes': session.query(Tracking).filter(or_(
                Tracking.links.like('%group({})%'.format(id)),
                and_(Tracking.model == 'Group', Tracking.fk_id == id))).order_by(Tracking.when).all(),
            'pageviews': session.query(PageViewTracking).filter(PageViewTracking.which == repr(group)
                                                                ).order_by(PageViewTracking.when).all(),
        }
    
    def emails(self, session, id):
        group = session.group(id)
        guest_emails = []
        leader_emails = []

        if group.guest:
            guest_emails = session.query(Email).filter(Email.model == 'GuestGroup',
                                                       Email.fk_id == group.guest.id).order_by(Email.generated).all()
        if group.leader:
            leader_emails = session.query(Email).filter(Email.model == 'Attendee',
                                                        Email.fk_id == group.leader.id).order_by(Email.generated).all()

        return {
            'group': group,
            'group_emails': session.query(Email).filter(Email.model == 'Group',
                                                        Email.fk_id == id).order_by(Email.generated).all(),
            'guest_emails': guest_emails,
            'leader_emails': leader_emails,
        }

    @csrf_protected
    def delete(self, session, id, confirmed=None):
        group = session.group(id)
        if group.badges - group.unregistered_badges and not confirmed:
            raise HTTPRedirect('deletion_confirmation?id={}', id)
        else:
            for attendee in group.attendees:
                session.delete(attendee)
            session.delete(group)
            raise HTTPRedirect('index?message={}', 'Group deleted')

    def deletion_confirmation(self, session, id):
        return {'group': session.group(id)}

    @csrf_protected
    def assign_leader(self, session, group_id, attendee_id):
        group = session.group(group_id)
        attendee = session.attendee(attendee_id)
        if attendee not in group.attendees:
            raise HTTPRedirect('form?id={}&message={}', group_id, 'That attendee has been removed from the group')
        else:
            group.leader_id = attendee_id
            raise HTTPRedirect('form?id={}&message={}', group_id, 'Group leader set')

    def checklist_info(self, session, message='', event_id=None, **params):
        guest = session.guest_group(params)
        if not session.admin_can_see_guest_group(guest):
            raise HTTPRedirect('index?message={}', 'You cannot view {} groups'.format(guest.group_type_label.lower()))
        
        guest_bio_pic = None
        if guest.bio:
            guest_bio_pic = FileService.get_existing_files(session, guest.bio, and_flags=['bio_pic'])

        if cherrypy.request.method == 'POST':
            if event_id:
                guest.event_id = event_id
            message = check(guest)
            if not message:
                for field in ['estimated_loadin_minutes', 'estimated_performance_minutes']:
                    if field in params:
                        field_name = "load-in" if field == 'estimated_loadin_minutes' else 'performance'
                        if not params.get(field):
                            message = "Please enter more than 0 estimated {} minutes".format(field_name)
                        elif not str(params.get(field, '')).isdigit():
                            message = "Please enter a whole number for estimated {} minutes".format(field_name)
            if not message:
                raise HTTPRedirect('index?message={}{}', guest.group.name, ' data uploaded')

        return {
            'guest': guest,
            'guest_bio_pic': guest_bio_pic,
            'message': message,
        }
