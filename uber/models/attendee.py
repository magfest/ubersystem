import json
import math
import re
from datetime import datetime, timedelta, date
from markupsafe import Markup
from uuid import uuid4
import logging

from pytz import UTC
from sqlalchemy import and_, case, exists, func, or_, select, not_
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import subqueryload, aliased, selectinload, joinedload
from sqlalchemy.schema import ForeignKey, Index, Table, UniqueConstraint
from sqlalchemy.types import Boolean, Uuid, String, DateTime
from sqlmodel import AutoString
from typing import ClassVar

import uber
from uber.config import c
from uber.custom_tags import safe_string, time_day_local, readable_join
from uber.decorators import presave_adjustment, render, cached_property, classproperty
from uber.models import MagModel
from uber.models.group import Group
from uber.models.types import default_relationship as relationship, Choice, DefaultColumn as Column, \
    MultiChoice, TakesPaymentMixin, DefaultField as Field, DefaultRelationship as Relationship
from uber.utils import add_opt, get_age_from_birthday, get_age_conf_from_birthday, hour_day_format, \
    localized_now, mask_string, normalize_email, normalize_email_legacy, remove_opt, RegistrationCode, listify, groupify

log = logging.getLogger(__name__)


__all__ = ['Attendee', 'AttendeeAccount', 'BadgeInfo', 'BadgePickupGroup', 'BadgeWaitlistSignup', 'FoodRestrictions']


RE_NONDIGIT = re.compile(r'\D+')


# The order of name_suffixes is important. It should be sorted in descending
# order, using the length of the suffix with periods removed.
name_suffixes = [
    'Sisters of Our Lady of Charity of the Good Shepherd',
    'Sisters of Holy Names of Jesus and Mary',
    'Sisters of Holy Names of Jesus & Mary',
    'United States Marine Corps Reserve',
    'Certified Fund Raising Executive',
    'United States Air Force Reserve',
    'Doctor of Veterinary Medicine',
    'Society of Holy Child Jesus',
    'Certified Public Accountant',
    'United States Navy Reserve',
    'United States Marine Corps',
    'United States Army Reserve',
    'Sister of Saint Mary Order',
    'Registered Nurse Clinician',
    'Congregation of Holy Cross',
    'Chartered Life Underwriter',
    'United States Coast Guard',
    'Doctor of Dental Medicine',
    'Doctor of Dental Surgery',
    'United States Air Force',
    'Doctor of Chiropractic',
    'Protestant Episcopal',
    'Order of St Benedict',
    'Sisters of St. Joseph',
    'Doctor of Philosophy',
    'Doctor of Osteopathy',
    'Doctor of Education',
    'Blessed Virgin Mary',
    'Doctor of Optometry',
    'United States Navy',
    'United States Army',
    'Doctor of Divinity',
    'Doctor of Medicine',
    'Society of Jesus',
    'Registered Nurse',
    'Police Constable',
    'Post Commander',
    'Doctor of Laws',
    'Past Commander',
    'Incorporated',
    'Juris Doctor',
    'The Fourth',
    'The Second',
    'The Third',
    'The First',
    'the 4th',
    'the 3rd',
    'the 2nd',
    'the 1st',
    'Retired',
    'Limited',
    'Esquire',
    'Senior',
    'Junior',
    'USMCR',
    'USAFR',
    'USNR',
    'USMC',
    'USCG',
    'USAR',
    'USAF',
    'S.S.M.O.',
    'S.N.J.M.',
    'S.H.C.J.',
    'CFRE',
    'USN',
    'USA',
    'R.N.C.',
    'R.G.S',
    'Ret.',
    'O.S.B.',
    'Ltd.',
    'LL.D.',
    'Inc.',
    'Ed.D.',
    'D.V.M.',
    'C.S.J.',
    'C.S.C.',
    'CPA',
    'CLU',
    'B.V.M.',
    'Ph.D.',
    'D.M.D.',
    'D.D.S.',
    '4th',
    '3rd',
    '2nd',
    '1st',
    'III',
    'Esq.',
    'S.J.',
    'R.N.',
    'P.E.',
    'P.C.',
    'D.D.',
    'D.C.',
    'O.D.',
    'M.D.',
    'J.D.',
    'D.O.',
    'Sr.',
    'Jr.',
    'IV',
    'II']


normalized_name_suffixes = [re.sub(r'[,\.]', '', s.lower()) for s in name_suffixes]


class BadgeWaitlistSignup(MagModel, table=True):
    attendee_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee.id', nullable=True, index=True)
    attendee: 'Attendee' = Relationship(
        back_populates="waitlist_signup",
        sa_relationship_kwargs={'foreign_keys': 'BadgeWaitlistSignup.attendee_id', 'lazy': 'joined', 'single_parent': True})
    attendee_account_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee_account.id', nullable=True, index=True)
    attendee_account: 'AttendeeAccount' = Relationship(back_populates="waitlist_signups")
    refund_badge_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee.id', nullable=True, index=True)
    refund_badge: 'Attendee' = Relationship(
        back_populates="waitlist_refund",
        sa_relationship_kwargs={'foreign_keys': 'BadgeWaitlistSignup.refund_badge_id', 'lazy': 'joined', 'single_parent': True})

    signup_time: datetime = Field(sa_type=DateTime(timezone=True), default_factory=lambda: datetime.now(UTC))
    offered_badge: datetime | None = Field(sa_type=DateTime(timezone=True), nullable=True, default=None, index=True)
    waitlist_type: int = Field(sa_column=Column(Choice(c.BADGE_OPTS)), default=c.ATTENDEE_BADGE)
    waitlist_position: int = Field(default=0, index=True)
    status: int = Field(sa_column=Column(Choice(c.WAITLIST_STATUS_OPTS), index=True), default=c.PENDING)
    signup_order: int = 1
    first_name: str = ''
    last_name: str = ''
    legal_name: str = ''
    email: str = ''
    birthdate: date | None = None
    offer_without_adult: bool = False

    email_model_name: ClassVar = 'signup'

    def __repr__(self):
        return f"<BadgeWaitlistSignup id='{self.id}' full_name='{self.full_name}'>"

    @presave_adjustment
    def cant_offer_without_adult(self):
        if self.birthdate and self.age_now_or_at_con < c.ACCOMPANYING_ADULT_AGE:
            self.offer_without_adult = False

    @property
    def age_group_conf(self):
        return get_age_conf_from_birthday(self.birthdate, c.NOW_OR_AT_CON)

    @property
    def age_now_or_at_con(self):
        if not self.birthdate:
            return None

        return get_age_from_birthday(self.birthdate, c.NOW_OR_AT_CON)
    
    @hybrid_property
    def full_name(self):
        return f'{self.first_name} {self.last_name}'

    @full_name.expression
    def full_name(cls):
        return case(
            (or_(cls.first_name == None, cls.first_name == ''), 'zzz'),  # noqa: E711
            else_=func.lower(cls.first_name + ' ' + cls.last_name))

    @hybrid_property
    def normalized_email(self):
        return normalize_email_legacy(self.email)

    @normalized_email.expression
    def normalized_email(cls):
        return func.replace(func.lower(func.trim(cls.email)), '.', '')

    @property
    def estimated_badge_cost(self):
        attendee = Attendee(badge_type=self.waitlist_type, birthdate=self.birthdate)
        badge_cost = attendee.new_badge_cost

        if attendee.age_discount < 1:
            badge_cost = badge_cost - int(attendee.age_discount * badge_cost)
        elif attendee.age_discount >= 999:
            badge_cost = None  # Free badge
        
        return badge_cost

    @classmethod
    def current_positions(cls, session, signups):
        """Map each waiting signup's id to its place in line among signups still waiting in its badge type.

        Signups that were offered a badge, cancelled, or never given a queue number are left out.
        """
        waiting_signup_ids = []
        waiting_badge_types = set()
        for signup in signups:
            has_queue_number = bool(signup.waitlist_position)
            still_waiting = signup.offered_badge is None and signup.status == c.PENDING
            if has_queue_number and still_waiting:
                waiting_signup_ids.append(signup.id)
                waiting_badge_types.add(signup.waitlist_type)

        if not waiting_signup_ids:
            return {}

        # Number every waiting signup 1, 2, 3... etc... in queue order, restarting for each badge type.
        place_in_line = func.row_number().over(
            partition_by=cls.waitlist_type,
            order_by=cls.waitlist_position,
        ).label('place_in_line')

        everyone_waiting = session.query(cls.id, place_in_line).filter(
            cls.waitlist_type.in_(waiting_badge_types),
            cls.waitlist_position != 0,
            cls.offered_badge == None,  # noqa: E711
            cls.status == c.PENDING,
        ).subquery()

        # The numbering has to cover everyone waiting so the requested signups are picked out afterward.
        requested_rows = session.query(everyone_waiting.c.id, everyone_waiting.c.place_in_line).filter(
            everyone_waiting.c.id.in_(waiting_signup_ids))

        positions = {}
        for signup_id, position in requested_rows:
            positions[signup_id] = position
        return positions

    @property
    def current_waitlist_position(self):
        if self.session is not None:
            positions = BadgeWaitlistSignup.current_positions(self.session, [self])
            return positions.get(self.id)

        from uber.models import Session
        with Session() as session:
            positions = BadgeWaitlistSignup.current_positions(session, [self])
            return positions.get(self.id)

    def waitlist_position_trunc(self, position=None):
        # If a position is not passed, we fall back to our own current_waitlist_position
        # This may involve extra roundtrips to the DB
        position = position or self.current_waitlist_position or 0

        if c.WAITLIST_MAX_POSITION and position > c.WAITLIST_MAX_POSITION:
            return f'{c.WAITLIST_MAX_POSITION}+'
        return position

    @property
    def badge_offer_expiry_time(self):
        hours_time = self.offered_badge + timedelta(hours=c.WAITLIST_OFFER_HOURS)
        return hours_time.astimezone(c.EVENT_TIMEZONE).replace(hour=23, minute=59, second=59, microsecond=59)

    @property
    def cannot_purchase_reason(self):
        if self.attendee and self.attendee.badge_status != c.PENDING_STATUS:
            return "This badge has already been purchased!"
        if not self.offered_badge:
            return "This badge is not available to purchase from the waitlist yet."
        if self.status == c.EXPIRED:
            return "The offer for this badge is expired and you can no longer purchase it."
        if self.status in [c.CANCELLED, c.REMOVED]:
            return "This waitlist signup was cancelled."
        return ""

    @classmethod
    def signups_need_accompanying_adult(cls, signups):
        has_child = False

        for signup in signups:
            age = signup.age_now_or_at_con
            if age is None:
                # No birthdate, or one that did not parse; it cannot count as a child or an adult.
                continue

            if age < c.ACCOMPANYING_ADULT_AGE:
                has_child = True
            if age >= 18:
                return False

        return has_child


class BadgeInfo(MagModel, table=True):
    """
    Attendee: joined
    """

    attendee_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee.id', nullable=True)
    attendee: 'Attendee' = Relationship(back_populates="allocated_badges", sa_relationship_kwargs={'lazy': 'joined'})
    active: bool = False
    picked_up: datetime | None = Field(sa_type=DateTime(timezone=True), nullable=True, default=None)
    reported_lost: datetime | None = Field(sa_type=DateTime(timezone=True), nullable=True, default=None)
    ident: int = Field(default=0, index=True)

    def __repr__(self):
        return f"<BadgeInfo ident='{self.ident}'>"

    def assign(self, attendee_id):
        if self.attendee_id:
            if self.attendee_id == attendee_id:
                self.active = True
            return

        self.attendee_id = attendee_id
        self.active = True

    def unassign(self):
        if not self.picked_up:
            self.attendee_id = None

        self.active = False

    def activate(self):
        if not self.attendee_id:
            return
        
        self.active = True
        if self.attendee.checked_in:
            self.check_in()

    def report_lost(self):
        if not self.attendee_id:
            return

        self.reported_lost = datetime.now(UTC)
        self.active = False
    
    def check_in(self, checkin_time=None):
        if not self.attendee_id:
            return

        self.picked_up = checkin_time or datetime.now(UTC)


Index('ix_badge_info_attendee_id', BadgeInfo.attendee_id.desc())
# Free badge numbers only; get_next_badge_num scans this instead of the whole table.
Index('ix_badge_info_free_ident', BadgeInfo.ident,
      postgresql_where=BadgeInfo.attendee_id == None, sqlite_where=BadgeInfo.attendee_id == None)  # noqa: E711


class Attendee(MagModel, TakesPaymentMixin, table=True):
    watchlist_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='watch_list.id', nullable=True)
    watch_list: "WatchList" = Relationship(back_populates="attendees", sa_relationship_kwargs={'lazy': 'select'})

    group_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='group.id', nullable=True)
    group: 'Group' = Relationship(back_populates="attendees", sa_relationship_kwargs={'foreign_keys': 'Attendee.group_id', 'lazy': 'select'})
    
    badge_pickup_group_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='badge_pickup_group.id', nullable=True,
                                              index=True)
    badge_pickup_group: 'BadgePickupGroup' = Relationship(back_populates="attendees", sa_relationship_kwargs={'lazy': 'select'})

    creator_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee.id', nullable=True)
    creator: 'Attendee' = Relationship(
        back_populates="created_badges",
        sa_relationship_kwargs={'foreign_keys': 'Attendee.creator_id', 'lazy': 'select', 'remote_side': 'Attendee.id'})
    created_badges: list['Attendee'] = Relationship(
        back_populates="creator",
        sa_relationship_kwargs={'foreign_keys': 'Attendee.creator_id', 'order_by': 'Attendee.full_name'})

    current_attendee_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee.id', nullable=True)
    current_attendee: 'Attendee' = Relationship(
        back_populates="old_badges",
        sa_relationship_kwargs={'foreign_keys': 'Attendee.current_attendee_id', 'lazy': 'select', 'remote_side': 'Attendee.id'})
    old_badges: list['Attendee'] = Relationship(
        back_populates="current_attendee",
        sa_relationship_kwargs={'foreign_keys': 'Attendee.current_attendee_id', 'order_by': 'Attendee.badge_status'})
    
    allocated_badges: list['BadgeInfo'] = Relationship(back_populates="attendee")
    active_badge: 'BadgeInfo' = Relationship(sa_relationship=relationship(
        'BadgeInfo',
        primaryjoin='and_(BadgeInfo.attendee_id == Attendee.id,'
        'BadgeInfo.active == True)',
        lazy='joined',
        overlaps="allocated_badges,attendee"))
    waitlist_signup: 'BadgeWaitlistSignup' = Relationship(back_populates="attendee",
                                                          sa_relationship_kwargs={'foreign_keys': 'BadgeWaitlistSignup.attendee_id'})
    waitlist_refund: 'BadgeWaitlistSignup' = Relationship(back_populates="refund_badge",
                                                         sa_relationship_kwargs={'foreign_keys': 'BadgeWaitlistSignup.refund_badge_id'})

    # NOTE: The cascade relationships for promo_code do NOT include
    # "save-update". During the preregistration workflow, before an Attendee
    # has paid, we create ephemeral Attendee objects that are saved in the
    # cherrypy session, but are NOT saved in the database. If the cascade
    # relationships specified "save-update" then the Attendee would
    # automatically be inserted in the database when the promo_code is set on
    # the Attendee object (which we do not want until the attendee pays).
    #
    # The practical result of this is that we must manually set promo_code_id
    # in order for the relationship to be persisted.
    promo_code_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='promo_code.id', nullable=True, index=True)
    promo_code: 'PromoCode' = Relationship(
        back_populates="used_by", sa_relationship_kwargs={'lazy': 'select', 'cascade': 'merge,refresh-expire,expunge'}
    )
    
    transfer_code: str = ''

    placeholder: bool = Field(default=False, index=True)
    first_name: str = ''
    last_name: str = ''
    legal_name: str = ''
    email: str = Field(default='', index=True)
    birthdate: date | None = None
    age_group: int | None = Field(sa_column=Column(Choice(c.AGE_GROUPS), nullable=True), default=c.AGE_UNKNOWN)

    international: bool = False
    zip_code: str = ''
    address1: str = ''
    address2: str = ''
    city: str = ''
    region: str = ''
    country: str = ''
    ec_name: str = ''
    ec_phone: str = ''
    onsite_contact: str = ''
    no_onsite_contact: bool = False
    cellphone: str = ''
    no_cellphone: bool = False

    requested_accessibility_services: bool = False

    interests: str = Field(sa_type=MultiChoice(c.INTEREST_OPTS), default='')
    found_how: str = ''
    comments: str = ''
    for_review: str = ''
    admin_notes: str = ''

    public_id: str | None = Field(sa_type=Uuid(as_uuid=False), default_factory=lambda: str(uuid4()))
    badge_type: int = Field(sa_column=Column(Choice(c.BADGE_OPTS)), default=c.ATTENDEE_BADGE)
    badge_status: int = Field(sa_column=Column(Choice(c.BADGE_STATUS_OPTS), index=True, admin_only=True), default=c.NEW_STATUS)
    ribbon: str = Field(sa_type=MultiChoice(c.RIBBON_OPTS), default='', admin_only=True)

    # If [[staff_shirt]] is the same as [[shirt]], we only use the shirt column
    shirt: int = Field(sa_column=Column(Choice(c.SHIRT_OPTS)), default=c.NO_SHIRT)
    staff_shirt: int = Field(sa_column=Column(Choice(c.STAFF_SHIRT_OPTS)), default=c.NO_SHIRT)
    num_event_shirts: int = Field(sa_column=Column(Choice(c.STAFF_EVENT_SHIRT_OPTS, allow_unspecified=True)), default=-1)
    shirt_opt_out: int = Field(sa_column=Column(Choice(c.SHIRT_OPT_OUT_OPTS)), default=c.OPT_IN)
    can_spam: bool = False
    regdesk_info: str = ''
    extra_merch: str = ''
    got_merch: bool = False
    got_staff_merch: bool = False
    got_swadge: bool = False
    transferable: int = Field(sa_column=Column(Choice(c.BADGE_TRANSFER_OPTS)), default=c.DEFAULT_TRANSFER)
    imported_staff: bool = False

    reg_station: int | None
    registered: datetime = Field(sa_type=DateTime(timezone=True), default_factory=lambda: datetime.now(UTC))
    confirmed: datetime | None = Field(sa_type=DateTime(timezone=True), nullable=True, default=None)
    checked_in: datetime | None = Field(sa_type=DateTime(timezone=True), nullable=True)

    paid: int = Field(sa_column=Column(Choice(c.PAYMENT_OPTS), index=True, admin_only=True), default=c.NOT_PAID)
    badge_cost: int | None
    overridden_price: int | None
    amount_extra: int = Field(sa_column=Column(Choice(c.DONATION_TIER_OPTS, allow_unspecified=True)), default=0)
    extra_donation: int = 0

    badge_printed_name: str = ''

    needs_volunteer_doc: bool = False
    volunteer_onboarding_doc: 'SignedDocument' = Relationship(sa_relationship=relationship(
            'SignedDocument',
            primaryjoin='and_(SignedDocument.fk_id == foreign(Attendee.id),'
            'SignedDocument.model == "Attendee", SignedDocument.ident == "volunteer_onboarding")',
            overlaps="active_receipt"))

    active_receipt: 'ModelReceipt' = Relationship(sa_relationship=relationship(
        'ModelReceipt',
        primaryjoin='and_(remote(ModelReceipt.owner_id) == foreign(Attendee.id),'
        'ModelReceipt.owner_model == "Attendee",'
        'ModelReceipt.closed == None)',
        lazy='select'))
    default_cost: int | None

    created_groups: list['Group'] = Relationship(
        back_populates="creator",
        sa_relationship_kwargs={'foreign_keys': 'Group.creator_id', 'order_by': 'Group.name'})

    dept_memberships: list['DeptMembership'] = Relationship(
        back_populates="attendee",
        sa_relationship_kwargs={'lazy': 'select', 'cascade': 'all,delete-orphan', 'passive_deletes': True})
    dept_membership_requests: list['DeptMembershipRequest'] = Relationship(
        back_populates="attendee", sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'lazy': 'select', 'passive_deletes': True})
    assigned_depts: list['Department'] = Relationship(
        back_populates='members',
        sa_relationship_kwargs={
            'order_by': 'Department.name', 'overlaps': 'dept_memberships,attendee',
            'lazy': 'select', 'secondary': 'dept_membership'})
    dept_roles: list['DeptRole'] = Relationship(
        back_populates="attendees",
        sa_relationship_kwargs={
            'secondaryjoin': 'and_(dept_membership_dept_role.c.dept_role_id == DeptRole.id, '
                                  'dept_membership_dept_role.c.dept_membership_id == DeptMembership.id)',
            'secondary': 'join(DeptMembership, dept_membership_dept_role)',
            'order_by': 'DeptRole.name', 'viewonly': True})
    shifts: list['Shift'] = Relationship(
        back_populates="attendee", sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})
    jobs: list['Job'] = Relationship(
        back_populates="attendees_working_shifts",
        sa_relationship_kwargs={'secondary': 'shift', 'order_by': 'Job.name', 'viewonly': True})
    depts_where_working: list['Department'] = Relationship(
        back_populates="attendees_working_shifts",
        sa_relationship_kwargs={'secondary': 'join(Shift, Job)', 'order_by': 'Department.name', 'viewonly': True})
    dept_memberships_with_inherent_role: list['DeptMembership'] = Relationship(sa_relationship=relationship(
        'DeptMembership',
        primaryjoin='and_('
                    'Attendee.id == DeptMembership.attendee_id, '
                    'DeptMembership.has_inherent_role)',
        lazy='select',
        viewonly=True))
    dept_memberships_with_dept_role: list['DeptMembership'] = Relationship(sa_relationship=relationship(
        'DeptMembership',
        primaryjoin='and_('
                    'Attendee.id == DeptMembership.attendee_id, '
                    'DeptMembership.has_dept_role)',
        viewonly=True))
    dept_memberships_with_role: list['DeptMembership'] = Relationship(sa_relationship=relationship(
        'DeptMembership',
        primaryjoin='and_('
                    'Attendee.id == DeptMembership.attendee_id, '
                    'DeptMembership.has_role)',
        viewonly=True))
    dept_memberships_where_can_admin_checklist: list['DeptMembership'] = Relationship(sa_relationship=relationship(
        'DeptMembership',
        primaryjoin='and_('
                    'Attendee.id == DeptMembership.attendee_id, '
                    'or_('
                    'DeptMembership.is_dept_head == True,'
                    'DeptMembership.is_checklist_admin == True))',
        viewonly=True))
    dept_memberships_as_checklist_admin: list['DeptMembership'] = Relationship(sa_relationship=relationship(
        'DeptMembership',
        primaryjoin='and_('
                    'Attendee.id == DeptMembership.attendee_id, '
                    'DeptMembership.is_checklist_admin == True)',
        viewonly=True))

    checklist_admin_depts: list['Department'] = Relationship(
        back_populates="checklist_admins",
        sa_relationship_kwargs={
            'primaryjoin': 'and_(Attendee.id == DeptMembership.attendee_id, '
                                'DeptMembership.is_checklist_admin == True)',
            'secondary': 'dept_membership', 'viewonly': True, 'order_by': 'Department.name'})
    depts_with_inherent_role: list['Department'] = Relationship(
        back_populates="members_with_inherent_role",
        sa_relationship_kwargs={
            'primaryjoin': 'and_(Attendee.id == DeptMembership.attendee_id, '
                                'DeptMembership.has_inherent_role)',
            'secondary': 'dept_membership',
            'order_by': 'Department.name', 'viewonly': True})
    can_admin_checklist_depts: list['Department'] = Relationship(
        back_populates="members_who_can_admin_checklist",
        sa_relationship_kwargs={
            'primaryjoin': 'and_(Attendee.id == DeptMembership.attendee_id, '
                                'or_(DeptMembership.is_checklist_admin == True, '
                                    'DeptMembership.is_dept_head == True))',
            'secondary': 'dept_membership', 'viewonly': True, 'order_by': 'Department.name'})
    poc_depts: list['Department'] = Relationship(
        back_populates="pocs",
        sa_relationship_kwargs={
            'primaryjoin': 'and_(Attendee.id == DeptMembership.attendee_id, '
                                'DeptMembership.is_poc == True)',
            'secondary': 'dept_membership', 'viewonly': True, 'order_by': 'Department.name'})
    explicitly_requested_depts: list['Department'] = Relationship(
        back_populates="explicitly_requesting_attendees",
        sa_relationship_kwargs={
            'secondary': 'dept_membership_request', 'order_by': 'Department.name',
            'overlaps': "attendee,dept_membership_requests,department,membership_requests"})
    requested_depts: list['Department'] = Relationship(
        back_populates="requesting_attendees",
        sa_relationship_kwargs={
            'primaryjoin': 'or_(DeptMembershipRequest.department_id == Department.id, '
                               'DeptMembershipRequest.department_id == None)',
            'secondary': 'dept_membership_request', 'order_by': 'Department.name', 'viewonly': True})
    
    staffing: bool = False
    agreed_to_volunteer_agreement: bool = False
    reviewed_emergency_procedures: bool = False
    reviewed_cash_handling: datetime | None = Field(sa_type=DateTime(timezone=True), nullable=True, default=None)
    name_in_credits: str | None
    walk_on_volunteer: bool = False
    nonshift_minutes: int = 0
    past_years: str = ''
    can_work_setup: bool = False
    can_work_teardown: bool = False

    admin_account: 'AdminAccount' = Relationship(
        back_populates="attendee",
        sa_relationship_kwargs={'lazy': 'select', 'cascade': 'all,delete-orphan', 'passive_deletes': True})
    managers: list['AttendeeAccount'] = Relationship(
        back_populates="attendees",
        sa_relationship_kwargs={'secondary': 'attendee_attendee_account'})
    owned_accounts: list['AttendeeAccount'] = Relationship(
        back_populates="owner",
        sa_relationship_kwargs={'primaryjoin': 'Attendee.id == AttendeeAccount.owner_id'})

    agent_codes: list['ArtShowAgentCode'] = Relationship(back_populates="attendee")
    art_show_application: 'ArtShowApplication' = Relationship(
        back_populates="attendee")
    art_show_receipts: list['ArtShowReceipt'] = Relationship(
        back_populates="attendee",
        sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True, 'overlaps': 'art_show_purchases,buyer'})
    
    marketplace_application: 'ArtistMarketplaceApplication' = Relationship(
        back_populates="attendee", sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})
    artist_alley_info: 'ArtistAlleyInfo' = Relationship(
            back_populates="attendee", sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})
    
    escalation_tickets: list['EscalationTicket'] = Relationship(
        back_populates="attendees", sa_relationship_kwargs={'lazy': 'select', 'secondary': "attendee_escalation_ticket"})
    food_restrictions: 'FoodRestrictions' = Relationship(back_populates="attendee",
                                                         sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})

    promo_code_groups: list['PromoCodeGroup'] = Relationship(back_populates="buyer", sa_relationship_kwargs={'lazy': 'select'})

    no_shirt: 'NoShirt' = Relationship(back_populates="attendee",
                                       sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})
    sales: list['Sale'] = Relationship(back_populates="attendee")
    mpoints_for_cash: list['MPointsForCash'] = Relationship(back_populates="attendee",
                                                            sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})
    old_mpoint_exchanges: list['OldMPointExchange'] = Relationship(
        back_populates="attendee", sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})
    dept_checklist_items: list['DeptChecklistItem'] = Relationship(
        back_populates="attendee", sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})

    indie_developer: 'IndieDeveloper' = Relationship(
        back_populates="attendee")

    # The two ways a staffer can be given a room, tracked independently so an
    # admin can grant or revoke either. hotel_eligible is the shared room
    # (crash space) flag, signed up for through the external staff checklist;
    # staff_lottery_eligible gates entry to the early staff lottery. A staffer
    # may only end up with one actual room.
    hotel_eligible: bool = False
    staff_lottery_eligible: bool = True
    # Hotel-facing legal name overrides. When set, these are the names the
    # attendee wants written on the hotel reservation; otherwise the system
    # falls back to the parsed `legal_first_name` / `legal_last_name`
    # properties (which themselves fall back to `first_name` / `last_name`).
    # Stored once at the attendee level so the same legal-name change
    # propagates across every room they book or occupy.
    hotel_first_name: str = ''
    hotel_last_name: str = ''
    lottery_application: 'LotteryApplication' = Relationship(
        back_populates="attendee")
    room_assignments: list['RoomAssignment'] = Relationship(
        back_populates="attendee",
        sa_relationship_kwargs={'cascade': 'all,delete-orphan',
                                'passive_deletes': True,
                                'foreign_keys': 'RoomAssignment.attendee_id'})
    # Rooms this attendee sleeps in (occupant), as opposed to
    # room_assignments, which they booked (booker / name on reservation).
    occupied_rooms: list['RoomAssignment'] = Relationship(
        back_populates="occupants",
        sa_relationship_kwargs={'secondary': 'room_assignment_occupant'})

    # =========================
    # mits
    # =========================
    mits_applicants: list['MITSApplicant'] = Relationship(
        back_populates="attendee")

    # =========================
    # panels
    # =========================
    assigned_panelists: list['AssignedPanelist'] = Relationship(back_populates="attendee",
                                                                sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})
    panel_applicants: list['PanelApplicant'] = Relationship(
        back_populates="attendee")
    panel_applications: list['PanelApplication'] = Relationship(
        back_populates="poc")
    submitted_panels: list['PanelApplication'] = Relationship(sa_relationship=relationship(
        'PanelApplication',
        secondary='panel_applicant',
        secondaryjoin='and_(PanelApplicant.id == PanelApplication.submitter_id)',
        primaryjoin='and_(Attendee.id == PanelApplicant.attendee_id, PanelApplicant.submitter == True)',
        viewonly=True
        ))
    panel_feedback: 'EventFeedback' = Relationship(back_populates="attendee",
                                                   sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})

    # =========================
    # attractions
    # =========================
    _NOTIFICATION_EMAIL: ClassVar = 0
    _NOTIFICATION_TEXT: ClassVar = 1
    _NOTIFICATION_NONE: ClassVar = 2
    _NOTIFICATION_PREF_OPTS: ClassVar = [
        (_NOTIFICATION_EMAIL, 'Email'),
        (_NOTIFICATION_TEXT, 'Text'),
        (_NOTIFICATION_NONE, 'None')]

    notification_pref: int = Field(sa_column=Column(Choice(_NOTIFICATION_PREF_OPTS)), default=_NOTIFICATION_EMAIL)
    attractions_opt_out: bool = False

    attraction_events: list['AttractionEvent'] = Relationship(
        back_populates="attendees",
        sa_relationship_kwargs={
            'secondary': 'attraction_signup',
            'overlaps': 'attendee,attraction_signups,event,signups'})
    attraction_signups: list['AttractionSignup'] = Relationship(
        back_populates="attendee",
        sa_relationship_kwargs={'order_by': 'AttractionSignup.signup_time', 'cascade': 'all,delete-orphan', 'passive_deletes': True})
    attraction_notifications: list['AttractionNotification'] = Relationship(
        back_populates="attendee",
        sa_relationship_kwargs={'order_by': 'AttractionNotification.sent_time', 'cascade': 'all,delete-orphan', 'passive_deletes': True})

    # =========================
    # tabletop
    # =========================
    games: list['TabletopGame'] = Relationship(back_populates="attendee",
                                               sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})
    checkouts: list['TabletopCheckout'] = Relationship(back_populates="attendee",
                                                       sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})
    
    # =========================
    # badge printing
    # =========================
    print_requests: list['PrintJob'] = Relationship(
        back_populates="attendee",
        sa_relationship_kwargs={'order_by': 'desc(PrintJob.last_updated)', 'cascade': 'all,delete-orphan', 'passive_deletes': True})

    # =========================
    # art show
    # =========================
    art_show_bidder: 'ArtShowBidder' = Relationship(back_populates="attendee",
                                                    sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})
    art_show_purchases: list['ArtShowPiece'] = Relationship(
        back_populates="buyer",
        sa_relationship_kwargs={'secondary': 'art_show_receipt'})
    art_agent_apps: list['ArtShowApplication'] = Relationship(
        back_populates="agents",
        sa_relationship_kwargs={
            'secondaryjoin': 'and_(ArtShowAgentCode.app_id == ArtShowApplication.id, ArtShowAgentCode.cancelled == None)',
            'secondary': 'art_show_agent_code', 'viewonly': True
        })

    _attendee_table_args: ClassVar = [
        Index('ix_attendee_paid_group_id', 'paid', 'group_id'),
        Index('ix_attendee_badge_status_badge_type', 'badge_status', 'badge_type'),
        Index('ix_attendee_amount_extra_badge_status', 'amount_extra', 'badge_status'),
    ]

    __table_args__: ClassVar = tuple(_attendee_table_args)
    _repr_attr_names: ClassVar = ['full_name']

    def to_dict(self, *args, **kwargs):
        # Kludgey fix for SQLAlchemy breaking our stuff
        d = super().to_dict(*args, **kwargs)
        d.pop('receipt_changes', None)
        d['badge_num'] = self.badge_num
        return d

    @presave_adjustment
    def _misc_adjustments(self):
        if self.birthdate == '':
            self.birthdate = None

        if not self.extra_donation:
            self.extra_donation = 0

        if not self.gets_any_kind_of_shirt:
            self.shirt = c.NO_SHIRT

        if not self.badge_cost:
            self.badge_cost = self.calculate_badge_cost()

        if self.badge_cost == 0 and self.paid in [c.NOT_PAID, c.PAID_BY_GROUP]:
            self.paid = c.NEED_NOT_PAY

        if self.birthdate:
            self.age_group = self.age_group_conf['val']
            if self.age_now_or_at_con < 13:
                self.can_spam = False

        for attr in ['first_name', 'last_name']:
            value = getattr(self, attr, '')
            if value and (value.isupper() or value.islower()):
                setattr(self, attr, value.title())

        if self.legal_name and self.full_name == self.legal_name:
            self.legal_name = ''

        if self.promo_code and self.promo_code_groups:
            self.promo_code = None
        
        if self.group and not getattr(self, 'is_group_save', False):
            self.group.presave_adjustments()

    @presave_adjustment
    def _status_adjustments(self):
        from uber.email import EmailService

        if self.group and self.paid == c.PAID_BY_GROUP and self.has_or_will_have_badge:
            if not self.group.is_valid and (c.DEALER_BADGE_PRICE != c.INITIAL_ATTENDEE or not self.first_name):
                self.badge_status = c.INVALID_GROUP_STATUS
            elif self.group.is_dealer and self.group.status not in c.DEALER_ACCEPTED_STATUSES:
                self.badge_status = c.UNAPPROVED_DEALER_STATUS

        if self.badge_status == c.INVALID_GROUP_STATUS and (
                not self.group or self.group.is_valid or self.paid != c.PAID_BY_GROUP):
            self.badge_status = c.NEW_STATUS

        if self.badge_status == c.UNAPPROVED_DEALER_STATUS and (not self.group or
                                                                not self.group.is_dealer or
                                                                self.paid != c.PAID_BY_GROUP or
                                                                self.group.status in c.DEALER_ACCEPTED_STATUSES):
            self.badge_status = c.NEW_STATUS

        if self.badge_status == c.WATCHED_STATUS and not self.banned:
            self.badge_status = c.NEW_STATUS

        if self.badge_status == c.NEW_STATUS and self.banned:
            self.badge_status = c.WATCHED_STATUS
            EmailService.queue_email(self.session, 'watchlist_match_admin', to=[c.REGDESK_EMAIL, c.SECURITY_EMAIL],
                                     data={'full_name': self.full_name, 'attendee_id': self.id})

        elif self.badge_status == c.NEW_STATUS and not self.placeholder and self.first_name and (
                    self.paid in [c.HAS_PAID, c.NEED_NOT_PAY, c.REFUNDED]
                    or self.paid == c.PAID_BY_GROUP
                    and self.group
                    and not self.group.is_unpaid):
            self.badge_status = c.COMPLETED_STATUS

        if not self.has_or_will_have_badge and self.badge_status != c.PENDING_STATUS:
            self.badge_pickup_group = None

    @presave_adjustment
    def _staffing_adjustments(self):
        import six

        if self.is_dept_head:
            self.staffing = True
            if self.paid == c.NOT_PAID:
                self.paid = c.NEED_NOT_PAY
        else:
            if self.volunteering_badge_or_ribbon and self.is_new:
                self.staffing = True

        if not self.is_new:
            old_ribbon = self.orig_value_of('ribbon') or []
            if old_ribbon:
                old_ribbon = [int(i) for i in str(self.orig_value_of('ribbon')).split(',')]
            old_staffing = self.orig_value_of('staffing')

            if old_staffing and not self.staffing or c.VOLUNTEER_RIBBON not in self.ribbon_ints \
                    and c.VOLUNTEER_RIBBON in old_ribbon and not self.is_dept_head:
                self.unset_volunteering()

    @presave_adjustment
    def staffing_badge_and_ribbon_adjustments(self):
        if self.badge_type in [c.STAFF_BADGE, c.CONTRACTOR_BADGE]:
            self.ribbon = remove_opt(self.ribbon_ints, c.VOLUNTEER_RIBBON)

        elif self.staffing and not self.volunteering_badge_or_ribbon:
            self.ribbon = add_opt(self.ribbon_ints, c.VOLUNTEER_RIBBON)

        if self.badge_type in [c.STAFF_BADGE, c.CONTRACTOR_BADGE]:
            self.staffing = True
            if not self.overridden_price and self.paid in [c.NOT_PAID, c.PAID_BY_GROUP]:
                self.paid = c.NEED_NOT_PAY

    @presave_adjustment
    def badge_adjustments(self):
        from uber.badge_funcs import needs_badge_num

        if self.badge_type == c.PSEUDO_DEALER_BADGE:
            self.ribbon = add_opt(self.ribbon_ints, c.DEALER_RIBBON)
        
        if c.CHILD_BADGE_TYPE_ENABLED and self.badge_type == c.PSEUDO_UNDER_13_BADGE:
            self.badge_type = c.CHILD_BADGE
            self.ribbon = add_opt(self.ribbon_ints, c.UNDER_13)

        self.badge_type = self.badge_type_real

        old_type = self.orig_value_of('badge_type')

        if old_type != self.badge_type or needs_badge_num(self) and not self.badge_num:
            self.session.update_badge(self)

    @presave_adjustment
    def _use_promo_code(self):
        if c.BADGE_PROMO_CODES_ENABLED and self.promo_code and not self.overridden_price and self.is_unpaid:
            if self.badge_cost_with_promo_code > 0:
                self.overridden_price = self.badge_cost_with_promo_code
            else:
                self.paid = c.NEED_NOT_PAY

    @presave_adjustment
    def refunded_if_receipt_has_refund(self):
        if self.paid == c.HAS_PAID and self.active_receipt and self.active_receipt.refund_total:
            self.paid = c.REFUNDED

    @presave_adjustment
    def update_default_cost(self):
        if self.is_valid or self.badge_status == c.PENDING_STATUS:
            self.default_cost = self.calc_default_cost()

    @hybrid_property
    def default_cost_cents(self):
        return self.default_cost * 100

    @presave_adjustment
    def assign_creator(self):
        if self.is_new and not self.creator_id:
            self.creator_id = self.session.admin_attendee().id if self.session.admin_attendee() else None

    @presave_adjustment
    def assign_number_after_payment(self):
        if c.AT_THE_CON:
            if self.has_personalized_badge and not self.badge_num and not self.amount_unpaid:
                self.session.update_badge(self)

    @presave_adjustment
    def match_account_if_exists(self):
        if c.ATTENDEE_ACCOUNTS_ENABLED and self.email and not self.managers:
            self.session.match_attendee_to_account(self)

    @property
    def has_sso_email(self):
        if c.SSO_EMAIL_DOMAINS:
            local, domain = normalize_email(self.email, split_address=True)
            return domain in c.SSO_EMAIL_DOMAINS
        elif c.OIDC_ENABLED:
            return True

    @hybrid_property
    def times_printed(self):
        return len([job.id for job in self.print_requests if job.printed])

    @times_printed.expression
    def times_printed(cls):
        from uber.models import PrintJob

        return select(func.count(PrintJob.id)
                      ).where(and_(PrintJob.attendee_id == cls.id,
                                   PrintJob.printed != None)).label('times_printed')  # noqa: E711
    
    @property
    def print_status(self):
        if not self.print_requests:
            return "Not Printed"

        job = self.print_requests[0]
        
        if job.printed != None:
            if self.times_printed > 1:
                return f"Printed {time_day_local(job.printed)} ({self.times_printed} Prints Total)"
            return f"Printed {time_day_local(job.printed)}"
        elif job.errors == "":
            if job.queued:
                return f"Queued {time_day_local(job.queued)}"
            elif job.ready == True:
                return f"Ready to Print"
            else:
                return f"Pending Payment"
        else:
            return "Print Job Errored"

    @property
    def group_membership(self):
        return self.group_id or ''

    @group_membership.setter
    def group_membership(self, value):
        if self.group_id and self.group_id == value:
            return

        if self.group and self.group.leader_id == self.id:
            self.session.add(self.group)
            self.group.leader_id = None
        if value:
            self.group_id = value
        else:
            self.group_id = None

    @property
    def badge_num(self):
        if self.active_badge:
            return self.active_badge.ident

    @badge_num.setter
    def badge_num(self, value):
        try:
            value = int(value)
        except TypeError:
            pass

        if self.badge_num and self.badge_num == value or not self.session:
            return
        elif value == '' or value is None:
            if self.badge_num:
                self.session.add(self.active_badge)
                self.active_badge.unassign()
                self.session.update_badge(self)
            return

        badge = self.session.query(BadgeInfo).filter(BadgeInfo.ident == value,
                                                     BadgeInfo.attendee_id == None).first()
        if badge:
            if self.badge_num:
                self.session.add(self.active_badge)
                self.active_badge.unassign()
            badge.assign(self.id)
            if self.checked_in:
                badge.check_in(self.checked_in)
            self.session.add(badge)
            self.active_badge = badge

    @property
    def lost_badges(self):
        return [badge for badge in self.allocated_badges if badge.active == False and badge.reported_lost != None]
    
    def check_in(self):
        self.checked_in = datetime.now(UTC)
        pickup_group = self.badge_pickup_group
        if pickup_group:
            pickup_group.attendees.remove(self)
            if not pickup_group.attendees:
                self.session.delete(pickup_group)

        if not self.active_badge:
            new_badge = self.session.get_next_badge_num(self.badge_type_real)
            if not new_badge:
                return
            new_badge.assign(self.id)
            new_badge.check_in(self.checked_in)
        else:
            self.active_badge.check_in(self.checked_in)
    
    def undo_checkin(self):
        self.checked_in = None
        self.active_badge.picked_up = None

    @property
    def age_now_or_at_con(self):
        if not self.birthdate:
            return None

        return get_age_from_birthday(self.birthdate, c.NOW_OR_AT_CON)

    @presave_adjustment
    def not_attending_need_not_pay(self):
        if self.badge_status == c.NOT_ATTENDING:
            self.paid = c.NEED_NOT_PAY

    @presave_adjustment
    def child_badge(self):
        if c.CHILD_BADGE_TYPE_ENABLED and self.age_now_or_at_con is not None and self.age_now_or_at_con < 18 \
                and self.badge_type == c.ATTENDEE_BADGE:
            self.badge_type = c.CHILD_BADGE
            self.session.update_badge(self)
            if self.age_now_or_at_con < 13:
                self.ribbon = add_opt(self.ribbon_ints, c.UNDER_13)

    @presave_adjustment
    def child_ribbon_or_not(self):
        if c.PSEUDO_UNDER_13_BADGE in c.PREREG_BADGE_TYPES:
            if self.age_now_or_at_con is not None and self.age_now_or_at_con < 13:
                self.ribbon = add_opt(self.ribbon_ints, c.UNDER_13)
            elif c.UNDER_13 in self.ribbon_ints and self.age_now_or_at_con and self.age_now_or_at_con >= 13:
                self.ribbon = remove_opt(self.ribbon_ints, c.UNDER_13)

    @presave_adjustment
    def child_to_attendee(self):
        if self.badge_type == c.CHILD_BADGE and self.age_now_or_at_con is not None and self.age_now_or_at_con >= 18:
            self.badge_type = c.ATTENDEE_BADGE
            self.session.update_badge(self)
            self.ribbon = remove_opt(self.ribbon_ints, c.UNDER_13)

    @property
    def art_show_receipt(self):
        open_receipts = [receipt for receipt in self.art_show_receipts if not receipt.closed]
        if open_receipts:
            return open_receipts[0]

    @property
    def full_address(self):
        if self.country and self.city and (
                    self.region or self.country not in ['United States', 'Canada']) and self.address1:
            return True

    def unset_volunteering(self):
        self.staffing = False
        self.dept_membership_requests = []
        self.requested_depts = []
        self.dept_memberships = []
        self.ribbon = remove_opt(self.ribbon_ints, c.VOLUNTEER_RIBBON)
        if self.badge_type in [c.STAFF_BADGE, c.CONTRACTOR_BADGE]:
            self.badge_type = c.ATTENDEE_BADGE
        del self.shifts[:]

    @property
    def assigned_depts_opts(self):
        return [(d.id, d.name) for d in self.assigned_depts]

    @property
    def access_sections(self):
        from uber.models import AdminAccount
        """
        Returns what site sections an attendee 'belongs' to based on their properties.
        We use this list to determine which admins can create, edit, and view the attendee.
        """
        section_list = []
        if self.staffing_or_will_be:
            section_list.append('shifts_admin')
        if (self.group and self.group.guest and self.group.guest.group_type in AdminAccount.checklist_access_matrix['band_admin']) \
                or (self.badge_type == c.GUEST_BADGE and c.BAND in self.ribbon_ints):
            section_list.append('band_admin')
        if (self.group and self.group.guest and self.group.guest.group_type in AdminAccount.checklist_access_matrix['guest_admin']) \
                or (self.badge_type == c.GUEST_BADGE and c.BAND not in self.ribbon_ints):
            section_list.append('guest_admin')
        if c.PANELIST_RIBBON in self.ribbon_ints:
            section_list.append('panels_admin')
        if self.is_dealer:
            section_list.append('dealer_admin')
        if self.mits_applicants:
            section_list.append('mits_admin')
        if c.MIVS in self.ribbon_ints or self.group and self.group.guest and self.group.guest.group_type == c.MIVS:
            section_list.append('showcase_admin')
        if self.art_show_application or self.art_show_bidder or self.art_show_purchases or self.art_agent_apps:
            section_list.append('art_show_admin')
        if self.marketplace_application:
            section_list.append('marketplace_admin')
        if self.lottery_application:
            section_list.append('hotel_lottery_admin')
        return section_list

    def admin_read_access(self):
        from uber.models import Session
        with Session() as session:
            return session.admin_attendee_max_access(self)

    def admin_write_access(self):
        from uber.models import Session
        with Session() as session:
            return session.admin_attendee_max_access(self, read_only=False)

    @hybrid_property
    def normalized_transfer_code(self):
        return RegistrationCode.normalize_code(self.transfer_code)

    @normalized_transfer_code.expression
    def normalized_transfer_code(cls):
        return RegistrationCode.sql_normalized_code(cls.transfer_code)

    @property
    def cannot_edit_badge_status_reason(self):
        full_reg_admin = False
        from uber.models import Session
        with Session() as session:
            full_reg_admin = bool(session.current_admin_account().full_registration_admin)
        if c.ADMIN_BADGES_NEED_APPROVAL and not full_reg_admin and self.badge_status == c.PENDING_STATUS:
            return "This badge must be approved by an admin."
        if self.badge_status == c.WATCHED_STATUS and self.banned:
            if not c.HAS_SECURITY_ADMIN_ACCESS:
                return "Please escalate this case to someone with access to the watchlist."
            else:
                return "Please view this person's watchlist entry to clear them for check-in."
        if c.AT_THE_CON and not c.HAS_REG_ADMIN_ACCESS:
            return "Altering the badge status is disabled during the event. The system will update it automatically."
        return ''

    @property
    def ribbon_and_or_badge(self):
        if self.ribbon and self.badge_type != c.ATTENDEE_BADGE:
            return ' / '.join([self.badge_type_label] + self.ribbon_labels)
        elif self.ribbon:
            return ' / '.join(self.ribbon_labels)
        else:
            return self.badge_type_label

    @property
    def badge_type_real(self):
        return uber.badge_funcs.get_real_badge_type(self.badge_type)

    @property
    def attendance_type(self):
        if len(c.FORMATTED_ATTENDANCE_TYPES) <= 1:
            # c.SINGLE_DAY is not defined in this case
            return c.WEEKEND
        return c.SINGLE_DAY if self.badge_type == c.ONE_DAY_BADGE or self.is_presold_oneday else c.WEEKEND

    @property
    def available_attendance_type_opts(self):
        if self.is_new or self.is_unpaid:
            return c.FORMATTED_ATTENDANCE_TYPES
        attendance_types = [{
            'name': c.ATTENDANCE_TYPES[c.WEEKEND],
            'desc': "Allows access to the convention for its duration.",
            'value': c.WEEKEND,
        }]
        if self.attendance_type == c.SINGLE_DAY:
            attendance_types.append({
            'name': c.ATTENDANCE_TYPES[c.SINGLE_DAY],
            'desc': "Allows access to the convention for one day.",
            'value': c.SINGLE_DAY,
            })
        return attendance_types

    @property
    def available_single_badge_opts(self):
        # You can't switch between single-day badges, so this is all or nothing
        if self.is_new or self.is_unpaid:
            return c.FORMATTED_SINGLE_BADGES

        return [{
            'name': self.badge_type_label,
            'desc': 'Can be upgraded to an Attendee badge later.',
            'value': self.badge_type
            }]

    @property
    def available_badge_type_opts(self):
        if self.is_new or self.badge_type == c.ATTENDEE_BADGE and self.is_unpaid:
            return c.FORMATTED_BADGE_TYPES
        
        if self.badge_type == c.ONE_DAY_BADGE or self.is_presold_oneday:
            return c.FORMATTED_BADGE_TYPES

        badge_type_price = c.BADGE_TYPE_PRICES[self.badge_type] if self.badge_type in c.BADGE_TYPE_PRICES else 0

        badge_type_opts = [{
            'name': self.badge_type_label,
            'desc': 'An upgraded badge with perks.'
                    if badge_type_price else 'Allows access to the convention for its duration.',
            'value': self.badge_type
            }]

        for opt in c.FORMATTED_BADGE_TYPES[1:]:
            if 'price' not in opt or badge_type_price < opt['price']:
                badge_type_opts.append(opt)

        return badge_type_opts

    @property
    def available_amount_extra_opts(self):
        if self.is_new or self.amount_extra == 0 or self.is_unpaid:
            return c.FORMATTED_MERCH_TIERS

        preordered_merch_opts = []

        for opt in c.FORMATTED_MERCH_TIERS:
            if 'price' not in opt or self.amount_extra <= opt['price']:
                preordered_merch_opts.append(opt)

        return preordered_merch_opts

    @property
    def badge_cost_with_promo_code(self):
        return self.calculate_badge_cost(use_promo_code=True)

    def calculate_badge_cost(self, use_promo_code=False, include_price_override=True):
        if self.paid == c.NEED_NOT_PAY or self.badge_status == c.NOT_ATTENDING:
            return 0
        elif self.overridden_price is not None and include_price_override:
            return self.overridden_price
        elif self.is_dealer:
            return c.DEALER_BADGE_PRICE
        elif self.promo_code_groups or (self.group and self.group.auto_recalc and self.paid == c.PAID_BY_GROUP):
            return c.get_group_price()
        else:
            cost = self.new_badge_cost

        if c.BADGE_PROMO_CODES_ENABLED and self.promo_code and use_promo_code:
            return self.promo_code.calculate_discounted_price(cost)
        else:
            return cost

    @property
    def base_badge_prices_cost(self):
        # This is a special type of cost that accounts for badge upgrades for comped attendees
        if self.paid == c.NEED_NOT_PAY:
            return self.new_badge_cost
        return self.calculate_badge_cost()

    def undo_extras(self):
        receipt = self.active_receipt
        if receipt and receipt.payment_total and receipt.payment_total != receipt.pending_total:
            return "Could not undo extras, this attendee has payments recorded!"
        self.amount_extra = 0
        self.extra_donation = 0
        if self.badge_type in c.BADGE_TYPE_PRICES:
            self.badge_type = c.ATTENDEE_BADGE

    @property
    def promo_code_discounts_badge(self):
        return self.promo_code and c.BASE_BADGE in self.promo_code.discount_on_ints

    @property
    def qualifies_for_discounts(self):
        return not self.promo_code_discounts_badge and self.paid != c.NEED_NOT_PAY and self.overridden_price is None \
            and not self.is_dealer and self.badge_type not in c.BADGE_TYPE_PRICES

    @property
    def in_free_group(self):
        if self.promo_code_groups:
            return not self.promo_code_groups[0].total_cost
        if self.group:
            return not self.group.cost
        return False

    @property
    def new_badge_cost(self):
        # What this badge would cost if it were new, i.e., not taking into
        # account special overrides or upgrades
        registered = self.registered_local if self.registered else uber.utils.localized_now()
        if self.is_dealer:
            return c.DEALER_BADGE_PRICE
        elif self.badge_type == c.ONE_DAY_BADGE:
            return c.get_oneday_price(dt=registered)
        elif self.is_presold_oneday:
            return c.get_oneday_price(badge_type=self.badge_type)
        else:
            return c.get_attendee_price(registered)

    @property
    def promo_code_code(self):
        """
        Convenience property for accessing `promo_code.code` if available.

        Returns:
            str: `promo_code.code` if `promo_code` is not `None`, empty string
                otherwise.
        """
        return self.promo_code.code if self.promo_code else ''

    @property
    def age_discount(self):
        if not self.qualifies_for_discounts:
            return 0

        if self.age_now_or_at_con and self.age_now_or_at_con < 13 and not self.age_group_conf['discount']:
            return .5
        return self.age_group_conf['discount']

    @property
    def age_group_conf(self):
        return get_age_conf_from_birthday(self.birthdate, c.NOW_OR_AT_CON)

    @property
    def total_cost(self):
        if not self.is_valid:
            return 0

        if self.active_receipt:
            return (self.active_receipt.item_total - self.active_receipt.discount_total) / 100
        return self.default_cost or self.calc_default_cost()

    @property
    def total_cost_if_valid(self):
        if self.active_receipt:
            return (self.active_receipt.item_total - self.active_receipt.discount_total) / 100
        return self.default_cost or self.calc_default_cost()

    @property
    def amount_unpaid_if_valid(self):
        if self.paid == c.PAID_BY_GROUP:
            personal_cost = max(0, self.total_cost_if_valid - self.badge_cost)
        else:
            personal_cost = self.total_cost_if_valid
        return max(0, ((personal_cost * 100) - self.amount_paid) / 100)

    @property
    def total_donation(self):
        return self.total_cost - self.badge_cost

    def calculate_shipping_fee_cost(self):
        # For plugins to override with custom shipping fee logic
        # Also so we can display the potential shipping fee cost to attendees
        return c.MERCH_SHIPPING_FEE

    @property
    def has_at_con_payments(self):
        return self.active_receipt.has_at_con_payments if self.active_receipt else False

    @property
    def amount_extra_unpaid(self):
        return self.total_cost - self.badge_cost

    @property
    def amount_pending(self):
        return self.active_receipt.pending_total if self.active_receipt else 0

    @property
    def is_paid(self):
        return self.active_receipt and self.active_receipt.current_amount_owed == 0

    @hybrid_property
    def amount_paid(self):
        return self.active_receipt.payment_total if self.active_receipt else 0

    @amount_paid.expression
    def amount_paid(cls):
        from uber.models import ModelReceipt

        return select(ModelReceipt.payment_total_sql).outerjoin(ModelReceipt.receipt_txns).where(
            and_(ModelReceipt.owner_id == cls.id,
                 ModelReceipt.owner_model == "Attendee",
                 ModelReceipt.closed == None)).label('amount_paid')  # noqa: E711

    @hybrid_property
    def amount_refunded(self):
        return self.active_receipt.refund_total if self.active_receipt else 0

    @amount_refunded.expression
    def amount_refunded(cls):
        from uber.models import ModelReceipt

        return select(ModelReceipt.refund_total_sql).outerjoin(ModelReceipt.receipt_txns).where(
            and_(ModelReceipt.owner_id == cls.id,
                 ModelReceipt.owner_model == "Attendee")).label('amount_refunded')

    @property
    def amount_unpaid(self):
        if self.paid == c.PAID_BY_GROUP and not self.active_receipt:
            personal_cost = max(0, self.total_cost - self.badge_cost)
        else:
            personal_cost = self.total_cost
        return max(0, ((personal_cost * 100) - self.amount_paid) / 100)

    @property
    def paid_for_badge(self):
        return self.paid == c.HAS_PAID or \
                self.paid == c.PAID_BY_GROUP and self.group and self.group.amount_paid or \
                self.in_promo_code_group and self.promo_code.cost

    @property
    def has_been_refunded(self):
        return self.paid == c.REFUNDED or \
                self.group and self.group.amount_refunded or \
                self.in_promo_code_group and self.promo_code.group.buyer.paid == c.REFUNDED

    @hybrid_property
    def is_unpaid(self):
        return self.paid == c.NOT_PAID

    @is_unpaid.expression
    def is_unpaid(cls):
        return cls.paid == c.NOT_PAID

    @hybrid_property
    def is_unassigned(self):
        return not self.first_name

    @is_unassigned.expression
    def is_unassigned(cls):
        return cls.first_name == ''

    @property
    def unassigned_group_reg(self):
        return self.group_id and self.is_unassigned

    @property
    def valid_placeholder(self):
        return self.placeholder and self.first_name and self.last_name

    @hybrid_property
    def is_valid(self):
        return self.badge_status not in [c.PENDING_STATUS, c.INVALID_STATUS,
                                         c.IMPORTED_STATUS, c.INVALID_GROUP_STATUS, c.REFUNDED_STATUS]

    @is_valid.expression
    def is_valid(cls):
        return not_(cls.badge_status.in_([c.PENDING_STATUS, c.INVALID_STATUS,
                                          c.IMPORTED_STATUS, c.INVALID_GROUP_STATUS, c.REFUNDED_STATUS]))

    @hybrid_property
    def has_or_will_have_badge(self):
        return self.is_valid and self.badge_status not in [c.NOT_ATTENDING, c.UNAPPROVED_DEALER_STATUS]

    @has_or_will_have_badge.expression
    def has_or_will_have_badge(cls):
        return and_(cls.is_valid,
                    not_(cls.badge_status.in_([c.NOT_ATTENDING, c.UNAPPROVED_DEALER_STATUS])
                         ))

    @hybrid_property
    def has_badge(self):
        return self.has_or_will_have_badge and self.badge_status not in [c.WAITLIST_REFUND_STATUS, c.DEFERRED_STATUS]

    @has_badge.expression
    def has_badge(cls):
        return and_(cls.has_or_will_have_badge,
                    not_(cls.badge_status.in_([c.WAITLIST_REFUND_STATUS, c.DEFERRED_STATUS])))

    @property
    def volunteering_badge_or_ribbon(self):
        return self.badge_type in [c.STAFF_BADGE, c.CONTRACTOR_BADGE] or c.VOLUNTEER_RIBBON in self.ribbon_ints

    @property
    def staffing_or_will_be(self):
        # This is for use in our model checks -- it includes attendees who are going to be marked staffing
        return self.staffing or self.volunteering_badge_or_ribbon

    @hybrid_property
    def is_dealer(self):
        return c.DEALER_RIBBON in self.ribbon_ints or self.badge_type == c.PSEUDO_DEALER_BADGE or (
            self.group and self.group.is_dealer and self.paid == c.PAID_BY_GROUP)

    @is_dealer.expression
    def is_dealer(cls):
        return or_(
            cls.ribbon.like('%{}%'.format(c.DEALER_RIBBON)),
            and_(
                cls.paid == c.PAID_BY_GROUP,
                exists().select_from(Group).where(
                    and_(cls.group_id == Group.id,
                         Group.is_dealer == True))))  # noqa: E712

    @property
    def is_checklist_admin(self):
        return any(m.is_checklist_admin for m in self.dept_memberships)

    @property
    def is_dept_head(self):
        return any(m.is_dept_head for m in self.dept_memberships)

    @property
    def is_presold_oneday(self):
        """
        Returns a boolean indicating whether this is a c.FRIDAY/c.SATURDAY/etc
        badge; see the presell_one_days config option for a full explanation.
        """
        return self.badge_type_label in c.DAYS_OF_WEEK

    @property
    def watchlist_warning(self):
        """
        Events have different ways of handling people on the attendee watchlist,
        so this property allows you to easily override the message shown to staffers
        without having to override the entire cannot_check_in_reason function.
        """
        regdesk_info_append = " [{}]".format(self.regdesk_info) if self.regdesk_info else ""
        return "MUST TALK TO MANAGER before picking up badge{}".format(regdesk_info_append)

    @property
    def locked_by_waitlist(self):
        return self.badge_status == c.WAITLIST_REFUND_STATUS and self.waitlist_refund

    @property
    def cannot_check_in_reason(self):
        """
        Returns None if we are ready for checkin, otherwise a short error
        message why we can't check them in.
        """

        if self.badge_status == c.WATCHED_STATUS:
            if self.banned or not self.regdesk_info:
                return self.watchlist_warning
            return self.regdesk_info or "Badge status is {}".format(self.badge_status_label)

        if self.locked_by_waitlist:
            return "Badge is pending an offer to someone on the waitlist"

        if self.badge_status not in [c.COMPLETED_STATUS, c.NEW_STATUS, c.WAITLIST_REFUND_STATUS]:
            return "Badge status is {}".format(self.badge_status_label)

        if self.group and self.paid == c.PAID_BY_GROUP and self.group.is_dealer \
                and self.group.status not in c.DEALER_ACCEPTED_STATUSES:
            return "Unapproved dealer"

        if self.group and self.paid == c.PAID_BY_GROUP and self.group.amount_unpaid:
            return "Unpaid group"

        if self.placeholder:
            return "Placeholder badge"

        if self.is_unassigned:
            return "Badge not assigned"

        if self.is_presold_oneday:
            if self.badge_type_label != localized_now().strftime('%A'):
                return "Wrong day"
        
        if self.active_escalation_tickets:
            return "Must be cleared for check-in by manager"

        message = uber.utils.check(self)
        return message

    @property
    def cannot_abandon_badge_reason(self):
        return self.cannot_abandon_badge_check()

    def cannot_abandon_badge_check(self, including_last_adult=True):
        from uber.custom_tags import email_only

        if self.checked_in:
            return "This badge has already been picked up."
        if self.badge_type in [c.STAFF_BADGE, c.CONTRACTOR_BADGE]:
            return f"Please contact {email_only(c.STAFF_EMAIL)} to cancel or defer your badge."
        if self.badge_type in c.BADGE_TYPE_PRICES and (c.AFTER_PREREG_TAKEDOWN or c.AFTER_EPOCH):
            return f"Please contact {email_only(c.REGDESK_EMAIL)} to cancel your badge."

        reason = ""
        if c.ATTENDEE_ACCOUNTS_ENABLED and self.managers and including_last_adult:
            account = self.managers[0]
            other_adult_badges = [a for a in account.valid_adults if a.id != self.id]
            if account.badges_needing_adults and not other_adult_badges:
                reason = f"You cannot cancel the last adult badge on an account with an attendee under {c.ACCOMPANYING_ADULT_AGE}."

        if not reason:
            if self.paid == c.NEED_NOT_PAY and not self.promo_code and self.age_group_conf['discount'] < 999:
                reason = "You cannot abandon a comped badge."
            elif self.is_group_leader and self.group.is_valid:
                reason = f"As a leader of a group, you cannot {'abandon' if not self.group.cost else 'refund'} your badge."
            elif self.amount_paid or self.amount_pending:
                reason = self.cannot_self_service_refund_reason
                if reason and ("Refunds will open" in reason or "Refunds are no longer" in reason):
                    return reason
                
        if reason:
            return reason + " Please {} contact us at {}{}.".format(
                "transfer your badge instead or" if self.is_transferable else "",
                email_only(c.REGDESK_EMAIL),
                " to cancel your badge")

        if self.art_show_application and self.art_show_application.is_valid:
            return f"Please contact {email_only(c.ART_SHOW_EMAIL)} to cancel your art show application first."
        if self.art_agent_apps and any(app.is_valid for app in self.art_agent_apps):
            return "Please ask the artist you're agenting for to {} first.".format(
                "assign a new agent" if c.ONE_AGENT_PER_APP else "unassign you as an agent."
            )
        if self.lottery_application and self.lottery_application.status in self.dq_lottery_statuses:
            if self.lottery_application.status in [c.COMPLETE, c.NEEDS_CONFIRMATION] \
                    or self.lottery_application.entry_type == c.GROUP_ENTRY:
                return "Please withdraw from the hotel lottery first."
            elif self.lottery_application.valid_group_members:
                return f"Please transfer your hotel lottery {c.HOTEL_LOTTERY_GROUP_TERM.lower()} to another group member, \
                    then withdraw from the lottery."
            else:
                return f"You cannot cancel your badge after being awarded a room or suite in the hotel lottery. \
                    Please contact us at {email_only(c.HOTEL_LOTTERY_EMAIL)} to cancel your room."

    @property
    def cannot_self_service_refund_reason(self):
        from uber.custom_tags import datetime_local_filter

        if not c.REFUND_CUTOFF and not c.BADGE_WAITLIST_OPEN:
            return "We do not offer refunds."
        if self.has_at_con_payments:
            return "We cannot automatically refund at-the-door payments."
        if c.AFTER_REFUND_CUTOFF and not c.BADGE_WAITLIST_OPEN:
            return "Refunds are no longer available."
        if c.BEFORE_REFUND_START and not c.BADGE_WAITLIST_OPEN:
            return f"Refunds will open at {datetime_local_filter(c.REFUND_START)}."
        if not self.active_receipt:
            return "We cannot automatically refund your payments."
        elif self.active_receipt.manual_payments or self.active_receipt.payments_on_hold:
            return "We cannot automatically refund some of your payments."

    @property
    def can_defer_badge(self):
        return self.cannot_abandon_badge_reason and not self.checked_in \
               and self.badge_type not in [c.STAFF_BADGE, c.CONTRACTOR_BADGE] \
               and not self.group and not self.in_promo_code_group \
               and self.badge_status == c.COMPLETED_STATUS and not self.amount_unpaid \
               and c.SELF_SERVICE_DEFERRALS_OPEN

    @property
    def cannot_delete_badge_reason(self):
        if self.paid == c.HAS_PAID:
            return "Cannot delete a paid badge."
        if self.has_personalized_badge and c.AFTER_PRINTED_BADGE_DEADLINE:
            from uber.models import Session
            with Session() as session:
                admin = session.current_admin_account()
                if not admin.is_super_admin:
                    return "Custom badges have already been ordered so you cannot delete this badge."

    @property
    def needs_pii_consent(self):
        return self.is_new or self.placeholder or self.orig_value_of('placeholder') is True or not self.first_name

    @property
    def has_extras(self):
        return self.amount_extra or self.extra_donation or self.badge_type in c.BADGE_TYPE_PRICES

    @property
    def shirt_size_marked(self):
        if c.STAFF_SHIRT_OPTS == c.SHIRT_OPTS:
            return self.shirt not in [c.NO_SHIRT, c.SIZE_UNKNOWN] or (
                not self.gets_staff_shirt and not self.num_event_shirts_owed)
        else:
            return (not self.num_event_shirts_owed or self.shirt not in [c.NO_SHIRT, c.SIZE_UNKNOWN]) and (
                    not self.gets_staff_shirt or self.staff_shirt not in [c.NO_SHIRT, c.SIZE_UNKNOWN])

    @property
    def shirt_info_marked(self):
        if self.gets_staff_shirt:
            return (self.num_event_shirts != -1 or not c.STAFF_EVENT_SHIRT_OPTS) and self.shirt_size_marked
        elif self.volunteer_event_shirt_eligible:
            return self.shirt_size_marked
        return True

    @property
    def is_group_leader(self):
        return self.group and self.id == self.group.leader_id or self.promo_code_groups

    @property
    def in_promo_code_group(self):
        return self.promo_code and self.promo_code.group

    @property
    def unassigned_name(self):
        if self.group_id and self.is_unassigned:
            return '[Unassigned {self.badge}]'.format(self=self)

    @hybrid_property
    def full_name(self):
        return self.unassigned_name or '{self.first_name} {self.last_name}'.format(self=self)

    @full_name.expression
    def full_name(cls):
        return case(
            (or_(cls.first_name == None, cls.first_name == ''), 'zzz'),  # noqa: E711
            else_=func.lower(cls.first_name + ' ' + cls.last_name))

    @property
    def purchaser_id(self):
        if self.managers:
            return self.managers[0].id
        if c.ATTENDEE_ACCOUNTS_ENABLED:
            log.info(f"Tried to find a purchaser ID for {self.id}, but there is no account ID available. Attendee ID used as fallback.")
        return self.id

    @hybrid_property
    def primary_account_email(self):
        if self.managers:
            return self.managers[0].email
        return ''

    @primary_account_email.expression
    def primary_account_email(cls):
        aliased_account = aliased(AttendeeAccount)
        return select(aliased_account.email
                      ).where(aliased_account.id == attendee_attendee_account.c.attendee_account_id
                              ).where(attendee_attendee_account.c.attendee_id == cls.id).limit(1).label('primary_account_email')

    @hybrid_property
    def group_name(self):
        if self.group:
            return self.group.name
        return ''

    @group_name.expression
    def group_name(cls):
        aliased_group = aliased(Group)
        return select(aliased_group.name).where(aliased_group.id == cls.group_id).label('group_name')

    @group_name.setter
    def group_name(self, value):
        if self.group:
            self.group.name = value

    @property
    def group_leader_account(self):
        if self.group and self.group.leader and self.group.leader.managers:
            return self.group.leader.managers[0]

    @hybrid_property
    def promo_code_group_name(self):
        if self.promo_code and self.promo_code.group:
            return self.promo_code.group.name
        elif self.promo_code_groups:
            return self.promo_code_groups[0].name
        return ''

    @promo_code_group_name.expression
    def promo_code_group_name(cls):
        from uber.models.promo_code import PromoCode, PromoCodeGroup
        aliased_pc = aliased(PromoCode)
        aliased_pcgroup = aliased(PromoCodeGroup)
        return case(
            (cls.promo_code != None,  # noqa: E711
             select(aliased_pcgroup.name).where(aliased_pcgroup.id == aliased_pc.group_id)
             .where(aliased_pc.id == cls.promo_code_id).label('promo_code_group_name')),
            (cls.promo_code_groups != None,  # noqa: E711
             select(aliased_pcgroup.name).where(aliased_pcgroup.buyer_id == cls.id)
             .label('promo_code_group_name'))
        )

    @hybrid_property
    def last_first(self):
        return self.unassigned_name or '{self.last_name}, {self.first_name}'.format(self=self)

    @last_first.expression
    def last_first(cls):
        return case(
            (or_(cls.first_name == None, cls.first_name == ''), 'zzz'),  # noqa: E711
            else_=func.lower(cls.last_name + ', ' + cls.first_name))

    @hybrid_property
    def normalized_email(self):
        return normalize_email_legacy(self.email)

    @normalized_email.expression
    def normalized_email(cls):
        return func.replace(func.lower(func.trim(cls.email)), '.', '')

    @property
    def gets_emails(self):
        return self.badge_status in [c.NEW_STATUS, c.COMPLETED_STATUS] and (
                                    not self.is_dealer or self.group and
                                    self.group.status not in [c.DECLINED, c.CANCELLED])

    @property
    def watchlist_guess(self):
        try:
            from uber.models import Session
            with Session() as session:
                watchentries = session.guess_attendee_watchentry(self)
                return [w.to_dict() for w in watchentries]
        except Exception as ex:
            log.warning('Error guessing watchlist entry: {}', ex)
            return None

    @property
    def banned(self):
        if self.watch_list:
            return listify(self.watch_list)

        if self.is_new or self.badge_status not in [c.COMPLETED_STATUS, c.UNAPPROVED_DEALER_STATUS]:
            return listify(self.watchlist_guess)

    @property
    def badge(self):
        if self.paid == c.NOT_PAID:
            badge = 'Unpaid ' + self.badge_type_label
        elif self.badge_num:
            badge = '{} #{}'.format(self.badge_type_label, self.badge_num)
        else:
            badge = self.badge_type_label

        if self.ribbon:
            badge += ' ({})'.format(", ".join(self.ribbon_labels))

        return badge

    @property
    def dq_lottery_statuses(self):
        lottery_statuses = [c.COMPLETE, c.NEEDS_CONFIRMATION, c.PROCESSED, c.AWARDED, c.SECURED]
        if self.lottery_application:
            if self.lottery_application.current_lottery_closed:
                lottery_statuses = [c.AWARDED, c.SECURED]
        return lottery_statuses

    @property
    def reg_page_possibilites(self):
        can_do = ['update your information']
        if c.BADGE_TYPE_PRICES:
            can_do.append('upgrade your registration level')
        if len(c.PREREG_DONATION_OPTS) > 1:
            can_do.append('preorder merch')
        if c.COLLECT_EXTRA_DONATION:
            can_do.append('donate extra money')
        if c.ATTENDEE_BADGE_AVAILABLE:
            can_do.append('add additional registrations')
        return can_do

    @property
    def is_inherently_transferable(self):
        return self.badge_status == c.COMPLETED_STATUS \
            and not self.cannot_transfer_reason \
            and not self.checked_in \
            and (self.paid in [c.HAS_PAID, c.PAID_BY_GROUP] or self.in_promo_code_group) \
            and not self.overridden_price \
            and (not self.art_show_application or not self.art_show_application.is_valid) \
            and (not self.marketplace_application or not self.marketplace_application.is_valid) \
            and (not self.art_agent_apps or not any(app.is_valid for app in self.art_agent_apps)) \
            and not self.live_released_rooms

    @property
    def transferable_actions(self):
        from uber.custom_tags import email_only
        can_do = []

        can_do.extend(dict.fromkeys(action for _, action in self.hotel_transfer_blockers if action))
        if any(ra.changes_locked for ra in self.shared_hotel_rooms):
            can_do.append(f"contact {email_only(c.HOTEL_LOTTERY_EMAIL)} to be removed from your hotel room")
        elif self.shared_hotel_rooms:
            can_do.append("leave your hotel room")
        if self.art_show_application and self.art_show_application.is_valid:
            can_do.append(f"contact {email_only(c.ART_SHOW_EMAIL)} to cancel your art show application")
        if self.marketplace_application and self.marketplace_application.is_valid:
            can_do.append("cancel your artist marketplace application")
        if self.art_agent_apps and any(app.is_valid for app in self.art_agent_apps):
            can_do.append("ask the artist you're agenting for to {} first.".format(
                "assign a new agent" if c.ONE_AGENT_PER_APP else "unassign you as an agent"
            ))
        if self.badge_status == c.WAITLIST_REFUND_STATUS:
            can_do.append("cancel your refund request")

        return can_do

    @property
    def is_transferable(self):
        return self.transferable != c.CANNOT_TRANSFER and (self.is_inherently_transferable or self.transferable == c.CAN_TRANSFER)

    @property
    def hotel_transfer_blockers(self):
        """(reason, action) for each hotel tie the attendee must clear before
        transferring; action is None when they cannot clear it themselves."""
        blockers = []
        app = self.lottery_application
        # An awarded entry only blocks through the live rooms its attendee still leads.
        if app and app.status in self.dq_lottery_statuses and app.status not in [c.AWARDED, c.SECURED]:
            blockers.append((
                f"they have a {app.status_label.lower()} hotel lottery application",
                "withdraw your hotel lottery entry" if app.status in [c.COMPLETE, c.NEEDS_CONFIRMATION] else None))
        for ra in self.active_room_assignments:
            # A pending lottery award is secret, and its entry already blocks until withdrawn.
            if ra.parent_assignment_id or not ra.is_released:
                continue
            if ra.staff_managed:
                action = "ask your department to release your staff crash space"
            elif ra.changes_locked:
                hotel = ra.inventory.hotel.name if ra.inventory and ra.inventory.hotel else "your hotel"
                action = f"contact {hotel} to cancel your hotel room"
            elif ra.leader_change_blocked:
                action = "cancel your hotel room"
            else:
                action = "make a roommate the room leader or cancel your hotel room"
            blockers.append(("they are the leader of a hotel room", action))
        return blockers

    @property
    def shared_hotel_rooms(self):
        """Live rooms this attendee sleeps in but did not book."""
        return [ra for ra in self.live_released_rooms if ra.attendee_id != self.id]

    @property
    def hotel_transfer_losses(self):
        """What a transfer takes away that the attendee was not made to give up first."""
        losses = [f"Your place in {ra.attendee.full_name}'s hotel room. They keep the room."
                  for ra in self.shared_hotel_rooms if ra.attendee]
        app = self.lottery_application
        if app and app.status in [c.COMPLETE, c.NEEDS_CONFIRMATION, c.PROCESSED]:
            if app.room_group_name and app.group_members:
                losses.append(f"Your hotel lottery entry and your {c.HOTEL_LOTTERY_GROUP_TERM.lower()}, "
                              f"which is disbanded.")
            else:
                losses.append("Your hotel lottery entry.")
        return losses

    @property
    def transfer_needs_action(self):
        """The attendee can make this badge transferable themselves."""
        return bool(self.transferable_actions) and not self.permanent_transfer_blocks

    @property
    def transfer_action_links(self):
        """(label, url) for the hotel pages where transferable_actions are carried out."""
        links = []
        app = self.lottery_application
        if app and app.status in self.dq_lottery_statuses and app.status not in [c.AWARDED, c.SECURED]:
            links.append(("Go to Hotel Lottery", f"../hotel_lottery/index?attendee_id={self.id}"))
        if self.live_released_rooms:
            links.append(("Go to Hotel Rooms", f"../hotel_lottery/rooms?attendee_id={self.id}"))
        return links

    @property
    def transfer_action_notes(self):
        """Who else is affected by carrying out transferable_actions."""
        notes = []
        app = self.lottery_application
        group = c.HOTEL_LOTTERY_GROUP_TERM.lower()
        if app and app.status in self.dq_lottery_statuses and app.status not in [c.AWARDED, c.SECURED] \
                and app.room_group_name and app.group_members:
            notes.append(f"You lead a {group}. Withdrawing your entry disbands it and removes its members from "
                         f"the lottery. To keep their entry, make another member the {group} leader first.")
        for ra in self.live_released_rooms:
            others = [a.full_name for a in ra.occupants if a.id != self.id]
            if ra.attendee_id == self.id and others:
                notes.append(f"Cancelling your hotel room cancels it for everyone staying in it "
                             f"({readable_join(others)}).")
        return notes

    @property
    def permanent_transfer_blocks(self):
        reasons = []
        if self.admin_account:
            reasons.append("they have an admin account")
        if self.badge_type not in c.TRANSFERABLE_BADGE_TYPES:
            reasons.append("their badge type ({}) is not transferable".format(self.badge_type_label))
        if self.dept_memberships_with_inherent_role:
            reasons.append("they are a department head, checklist admin, \
                           or point of contact for the following departments: {}".format(
                               readable_join(self.get_labels_for_memberships('dept_memberships_with_role'))))
        if self.waitlist_signup:
            reasons.append("their badge was bought from the badge waitlist")
        return reasons

    @property
    def cannot_transfer_reason(self):
        # Admins cannot override transferability if the attendee matches any of these conditions
        return self.permanent_transfer_blocks + list(dict.fromkeys(r for r, _ in self.hotel_transfer_blockers))

    @property
    def cannot_reassign_reason(self):
        # Permission boundary: a badge's admin account stays with the login that holds it.
        if self.admin_account and self.managers:
            return "This badge has an admin account, so it cannot be reassigned. Contact DevOps to move it."
        return ""

    @presave_adjustment
    def force_no_transfer(self):
        if self.admin_account or self.badge_type not in c.TRANSFERABLE_BADGE_TYPES or \
                self.dept_memberships_with_inherent_role or self.waitlist_signup:
            self.transferable = c.CANNOT_TRANSFER

    # TODO: delete this after Super MAGFest 2018
    @property
    def gets_swadge(self):
        return (self.amount_extra or 0) >= c.SUPPORTER_LEVEL

    @property
    def paid_for_a_shirt(self):
        return (self.amount_extra or 0) >= c.SHIRT_LEVEL
    
    @property
    def num_potential_free_event_shirts(self):
        """
        If someone is staff-shirt-eligible, we use the number of event shirts they have selected (if any).
        Volunteers also get a free event shirt. Staff get an event shirt if staff shirts are turned off for the event.
        Returns: Integer representing the number of free event shirts this attendee should get.
        """
        return max(0, self.num_event_shirts) if self.gets_staff_shirt else bool(
            self.volunteer_event_shirt_eligible or (self.badge_type == c.STAFF_BADGE and c.STAFF_GET_EVENT_SHIRTS))

    @property
    def num_free_event_shirts(self):
        if self.shirt_opt_out in [c.EVENT_OPT_OUT, c.ALL_OPT_OUT]:
            return 0
        return self.num_potential_free_event_shirts

    @property
    def volunteer_event_shirt_eligible(self):
        return bool(c.VOLUNTEER_RIBBON in self.ribbon_ints and c.HOURS_FOR_SHIRT)

    @property
    def volunteer_event_shirt_earned(self):
        return self.volunteer_event_shirt_eligible and (not self.takes_shifts or self.worked_hours >= c.HOURS_FOR_SHIRT)

    @property
    def num_event_shirts_owed(self):
        return sum([
            int(self.paid_for_a_shirt),
            self.num_free_event_shirts
        ])
    
    @property
    def could_get_staff_shirt(self):
        return bool(self.badge_type == c.STAFF_BADGE and c.SHIRTS_PER_STAFFER > 0)

    @property
    def gets_staff_shirt(self):
        if self.shirt_opt_out in [c.STAFF_OPT_OUT, c.ALL_OPT_OUT]:
            return False
        return self.could_get_staff_shirt

    @property
    def num_staff_shirts_owed(self):
        return 0 if not self.gets_staff_shirt else (c.SHIRTS_PER_STAFFER - self.num_free_event_shirts)

    @property
    def gets_any_kind_of_shirt(self):
        return self.gets_staff_shirt or self.num_event_shirts_owed > 0
    
    @property
    def shirt_opt_out_opts(self):
        opt_list = []
        for key, val in c.SHIRT_OPT_OUT_OPTS:
            if key == c.STAFF_OPT_OUT and not self.could_get_staff_shirt:
                continue
            elif key == c.EVENT_OPT_OUT and self.num_potential_free_event_shirts == 0:
                continue
            elif key == c.ALL_OPT_OUT and (not self.could_get_staff_shirt or not c.STAFF_EVENT_SHIRT_OPTS):
                continue
            else:
                if key == c.OPT_IN:
                    val = f"I would like {'a staff' if self.could_get_staff_shirt else 'an event'} shirt for this year!"
                opt_list.append((key, val))
        return opt_list

    @property
    def has_personalized_badge(self):
        return self.badge_type in c.PREASSIGNED_BADGE_TYPES

    @property
    def donation_swag(self):
        from uber.custom_tags import format_currency

        donation_items = []
        highest_tier_listed = False

        for amount in reversed(self.held_donation_tiers):
            desc = c.DONATION_TIERS[amount]
            if not highest_tier_listed:
                if c.MERCH_TAX:
                    tax = c.get_amount_extra_tax(self.amount_extra)
                    donation_items.append(f'{format_currency(self.amount_extra + tax)} {c.DONATION_TIERS[self.amount_extra]} \
                                          (Includes {format_currency(self.amount_extra)} base price + {format_currency(tax)} Sales Tax)')
                else:
                    donation_items.append(f"${amount} {desc}")
                highest_tier_listed = True
            else:
                donation_items.append(f"{desc} (Included)")

        extra_donations = ['Extra donation of ${}'.format(self.extra_donation)] if self.extra_donation else []
        return donation_items + extra_donations

    @property
    def held_donation_tiers(self):
        """Return the price of every merch tier this attendee receives, lowest first.

        Tiers nest, so an attendee receives every tier priced at or below their amount_extra. A tier listed in
        c.STANDALONE_DONATION_TIERS is the exception; only its own buyers receive it, and it grants no other tier.
        """
        amount_extra = self.amount_extra or 0
        if amount_extra in c.STANDALONE_DONATION_TIERS:
            return [amount_extra]
        return [amount for amount in sorted(c.DONATION_TIERS)
                if amount != 0 and amount <= amount_extra and amount not in c.STANDALONE_DONATION_TIERS]

    @property
    def donation_tier(self):
        for amount, desc in sorted(c.DONATION_TIERS.items()):
            if self.amount_extra <= amount:
                return amount
        return 0

    @property
    def donation_tier_label(self):
        return c.DONATION_TIERS[self.donation_tier]

    @property
    def merch_items(self):
        """
        Here is the business logic surrounding shirts:
        - People who kick in enough to get a shirt get an event shirt.
        - People with staff badges get a configurable number of staff shirts.
        - Volunteers who meet the requirements get a complimentary event shirt
            (NOT a staff shirt).

        If the c.SEPARATE_STAFF_SWAG setting is true, then this excludes staff
        merch; see the staff_merch property.

        This property returns a list containing strings and sub-lists of each
        donation tier with multiple sub-items, e.g.
            [
                'tshirt',
                'Supporter Pack',
                [
                    'Swag Bag',
                    'Badge Holder'
                ],
                'Season Pass Certificate'
            ]
        """
        merch = []
        for amount in self.held_donation_tiers:
            merch.append(c.DONATION_TIERS[amount])
            items = c.DONATION_TIER_ITEMS.get(amount, [])
            if len(items) == 1:
                merch[-1] = items[0]
            elif len(items) > 1:
                merch.append(items)

        if self.num_event_shirts_owed == 1 and not self.paid_for_a_shirt:
            merch.append('A T-shirt')
        elif self.num_event_shirts_owed > 1:
            merch.append('A 2nd T-Shirt')

        if merch and self.volunteer_event_shirt_eligible and not self.volunteer_event_shirt_earned:
            merch[-1] += (
                ' (this volunteer must work at least {} hours or they will be reported for picking up their shirt)'
                .format(c.HOURS_FOR_SHIRT))

        if not c.SEPARATE_STAFF_MERCH:
            merch.extend(self.staff_merch_items)

        if self.extra_merch:
            merch.append(self.extra_merch)

        return merch

    @property
    def merch(self):
        """
        Textual version of merch_items, excluding the expanded donation tier
        item lists.  This is useful for displaying a high-level description,
        e.g. saying that someone gets a 'Supporter Pack' without listing each
        individual item in the pack.
        """
        return readable_join([item for item in self.merch_items if isinstance(item, str)]) if self.merch_items else 'N/A'

    @property
    def staff_merch_items(self):
        """Used by the merch and staff_merch properties for staff swag."""
        merch = []
        num_staff_shirts_owed = self.num_staff_shirts_owed
        if num_staff_shirts_owed > 0:
            staff_shirts = '{} Staff Shirt{}'.format(num_staff_shirts_owed, 's' if num_staff_shirts_owed > 1 else '')
            if self.shirt_size_marked:
                try:
                    if c.STAFF_SHIRT_OPTS != c.SHIRT_OPTS:
                        staff_shirts += ' [{}]'.format(c.STAFF_SHIRTS[self.staff_shirt])
                    else:
                        staff_shirts += ' [{}]'.format(c.SHIRTS[self.shirt])
                except KeyError:
                    staff_shirts += ' [{}]'.format("Size unknown")
            merch.append(staff_shirts)
        elif self.could_get_staff_shirt and self.shirt_opt_out in [c.STAFF_OPT_OUT, c.ALL_OPT_OUT]:
            merch.append("NO Staff Shirt")

        if self.staffing:
            merch.append('Staffer Info Packet')

        return merch

    @property
    def staff_merch(self):
        """Used if c.SEPARATE_STAFF_MERCH is true to return the staff swag."""
        return readable_join(self.staff_merch_items) if self.staff_merch_items else 'N/A'

    @property
    def accoutrements(self):
        stuff = [] if not self.ribbon else ['a ' + s + ' ribbon' for s in self.ribbon_labels]

        if c.WRISTBANDS_ENABLED:
            stuff.append('a {} wristband'.format(c.WRISTBAND_COLORS[self.age_group]))
        if self.regdesk_info:
            stuff.append(self.regdesk_info)
        return (' with ' if stuff else '') + readable_join(stuff)

    @property
    def check_in_notes(self):
        notes = []
        if self.age_group_conf['consent_form']:
            notes.append("Before checking this attendee in, please collect a signed parental consent form, \
                         which must be notarized if the guardian is not there. If the guardian is there, and \
                         they have not already completed one, have them sign one in front of you.")

        if self.accoutrements:
            notes.append(f"Please check this attendee in {self.accoutrements}.")

        return Markup("<br/><br/>".join(notes))
    
    @property
    def active_escalation_tickets(self):
        return [ticket for ticket in self.escalation_tickets if ticket.resolved == None]

    @property
    def signnow_config(self):
        return {
            'template_id': c.SIGNNOW_VOLUNTEER_TEMPLATE_ID,
            'folder_id': c.SIGNNOW_VOLUNTEER_FOLDER_ID,
            'doc_title': f"MFF {c.EVENT_YEAR} Volunteer Agreement - {self.full_name}",
            'redirect_link': f'/preregistration/confirm?id={self.id}'
        }

    @property
    def signnow_email_invite(self):
        from uber.custom_tags import email_only

        return {
            "to": [
                {"email": self.email, "printed_name": f"{self.first_name} {self.last_name}",
                 "role": "Gopher", "order": 1}
            ],
            "from": email_only(c.VOLUNTEER_EMAIL),
            "cc": [],
            "subject": f"ACTION REQUIRED: {c.EVENT_NAME} Volunteer Agreement",
            "message": (f"Please click the button below to review and sign the {c.EVENT_NAME} volunteer agreement. "
                        "You MUST sign this in order to work as a volunteer."),
            "redirect_uri": (c.REDIRECT_URL_BASE or c.URL_BASE) + self.signnow_config['redirect_link']
        }

    @property
    def signnow_texts_list(self):
        """
        Returns a list of JSON representing uneditable texts fields to use for this group's document in SignNow.
        """
        page_number = 4
        textFont = 'Arial'
        textLineHeight = 12
        textSize = 10

        texts_config = [(self.badge_num, 122, 570), (self.id, 200, 748)]

        texts = []

        for field, x, y in texts_config:
            texts.append({
                "page_number": page_number,
                "data":        field,
                "x":           x,
                "y":           y,
                "font":        textFont,
                "line_height": textLineHeight,
                "size":        6 if field == self.id else textSize,
            })

        return texts

    @property
    def signnow_document_signed(self):
        return bool(self.volunteer_onboarding_doc and self.volunteer_onboarding_doc.signed)

    @property
    def multiply_assigned(self):
        return len(self.dept_memberships) > 1

    @property
    def takes_shifts(self):
        return bool(self.staffing and self.badge_type != c.CONTRACTOR_BADGE)
    
    @property
    def shift_signups_start(self):
        return c.SHIFTS_CREATED if self.badge_type == c.STAFF_BADGE else c.VOLUNTEER_SIGNUPS_START
    
    @property
    def shift_signups_available(self):
        return localized_now() > self.shift_signups_start

    @property
    def awaiting_dept_assignment(self):
        """Return True if this event requires a department for the checklist and shifts, and the attendee has no
        assigned department.

        Also True for attendees who are not volunteering, which keeps them off the staffing pages. Pair it with
        staffing when only volunteers should match.
        """
        return c.SHIFTS_CREATED != c.VOLUNTEER_SIGNUPS_START and not self.assigned_depts

    @property
    def handles_cash(self):
        return bool(self.staffing and any(d.handles_cash for d in self.assigned_depts))

    @property
    def shift_minutes(self):
        all_minutes = set()
        for shift in self.shifts:
            all_minutes.update(shift.job.minutes)
        return all_minutes

    @cached_property
    def shift_minute_map(self):
        all_minutes = {}
        for shift in self.shifts:
            for minute in shift.job.minutes:
                all_minutes[minute] = shift.job
        return all_minutes

    @cached_property
    def available_job_filters(self):
        from uber.models.department import Job

        job_filters = [Job.is_unfilled]

        member_dept_ids = set(d.department_id for d in self.dept_memberships)
        member_filter = Job.department_id.in_(member_dept_ids) if member_dept_ids else None

        requested_filter = Job.visibility > Job._ONLY_MEMBERS

        if member_filter is not None:
            job_filters += [or_(member_filter, requested_filter)]
        else:
            job_filters += [requested_filter]
        return job_filters

    @cached_property
    def available_jobs(self):
        assert self.session, (
            '{}.available_jobs property may only be accessed for '
            'objects attached to a session'.format(self.__class__.__name__))

        if not self.staffing or (not c.AT_THE_CON and not self.dept_memberships and not self.dept_membership_requests):
            return []

        from uber.models.department import Job
        jobs = self.session.query(Job).filter(*self.available_job_filters).options(
            subqueryload(Job.shifts),
            subqueryload(Job.department),
            subqueryload(Job.required_roles)
        ).order_by(Job.start_time, Job.department_id).all()

        return [job for job in jobs if self.has_required_roles(job)]

    @cached_property
    def possible(self):
        assert self.session, (
            '{}.possible property may only be accessed for '
            'objects attached to a session'.format(self.__class__.__name__))

        return [
            job for job in self.available_jobs
            if job.duration and job.no_overlap(self) and job.working_limit_ok(self)]

    @property
    def possible_opts(self):
        return [
            (job.id, '({}) [{}] {}'.format(
                hour_day_format(job.start_time),
                job.department_name,
                job.name))
            for job in self.possible if localized_now() < job.start_time]

    @property
    def possible_and_current(self):
        jobs = [s.job for s in self.shifts]
        for job in jobs:
            job.taken = True
        jobs.extend(self.possible)
        return sorted(jobs, key=lambda j: j.start_time)

    # ========================================================================
    # TODO: Refactor all this stuff regarding assigned_depts and
    #       requested_depts. Maybe a @suffix_property with a setter for the
    #       *_ids fields? The hardcoded *_labels props are also not great.
    #       There's a bigger feature here that I haven't wrapped my head
    #       around yet. A generic way to lazily set relations using ids.
    # ========================================================================

    @classproperty
    def _extra_apply_attrs(cls):
        return set(['assigned_depts_ids']).union(cls._extra_apply_attrs_restricted)

    @classproperty
    def _extra_apply_attrs_restricted(cls):
        return set(['requested_depts_ids'])

    @classproperty
    def searchable_fields(cls):
        fields = [col.name for col in cls.__table__.columns if isinstance(col.type, (String, AutoString))]
        return fields

    @classproperty
    def searchable_bools(cls):
        fields = [col.name for col in cls.__table__.columns if isinstance(col.type, Boolean)]
        fields.remove('requested_accessibility_services')
        fields.extend(['confirmed', 'checked_in'])
        return fields

    @classproperty
    def searchable_choices(cls):
        return [col.name for col in cls.__table__.columns if isinstance(col.type, Choice)]

    @classproperty
    def checkin_bools(self):
        return ['got_merch'] if c.MERCH_AT_CHECKIN else []

    @classproperty
    def skip_placeholder_fields(self):
        return ['birthdate', 'age_group', 'ec_name', 'ec_phone', 'address1', 'city',
                'region', 'region_us', 'region_canada', 'zip_code', 'country', 'onsite_contact',
                'badge_printed_name', 'cellphone', 'confirm_email', 'legal_name']

    @property
    def assigned_depts_labels(self):
        return [d.name for d in self.assigned_depts]

    @property
    def requested_depts_labels(self):
        return [d.name for d in self.requested_depts]

    def get_labels_for_memberships(self, prop_name):
        # Takes a string for one of the 'depts_memberships' properties on the Attendee model
        # (e.g., dept_memberships_where_can_admin_checklist) and returns a list of department names
        return [membership.department.name for membership in getattr(self, prop_name, [])]

    @property
    def assigned_depts_ids(self):
        _, ids = self._get_relation_ids('assigned_depts')
        return [str(d.id) for d in self.assigned_depts] if ids is None else ids

    @assigned_depts_ids.setter
    def assigned_depts_ids(self, value):
        values = set(s for s in listify(value) if s)
        for membership in list(self.dept_memberships):
            if membership.department_id not in values:
                # Manually remove dept_memberships to ensure the associated
                # rows in the dept_membership_dept_role table are deleted.
                self.dept_memberships.remove(membership)
        from uber.models.department import Department
        if set(value) != set(self.assigned_depts_ids):
            self._set_relation_ids('assigned_depts', Department, list(values))

    @property
    def requestable_public_depts(self):
        return [(v[0], v[1]) for v in c.PUBLIC_DEPARTMENT_OPTS_WITH_DESC if v[0] not in self.assigned_depts_ids]

    @property
    def requested_depts_ids(self):
        return [d.department_id or 'All' for d in self.dept_membership_requests]

    @requested_depts_ids.setter
    def requested_depts_ids(self, value):
        from uber.models.department import DeptMembershipRequest
        values = set(
            None if s in ('None', 'All') else s
            for s in listify(value) if s != '')

        for membership in list(self.dept_membership_requests):
            if membership.department_id not in values:
                self.dept_membership_requests.remove(membership)
        department_ids = set(str(d.department_id) for d in self.dept_membership_requests)
        for department_id in values:
            if str(department_id) not in department_ids:
                self.dept_membership_requests.append(
                    DeptMembershipRequest(department_id=department_id, attendee_id=self.id))

    @property
    def worked_shifts(self):
        return [s for s in self.shifts if s.worked == c.SHIFT_WORKED]

    @property
    def weighted_hours(self):
        weighted_hours = sum(s.job.weighted_hours for s in self.shifts)
        return weighted_hours + (self.nonshift_minutes or 0) / 60

    @property
    def unweighted_hours(self):
        unweighted_hours = sum(s.job.real_duration for s in self.shifts) / 60
        return unweighted_hours + (self.nonshift_minutes or 0) / 60

    def weighted_hours_in(self, department_id):
        if not department_id:
            return self.weighted_hours
        return sum(s.job.weighted_hours for s in self.shifts if s.job.department_id == department_id)

    def unweighted_hours_in(self, department_id):
        if not department_id:
            return self.unweighted_hours
        return sum(s.job.real_duration / 60 for s in self.shifts if s.job.department_id == department_id)

    @property
    def worked_hours(self):
        weighted_hours = sum(s.job.weighted_hours for s in self.worked_shifts)
        return weighted_hours + (self.nonshift_minutes or 0) / 60

    @property
    def unweighted_worked_hours(self):
        unweighted_hours = sum(s.job.real_duration / 60 for s in self.worked_shifts)
        return unweighted_hours + (self.nonshift_minutes or 0) / 60

    def worked_hours_in(self, department_id):
        if not department_id:
            return self.worked_hours
        return sum(s.job.weighted_hours for s in self.worked_shifts if s.job.department_id == department_id)

    def unweighted_worked_hours_in(self, department_id):
        if not department_id:
            return self.unweighted_worked_hours
        return sum(s.job.real_duration / 60 for s in self.worked_shifts if s.job.department_id == department_id)

    def dept_membership_for(self, department_id):
        if not department_id:
            return None
        for m in self.dept_memberships:
            if m.department_id == department_id:
                return m
        return None

    def requested(self, department_id):
        if not department_id or department_id == 'All':
            department_id = None
        return any(m.department_id == department_id for m in self.dept_membership_requests)

    def assigned_to(self, department_id):
        if not department_id:
            return False
        return any(m.department_id == department_id for m in self.dept_memberships)

    def can_admin_dept_for(self, department):
        return (self.admin_account and self.admin_account.full_dept_admin) \
            or self.has_inherent_role_in(department)

    def can_dept_head_for(self, department_id):
        return (self.admin_account and self.admin_account.full_dept_admin) \
            or self.is_dept_head_of(department_id)

    def can_admin_shifts_for(self, department_id):
        if not department_id:
            return False
        return self.admin_account and self.admin_account.full_shifts_admin \
            or any(m.department_id == department_id for m in self.dept_memberships_with_inherent_role)

    @property
    def can_admin_checklist(self):
        return (self.admin_account and self.admin_account.full_dept_checklist_admin) \
            or bool(self.dept_memberships_where_can_admin_checklist)

    def can_admin_checklist_for(self, department_id):
        if not department_id:
            return False
        return (self.admin_account and self.admin_account.full_dept_checklist_admin) \
            or any(m.department_id == department_id for m in self.dept_memberships_where_can_admin_checklist)

    def is_checklist_admin_of(self, department_id):
        if not department_id:
            return False
        return any(m.department_id == department_id and m.is_checklist_admin for m in self.dept_memberships)

    def is_dept_head_of(self, department_id):
        if not department_id:
            return False
        return any(m.department_id == department_id and m.is_dept_head for m in self.dept_memberships)

    def is_poc_of(self, department_id):
        if not department_id:
            return False
        return any(m.department_id == department_id and m.is_poc for m in self.dept_memberships)

    def checklist_item_for_slug(self, slug):
        for item in self.dept_checklist_items:
            if item.slug == slug:
                return item
        return None

    def completed_every_checklist_for(self, slug):
        return all(d.checklist_item_for_slug(slug) for d in self.checklist_depts)

    @property
    def gets_any_checklist(self):
        return bool(self.dept_memberships_as_checklist_admin)

    def has_role(self, role):
        return any(r.id == role.id for r in self.dept_roles)

    def has_inherent_role_in(self, department_id):
        if not department_id:
            return False
        return any(m.department_id == department_id for m in self.dept_memberships_with_inherent_role)

    def has_role_in(self, department_id):
        if not department_id:
            return False
        return any(m.department_id == department_id for m in self.dept_memberships_with_role)

    def roles_in(self, department_id):
        if not department_id:
            return []

        for membership in self.dept_memberships_with_role:
            if membership.department_id == department_id:
                return membership.dept_roles
        return []

    def has_required_roles(self, job):
        if not job.required_roles:
            return True
        required_role_ids = set(r.id for r in job.required_roles)
        role_ids = set(r.id for r in self.dept_roles)
        if job.all_roles_required:
            return required_role_ids.issubset(role_ids)
        else:
            for role_id in required_role_ids:
                if role_id in role_ids:
                    return True

    @property
    def has_role_somewhere(self):
        """
        Returns True if at least one of the following is true for at least
        one department:
            - is a department head
            - is a point of contact
            - is a checklist admin
            - has a dept role
        """
        return bool(self.dept_memberships_with_role)

    @property
    def depts_where_can_admin(self):
        if self.admin_account and self.admin_account.full_dept_admin:
            from uber.models.department import Department
            return self.session.query(Department).options(
                selectinload(Department.dept_roles), selectinload(Department.job_templates)
            ).order_by(Department.name).all()
        return self.depts_with_inherent_role

    def has_shifts_in(self, department):
        return department in self.depts_where_working

    @property
    def food_restrictions_filled_out(self):
        return self.food_restrictions if c.HOURS_FOR_FOOD else True

    @property
    def past_years_json(self):
        return json.loads(self.past_years or '[]')

    @property
    def all_years(self):
        """
        Work history for all past years, plus this year's work history,
        as a json formatted string.
        """
        return json.dumps(self.all_years_json)

    @property
    def all_years_json(self):
        """
        Work history for all past years, plus this year's work history.
        """
        return self.past_years_json + [{
            'year': '{} {}'.format(c.EVENT_NAME, c.EVENT_YEAR),
            'admin_notes': self.admin_notes,
            'worked_hours': self.worked_hours,
            'unworked_hours': self.weighted_hours - self.worked_hours,
            'nonshift_hours': self.nonshift_minutes / 60,
            'shifts': [{
                'worked': shift.worked_label,
                'rating': shift.rating_label,
                'comment': shift.comment,
                'job': {
                    'location': shift.job.department_name,
                    'name': shift.job.name,
                    'weight': shift.job.weight,
                    'when': (
                            time_day_local(shift.job.start_time) + ' - ' +
                            time_day_local(shift.job.start_time + timedelta(minutes=shift.job.duration))
                        ).replace('<nobr>', '').replace('</nobr>', ''),
                    'total_hours': shift.job.duration / 60 * shift.job.weight,
                }
            } for shift in self.shifts]
        }]

    @property
    def must_contact(self):
        dept_chairs = []
        for dept in self.depts_where_working:
            poc_names = ' / '.join(sorted(poc.full_name for poc in dept.pocs))
            dept_chairs.append('({}) {}'.format(dept.name, poc_names))
        return safe_string('<br/>'.join(sorted(dept_chairs)))

    def append_admin_note(self, note):
        if self.admin_notes:
            self.admin_notes = '{}\n\n{}'.format(self.admin_notes, note)
        else:
            self.admin_notes = note

    def restore_crash_space_eligibility(self):
        """Give a staffer crash space back after they leave the lottery.

        Withdrawal paths run for public lottery entrants too. hotel.eligible_attendees
        trusts hotel_eligible alone, so setting it on a non-staff badge sends
        that attendee to Tuber's crash space form.
        """
        if self.badge_type == c.STAFF_BADGE:
            self.hotel_eligible = True

    @presave_adjustment
    def staffer_hotel_eligibility(self):
        if self.badge_type == c.STAFF_BADGE and (self.is_new or self.orig_value_of('badge_type') != c.STAFF_BADGE):
            self.hotel_eligible = True

    @property
    def shift_prereqs_complete(self):
        if not c.PRE_CON:
            return not self.placeholder and (
                not c.VOLUNTEER_AGREEMENT_ENABLED or self.agreed_to_volunteer_agreement) and (
                not c.EMERGENCY_PROCEDURES_ENABLED or self.reviewed_emergency_procedures) \
                and self.shift_signups_available

        return not self.placeholder and self.food_restrictions_filled_out and self.shirt_info_marked and (
            not c.VOLUNTEER_AGREEMENT_ENABLED or self.agreed_to_volunteer_agreement) and (
            not c.EMERGENCY_PROCEDURES_ENABLED or self.reviewed_emergency_procedures) and (
            not c.CASH_HANDLING_URL or not self.handles_cash or self.reviewed_cash_handling) \
            and self.shift_signups_available

    @property
    def shift_compliance_violations(self):
        """List of NightShiftRequirement rows this staffer is failing.

        Driven by the per-date rules configured on the Staff Rooming admin
        page. Empty list means compliant (or no room assignment / no rules).
        """
        from uber.shift_compliance import compliance_violations
        return compliance_violations(self)

    @property
    def is_shift_compliant(self):
        return not self.shift_compliance_violations

    @property
    def hotel_lottery_ineligible_reason(self):
        if not self.is_valid:
            return "This badge is invalid and cannot enter the hotel lottery."
        elif self.badge_status == c.WAITLIST_REFUND_STATUS:
            return "Please cancel you refund request to enter the hotel lottery."
        elif self.badge_status in [c.REFUNDED_STATUS, c.NOT_ATTENDING, c.DEFERRED_STATUS]:
            return f'You cannot enter the hotel lottery with a badge status of "{self.badge_status_label}".'
        else:
            return "Please finish registering to enter the hotel lottery."


    @hybrid_property
    def can_hold_hotel_room(self):
        """Whether this badge can be put in a hotel room. Placeholder badges
        can: staff assign rooms to guests and panelists before they register."""
        return (self.is_valid and not self.is_unassigned
                and self.badge_status not in [c.WAITLIST_REFUND_STATUS, c.NOT_ATTENDING,
                                              c.DEFERRED_STATUS, c.WATCHED_STATUS])

    @can_hold_hotel_room.expression
    def can_hold_hotel_room(cls):
        # Must match the Python property above: the room pickers and the solver
        # pool query through this expression.
        return and_(cls.is_valid == True, cls.is_unassigned == False,  # noqa: E712
                    not_(cls.badge_status.in_([c.WAITLIST_REFUND_STATUS, c.NOT_ATTENDING,
                                               c.DEFERRED_STATUS, c.WATCHED_STATUS])))

    @hybrid_property
    def hotel_lottery_eligible(self):
        return self.can_hold_hotel_room and not self.placeholder

    @hotel_lottery_eligible.expression
    def hotel_lottery_eligible(cls):
        return and_(cls.can_hold_hotel_room, cls.placeholder == False)  # noqa: E712

    @property
    def staff_hotel_lottery_eligible(self):
        """The single gate on entering the staff lottery: every entry path,
        room-group ownership, and staff pricing reads this."""
        return self.badge_type == c.STAFF_BADGE and self.staff_lottery_eligible and self.hotel_lottery_eligible

    @property
    def hotel_room_kind(self):
        """Which kind of provided room this attendee actually holds:
        '' (none), 'lottery', 'shared', 'other', or 'mixed'.

        A staffer may take a room through the lottery or through the shared
        room signup, but not both, so the eligibility page needs to show which
        one happened rather than just yes or no.
        """
        kinds = {kind for kind, ra in self.hotel_rooms_by_kind}
        if not kinds:
            return ''
        if len(kinds) > 1:
            return 'mixed'
        return kinds.pop()

    @property
    def hotel_rooms_by_kind(self):
        """(kind, RoomAssignment) for each live room behind hotel_room_kind."""
        rooms = {}
        for ra in self.active_room_assignments:
            if ra.lottery_run_id or ra.assignment_reason == c.LOTTERY_AWARD:
                rooms[ra.id] = ('lottery', ra)
            elif ra.assignment_reason in (c.STAFF_CRASH_SPACE, c.PARTITION_GRANT):
                rooms[ra.id] = ('shared', ra)
            else:
                rooms[ra.id] = ('other', ra)
        # Crash space roommates other than the booker.
        for ra in self.occupied_rooms:
            if ra.is_live and ra.shift_requirements_apply:
                rooms[ra.id] = ('shared', ra)
        return list(rooms.values())

    @property
    def active_room_assignments(self):
        """RoomAssignments this attendee booked that still hold inventory
        (not cancelled / expired / removed). The list every "does this
        person have a room?" check should use."""
        return [ra for ra in (self.room_assignments or []) if ra.is_live]

    @property
    def released_room_assignments(self):
        """RoomAssignments that have been released to the attendee, i.e.
        they aren't temporary assignments from a lottery run."""
        return [ra for ra in (self.room_assignments or []) if ra.is_released]

    @property
    def live_released_rooms(self):
        """Live rooms this attendee booked or sleeps in, each listed once."""
        rooms = {ra.id: ra for ra in self.released_room_assignments + self.released_occupied_rooms if ra.is_live}
        return list(rooms.values())

    @property
    def hotel_room_sources(self):
        """Sorted source_category of every live released room this attendee booked or sleeps in."""
        return sorted({ra.source_category for ra in self.live_released_rooms})

    @property
    def released_occupied_rooms(self):
        """occupied_rooms minus rows from a not-yet-awarded lottery run."""
        return [ra for ra in (self.occupied_rooms or []) if ra.is_released]

    @property
    def hotel_status(self):
        """Compact summary of this attendee's live rooms for inline admin
        display, e.g. "2 rooms: 1 secured, 1 awaiting card". Empty string
        when they hold no live rooms."""
        live = self.active_room_assignments
        if not live:
            return ''
        secured = sum(1 for ra in live if ra.status == c.SECURED)
        needs_card = sum(1 for ra in live if ra.needs_card)
        other = len(live) - secured - needs_card
        parts = []
        if secured:
            parts.append(f'{secured} secured')
        if needs_card:
            parts.append(f'{needs_card} awaiting card')
        if other:
            parts.append(f'{other} assigned')
        noun = 'room' if len(live) == 1 else 'rooms'
        return f'{len(live)} {noun}: ' + ', '.join(parts)

    @property
    def legal_first_name(self):
        """
        Hotel exports need split legal names, but we don't collect split
        legal names, so we're going to have to guess.

        Returns one of the following:
            The first part of the legal name, if the legal name ends with
                the last name
            The first part of the legal name before a space, if the legal
                name has multiple parts
            The legal name itself, if the legal name is one word -- this is
                because attendees are more likely to use a different first
                name than their legal name, so might just enter,
                e.g. "Victoria" for their legal name
            The first name, if there is no legal name
        """
        if self.legal_name:
            legal_name = re.sub(r'\s+', ' ', self.legal_name.strip())
            last_name = re.sub(r'\s+', ' ', self.last_name.strip())
            low_legal_name = legal_name.lower()
            low_last_name = last_name.lower()
            if low_legal_name.endswith(low_last_name):
                # Catches 95% of the cases.
                return legal_name[:-len(last_name)].strip()
            else:
                norm_legal_name = re.sub(r'[,\.]', '', low_legal_name)
                norm_last_name = re.sub(r'[,\.]', '', low_last_name)
                # Before iterating through all the suffixes, check to make
                # sure the last name is even part of the legal name.
                start_index = norm_legal_name.rfind(norm_last_name)
                if start_index >= 0:
                    actual_suffix_index = start_index + len(norm_last_name)
                    actual_suffix = norm_legal_name[actual_suffix_index:].strip()

                    for suffix in normalized_name_suffixes:
                        actual_suffix = re.sub(suffix, '', actual_suffix).strip()

                        if not actual_suffix:
                            index = low_legal_name.rfind(low_last_name)
                            if index >= 0:
                                return legal_name[:index].strip()
                            # Should never get here, but if we do, we should
                            # stop iterating because none of the remaining
                            # suffixes will match.
                            break

                if ' ' in legal_name:
                    return legal_name.split(' ', 1)[0]
                return legal_name

        return self.first_name

    @property
    def legal_last_name(self):
        """
        Hotel exports need split legal names, but we don't collect split
        legal names, so we're going to have to guess.

        Returns one of the following:
            The second part of the legal name, if the legal name starts
                with the legal first name
            The second part of the legal name after a space, if the
                legal name has multiple parts
            The last name, if there is no legal name or if the legal name
                is just one word
        """
        legal_name = re.sub(r'\s+', ' ', self.legal_name.strip())
        if legal_name and ' ' in legal_name:
            legal_first_name = re.sub(r'\s+', ' ', self.legal_first_name.strip())

            if legal_name.lower().startswith(legal_first_name.lower()):
                return legal_name[len(legal_first_name):].strip()
            elif ' ' in legal_name:
                return legal_name.split(' ', 1)[1]
        return self.last_name

    @property
    def effective_hotel_first_name(self):
        """The name to register on hotel reservations.

        Prefers the attendee's explicit `hotel_first_name` (the hotel
        legal-name override they entered through the lottery flow);
        otherwise falls back to the parsed `legal_first_name` (which
        itself falls back to `first_name`).
        """
        return self.hotel_first_name or self.legal_first_name

    @property
    def effective_hotel_last_name(self):
        """Last-name companion to `effective_hotel_first_name`."""
        return self.hotel_last_name or self.legal_last_name

    # =========================
    # attractions
    # =========================

    @property
    def attraction_features(self):
        return list({e.feature for e in self.attraction_events})

    @property
    def attractions(self):
        return list({e.feature.attraction for e in self.attraction_events})
    
    @property
    def name_and_badge_info(self):
        return f'{self.badge_or_masked_name} ({self.badge})'

    @property
    def badge_or_masked_name(self):
        return self.badge_printed_name or self.masked_name
    
    @property
    def logged_in_name(self):
        return self.full_name

    @property
    def masked_name(self):
        return self.first_name + ' ' + (self.last_name[0] if self.last_name else '?') + '.'

    @property
    def masked_email(self):
        name, _, domain = self.email.partition('@')
        sub_domain, _, tld = domain.rpartition('.')
        return '{}@{}.{}'.format(mask_string(name), mask_string(sub_domain), tld)

    @property
    def masked_cellphone(self):
        cellphone = RE_NONDIGIT.sub(' ', self.cellphone).strip()
        digits = cellphone.replace(' ', '')
        return '*' * (len(cellphone) - 4) + digits[-4:]

    @property
    def masked_notification_pref(self):
        if self.notification_pref == self._NOTIFICATION_EMAIL:
            return self.masked_email
        elif self.notification_pref == self._NOTIFICATION_TEXT:
            return self.masked_cellphone or self.masked_email
        return ''

    def is_signed_up_for_attraction(self, attraction):
        return attraction in self.attractions

    def is_signed_up_for_attraction_feature(self, feature):
        return feature in self.attraction_features

    # =========================
    # guests
    # =========================

    @property
    def guest_group(self):
        """
        The Guest Group to which this attendee belongs (either as a
        guest or a +1 comp), or None.
        """
        return self.group and self.group.guest


# Many to many association table to tie Attendees to Attendee Accounts
attendee_attendee_account = Table(
    'attendee_attendee_account',
    MagModel.metadata,
    Column('attendee_id', Uuid(as_uuid=False), ForeignKey('attendee.id')),
    Column('attendee_account_id', Uuid(as_uuid=False), ForeignKey('attendee_account.id')),
    UniqueConstraint('attendee_id', 'attendee_account_id'),
    Index('ix_attendee_attendee_account_attendee_id', 'attendee_id'),
    Index('ix_attendee_attendee_account_attendee_account_id', 'attendee_account_id'),
)


class AttendeeAccount(MagModel, table=True):
    public_id: str | None = Field(sa_type=Uuid(as_uuid=False), default_factory=lambda: str(uuid4()), nullable=True)
    owner_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee.id', ondelete='SET NULL', nullable=True)
    owner: 'Attendee' = Relationship(sa_relationship=relationship('Attendee', foreign_keys='AttendeeAccount.owner_id',
                                                                   lazy='select', post_update=True))
    email: str = ''
    sso_id: str = ''
    hashed: str = Field(default='', private=True)
    imported: bool = False
    unused_years: int = 0
    last_signed_in: str | None = Field(sa_type=DateTime(timezone=True), nullable=True, default=None)

    password_reset: 'PasswordReset' = Relationship(
        back_populates="attendee_account",
        sa_relationship_kwargs={'lazy': 'select', 'cascade': 'all,delete-orphan', 'passive_deletes': True})
    attendees: list['Attendee'] = Relationship(
        back_populates="managers",
        sa_relationship_kwargs={
            'order_by': 'Attendee.registered', 
            'secondary': 'attendee_attendee_account'})
    panel_applications: list['PanelApplication'] = Relationship(back_populates="attendee_account")
    indie_studios: list['IndieStudio'] = Relationship(back_populates="attendee_account")
    mits_teams: list['MITSTeam'] = Relationship(back_populates="attendee_account")
    waitlist_signups: list['BadgeWaitlistSignup'] = Relationship(
        back_populates="attendee_account",
        sa_relationship_kwargs={'order_by': '(BadgeWaitlistSignup.waitlist_type, BadgeWaitlistSignup.waitlist_position, BadgeWaitlistSignup.signup_order)'})

    email_model_name: ClassVar = 'account'

    @presave_adjustment
    def strip_email(self):
        self.email = self.email.strip()

    @presave_adjustment
    def normalize_email(self):
        self.email = normalize_email(self.email).lower()

    @hybrid_property
    def normalized_email(self):
        return normalize_email_legacy(self.email)

    @normalized_email.expression
    def normalized_email(cls):
        return func.replace(func.lower(func.trim(cls.email)), '.', '')

    @property
    def is_sso_account(self):
        if c.SSO_EMAIL_DOMAINS:
            local, domain = normalize_email(self.email, split_address=True)
            return domain in c.SSO_EMAIL_DOMAINS
        elif c.OIDC_ENABLED:
            return True
        
    @property
    def sso_claimed(self):
        return self.sso_id != ''
    
    @property
    def has_applications(self):
        return self.panel_applications or self.indie_studios or self.mits_teams
    
    @property
    def default_group_email(self):
        return self.email
    
    @property
    def admin_account_id(self):
        for attendee in self.valid_attendees:
            if attendee.admin_account:
                return attendee.admin_account.id
            
    @property
    def backup_owner(self):
        # Used if the owner set on this account is an invalid badge
        if not self.valid_attendees:
            return self.owner
        
        valid_badges = self.valid_adults or self.valid_attendees

        for attendee in valid_badges:
            if attendee.email == self.email:
                return attendee
        
        return valid_badges[0]

    @property
    def has_dealer(self):
        return any([a.is_dealer for a in self.valid_attendees])

    def get_potential_room_group_members(self, staff=False):
        return [a for a in self.attendees if a.hotel_lottery_eligible and (
            not a.lottery_application or a.lottery_application.status in [c.PARTIAL, c.WITHDRAWN]) and (
                a.staff_hotel_lottery_eligible if staff else True)]

    def get_room_group_owners(self, staff=False):
        return [a for a in self.attendees if a.lottery_application and a.lottery_application.room_group_name and (
            True if staff else not a.lottery_application.is_staff_entry
        )]

    def set_account_owner(self, attendee=None):
        if not attendee and self.owner and self.owner.is_valid:
            return
        
        attendee = attendee or self.backup_owner

        if not attendee and self.pending_attendees:
            adult_pending = [a for a in self.pending_attendees if a.birthdate and a.age_now_or_at_con >= 17]
            for pending in adult_pending:
                if pending.email == self.email:
                    attendee = pending

            if not attendee:
                attendee = adult_pending[0] if adult_pending else self.pending_attendees[0]
            
            if not attendee:
                return
        
        self.owner = attendee

    @property
    def hotel_eligible_attendees(self):
        return [attendee for attendee in self.attendees if attendee.hotel_lottery_eligible]
    
    @property
    def hotel_eligible_staff(self):
        # Since this is used to display whether the staff lottery is open, we need to include placeholder badges
        return [a for a in self.valid_attendees if a.badge_type == c.STAFF_BADGE and not a.is_unassigned and 
                a.badge_status not in [c.REFUNDED_STATUS, c.NOT_ATTENDING, c.DEFERRED_STATUS, c.WATCHED_STATUS]]

    @property
    def valid_attendees(self):
        return [attendee for attendee in self.attendees if attendee.is_valid]
    
    @property
    def valid_adults(self):
        return [attendee for attendee in self.valid_attendees if attendee.birthdate and attendee.age_now_or_at_con >= 17]

    @property
    def badges_needing_adults(self):
        return [a for a in self.valid_attendees if a.birthdate and a.age_now_or_at_con < c.ACCOMPANYING_ADULT_AGE]

    @property
    def valid_single_badges(self):
        return [attendee for attendee in self.valid_attendees if (not attendee.group or not attendee.group.is_valid
                                                                  ) and attendee.paid != c.PENDING]

    @property
    def valid_badges_by_group(self):
        group_attendees = [attendee for attendee in self.valid_attendees if attendee.group and attendee.group.is_valid]
        if group_attendees:
            return groupify(group_attendees, 'group')
        return {}

    @property
    def cancellable_badges(self):
        return [attendee for attendee in self.attendees if attendee.is_valid and 
                not attendee.cannot_abandon_badge_check(including_last_adult=False)]

    @property
    def imported_attendees(self):
        return [attendee for attendee in self.attendees if attendee.badge_status == c.IMPORTED_STATUS]

    @property
    def imported_single_badges(self):
        return [attendee for attendee in self.imported_attendees if not attendee.group]

    @property
    def imported_group_badges(self):
        return [attendee for attendee in self.imported_attendees if attendee.group]
    
    @property
    def imported_group_leaders(self):
        return [attendee for attendee in self.imported_attendees
                if attendee.group and attendee.id == attendee.group.leader_id]

    @property
    def pending_attendees(self):
        return [attendee for attendee in self.attendees if attendee.badge_status == c.PENDING_STATUS]

    @property
    def at_door_pending_attendees(self):
        return sorted([attendee for attendee in self.attendees if
                       attendee.badge_status == c.NEW_STATUS and attendee.paid == c.PENDING],
                       key=lambda a: a.first_name)

    @property
    def placeholder_badges(self):
        return [attendee for attendee in self.attendees if attendee.placeholder and attendee.is_valid]

    @property
    def volunteering_attendees(self):
        return [attendee for attendee in self.attendees if attendee.has_badge
                and attendee.staffing and attendee.badge_type != c.CONTRACTOR_BADGE]

    @property
    def invalid_attendees(self):
        return [attendee for attendee in self.attendees if not attendee.is_valid and
                attendee.badge_status != c.PENDING_STATUS]

    @property
    def refunded_deferred_attendees(self):
        return [attendee for attendee in self.attendees
                if attendee.badge_status in [c.REFUNDED_STATUS, c.DEFERRED_STATUS]
                and not attendee.current_attendee]

    def used_waitlist_signups(self, badge_type):
        used_count = 0
        for signup in self.waitlist_signups:
            if signup.waitlist_type == badge_type:
                if not signup.attendee_id and signup.status == c.PENDING:
                    used_count += 1
                elif signup.attendee and signup.attendee.has_badge:
                    used_count += 1
        return used_count

    @property
    def has_waitlist_signups_available(self):
        for badge_type in c.WAITLIST_BADGE_TYPES:
            if badge_type not in c.BADGE_WAITLIST_LIMITS:
                return True
            elif self.available_badge_waitlist_signups(badge_type) > 0:
                return True
        return False

    def available_badge_waitlist_signups(self, badge_type):
        return c.BADGE_WAITLIST_LIMITS[badge_type] - self.used_waitlist_signups(badge_type)

    @property
    def pending_waitlist_signups(self):
        return [signup for signup in self.waitlist_signups if signup.attendee_id == None 
                and signup.offered_badge == None and signup.status == c.PENDING]
    
    @property
    def offered_waitlist_signups(self):
        return [signup for signup in self.waitlist_signups if signup.offered_badge != None and 
                (signup.attendee is None or signup.attendee.badge_status == c.PENDING_STATUS)
                and signup.status == c.PENDING]

    @property
    def pending_waitlist_signups_positions(self):
        signups = self.pending_waitlist_signups
        positions_by_id = BadgeWaitlistSignup.current_positions(self.session, signups)

        positions_by_signup = {}
        for signup in signups:
            positions_by_signup[signup] = positions_by_id.get(signup.id)
        return positions_by_signup


# Index normalized_email for basic search performance gains
Index('ix_attendee_account_normalized_email', func.replace(func.lower(func.trim(AttendeeAccount.email)), '.', ''))
Index('ix_attendee_account_sso_id', AttendeeAccount.sso_id)


class BadgePickupGroup(MagModel, table=True):
    public_id: str | None = Field(sa_type=Uuid(as_uuid=False), default_factory=lambda: str(uuid4()), nullable=True)
    account_id: str = ''

    attendees: list['Attendee'] = Relationship(
        back_populates="badge_pickup_group",
        sa_relationship_kwargs={'lazy': 'selectin', 'order_by': 'Attendee.full_name'})

    def build_from_account(self, account):
        for attendee in account.attendees:
            if attendee.has_badge and not attendee.checked_in:
                self.attendees.append(attendee)

    def finalize_cart(self, session):
        pending_free_badges = [attendee for attendee in self.attendees if 
                               attendee.badge_status == c.PENDING_STATUS and not attendee.total_cost_if_valid]

        if not all([attendee for attendee in self.attendees if (attendee.is_valid and attendee.is_paid) or 
                    attendee in pending_free_badges]):
            return
        
        for attendee in pending_free_badges:
            attendee.badge_status = c.COMPLETED_STATUS
            if attendee.paid == c.PENDING:
                attendee.paid = c.NEED_NOT_PAY
            if not c.AT_THE_CON:
                attendee.badge_pickup_group_id = None
            session.add(attendee)
    
    @property
    def check_in_notes(self):
        check_in_notes = {}
        for attendee in self.attendees:
            if attendee.check_in_notes:
                check_in_notes[attendee.full_name] = attendee.check_in_notes
        return check_in_notes

    @property
    def pending_paid_attendees(self):
        return [attendee for attendee in self.attendees if attendee.paid == c.PENDING and
                not attendee.checked_in and not attendee.cannot_check_in_reason]

    @property
    def checked_in_attendees(self):
        return [attendee for attendee in self.attendees if attendee.checked_in]

    @property
    def check_inable_attendees(self):
        return [attendee for attendee in self.attendees if not attendee.checked_in and not attendee.cannot_check_in_reason]
    
    @property
    def valid_attendees(self):
        return [a for a in self.attendees if a.is_valid]

    @property
    def under_18_badges(self):
        return [attendee for attendee in self.check_inable_attendees if attendee.age_now_or_at_con < 18]


class FoodRestrictions(MagModel, table=True):
    attendee_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee.id', ondelete='CASCADE', unique=True)
    attendee: 'Attendee' = Relationship(back_populates="food_restrictions", sa_relationship_kwargs={'lazy': 'joined'})

    standard: str = Field(sa_type=MultiChoice(c.FOOD_RESTRICTION_OPTS), default='')
    sandwich_pref: str = Field(sa_type=MultiChoice(c.SANDWICH_OPTS), default='')
    freeform: str = ''

    def __getattr__(self, name):
        try:
            return super(FoodRestrictions, self).__getattr__(name)
        except AttributeError:
            restriction = getattr(c, name.upper())
            if restriction not in c.FOOD_RESTRICTIONS:
                return MagModel.__getattr__(self, name)
            elif c.VEGAN in self.standard_ints:
                return True
            else:
                return restriction in self.standard_ints
