from datetime import datetime, timedelta

import cherrypy
import logging
from pytz import UTC
from sqlalchemy import Sequence, Uuid, String, DateTime
from sqlalchemy.dialects.postgresql.json import JSONB
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.schema import ForeignKey, Table, UniqueConstraint, Index
from sqlalchemy.types import Boolean, Date, Integer
from typing import ClassVar

from uber.config import c, threadlocal
from uber.decorators import presave_adjustment, classproperty
from uber.models.types import (default_relationship as relationship, utcnow,
                               DefaultColumn as Column, DefaultField as Field, DefaultRelationship as Relationship)
from uber.models import MagModel
from uber.utils import listify

log = logging.getLogger(__name__)

__all__ = ['AccessGroup', 'AdminAccount', 'EscalationTicket', 'PasswordReset', 'WatchList', 'WorkstationAssignment']


# Many to many association table to tie Access Groups with Admin Accounts
admin_access_group = Table(
    'admin_access_group',
    MagModel.metadata,
    Column('admin_account_id', Uuid(as_uuid=False), ForeignKey('admin_account.id')),
    Column('access_group_id', Uuid(as_uuid=False), ForeignKey('access_group.id')),
    UniqueConstraint('admin_account_id', 'access_group_id'),
    Index('ix_admin_access_group_admin_account_id', 'admin_account_id'),
    Index('ix_admin_access_group_access_group_id', 'access_group_id'),
)


class AdminAccount(MagModel, table=True):
    attendee_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee.id', ondelete='CASCADE', unique=True)
    attendee: 'Attendee' = Relationship(back_populates="admin_account", sa_relationship_kwargs={'lazy': 'joined'})

    hashed: str = Field(sa_type=String, private=True)
    sso_id: str = Field(default='', index=True)
    last_signed_in: str | None = Field(sa_type=DateTime(timezone=True), nullable=True, default=None)

    access_groups: list['AccessGroup'] = Relationship(
        back_populates='admin_accounts',
        sa_relationship_kwargs={'lazy': 'selectin', 'secondary': 'admin_access_group'})
    password_reset: "PasswordReset" = Relationship(
        back_populates='admin_account', sa_relationship_kwargs={'lazy': 'select', 'cascade': 'all,delete-orphan', 'passive_deletes': True})
    api_tokens: list['ApiToken'] = Relationship(back_populates="admin_account",
                                                sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})
    active_api_tokens: list['ApiToken'] = Relationship(sa_relationship=relationship(
        'ApiToken', lazy='select',
        primaryjoin='and_('
                    'AdminAccount.id == ApiToken.admin_account_id, '
                    'ApiToken.revoked_time == None)',
        overlaps="admin_account,api_tokens"))
    api_jobs: list['ApiJob'] = Relationship(
        back_populates="admin_account")
    
    attractions: list['Attraction'] = Relationship(
        back_populates="owner", sa_relationship_kwargs={'order_by': 'Attraction.name'})
    judge: 'IndieJudge' = Relationship(back_populates="admin_account")
    print_requests: list['PrintJob'] = Relationship(
        back_populates="admin_account")

    email_model_name: ClassVar = 'account'

    # Per-partition lottery permissions. Granted by hotel-lottery admins to
    # partition-owning departments (Marketplace, Belvedere, Panels, ADA, etc.).
    # See uber/models/hotel.py:PartitionOwner.
    partition_grants: list['PartitionOwner'] = Relationship(
        back_populates="admin_account",
        sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})

    # When True, this account can see attendees' legal names within the
    # partitions it owns (a PartitionOwner grant on that partition is still
    # required); it has no effect outside those partitions. Global lottery
    # admins see legal names everywhere regardless of this flag.
    view_guest_legal_names: bool = False

    def __repr__(self):
        return f"<AdminAccount full_name='{self.attendee.full_name}'>"
    
    @property
    def email(self):
        return self.attendee.email if self.attendee else ''

    @staticmethod
    def admin_name():
        try:
            from uber.models import Session
            with Session() as session:
                return session.admin_attendee().full_name
        except Exception:
            return None
        
    @staticmethod
    def admin_or_volunteer_name(session=None):
        from uber.models import Session
        try:
            session = session or Session()
            admin = session.admin_attendee()
            volunteer = session.kiosk_operator_attendee()
            if volunteer and not admin:
                return volunteer.full_name + " (Volunteer)"
            elif not admin:
                return session.current_supervisor_admin().attendee.full_name
            else:
                return admin.full_name
        except Exception as e:
            log.error(f"Error fetch admin or volunteer name: {e}")
            return None
        finally:
            session.close()
        
    @staticmethod
    def acting_name():
        """The name changes should be attributed to: the portal user an API
        method stashed on the request, or the logged-in admin or kiosk
        volunteer otherwise. The 'api:' prefix marks the attribution as
        coming from an API client rather than a session."""
        api_user = getattr(cherrypy.request, 'api_acting_user', '')
        if api_user:
            return f'api:{api_user}'
        return AdminAccount.admin_or_volunteer_name()

    @staticmethod
    def supervisor_name():
        try:
            from uber.models import Session
            with Session() as session:
                return session.current_supervisor_admin().attendee.full_name
        except Exception:
            return None

    @staticmethod
    def admin_email():
        try:
            from uber.models import Session
            with Session() as session:
                return session.admin_attendee().email
        except Exception:
            return None

    @staticmethod
    def _load_access_sets(id):
        from uber.models import Session
        with Session() as session:
            groups = session.query(AccessGroup).join(
                admin_access_group, admin_access_group.c.access_group_id == AccessGroup.id).filter(
                admin_access_group.c.admin_account_id == id).all()
            groups = [group for group in groups if group.is_valid]
            write = {key for group in groups for key in group.access}
            read = {key for group in groups for key in group.read_only_access}
            full = {key for group in groups for key, val in group.access.items() if int(val) == AccessGroup.FULL}
            return {'write': write, 'read_or_write': read | write, 'full': full}

    @staticmethod
    def get_access_set(id=None, include_read_only=False, full=False):
        try:
            if id:
                sets = AdminAccount._load_access_sets(id)
            else:
                id = cherrypy.session.get('account_id', getattr(cherrypy.request, 'admin_account', None))
                if not id:
                    return set()
                # Keyed by account so a login partway through a request can't reuse the previous answer
                key = f'access_sets.{id}'
                sets = threadlocal.get(key)
                if sets is None:
                    sets = AdminAccount._load_access_sets(id)
                    threadlocal.set(key, sets)
            return set(sets['full' if full else 'read_or_write' if include_read_only else 'write'])
        except Exception:
            return set()

    @classproperty
    def _extra_apply_attrs(cls):
        return set(['access_groups_ids'])
    
    @classproperty
    def checklist_access_matrix(self):
        return {
            'guest_admin': [g_type for g_type in c.GROUP_TYPES if g_type not in ([c.BAND, c.SIDE_STAGE, c.MIVS])],
            'band_admin': [c.BAND, c.ROCK_ISLAND, c.SIDE_STAGE],
            'showcase_admin': [c.MIVS],
        }

    @property
    def full_access_set(self):
        access_list = [group.access for group in self.valid_access_groups]
        return set([key for sublist in access_list for key, val in sublist.items() if int(sublist[key]) == AccessGroup.FULL])

    @property
    def write_access_set(self):
        access_list = [list(group.access) for group in self.valid_access_groups]
        return set([item for sublist in access_list for item in sublist])

    @property
    def read_access_set(self):
        access_list = [list(group.read_only_access) for group in self.valid_access_groups]
        return set([item for sublist in access_list for item in sublist])

    @property
    def read_or_write_access_set(self):
        return self.read_access_set.union(self.write_access_set)

    @property
    def valid_access_groups(self):
        return [group for group in self.access_groups if group.is_valid]

    @property
    def unbound_access_groups(self):
        return [group for group in self.access_groups if group.is_valid and not group.start_time and not group.end_time]

    @property
    def access_groups_labels(self):
        return [d.name for d in self.access_groups]

    @property
    def access_groups_ids(self):
        _, ids = self._get_relation_ids('access_groups')
        return [str(a.id) for a in self.access_groups] if ids is None else ids

    @access_groups_ids.setter
    def access_groups_ids(self, value):
        values = set(s for s in listify(value) if s)
        for group in list(self.access_groups):
            if group.id not in values:
                # Manually remove the group to ensure the associated
                # rows in the admin_access_group table are deleted.
                self.access_groups.remove(group)
        if set(value) != set(self.access_groups_ids):
            self._set_relation_ids('access_groups', AccessGroup, list(values))

    @property
    def allowed_access_opts(self):
        return self.session.query(AccessGroup).all()

    @property
    def allowed_api_access_opts(self):
        no_access_set = self.invalid_api_accesses()
        return [(access, label) for access, label in c.API_ACCESS_OPTS if access not in no_access_set]

    @property
    def viewable_guest_group_types(self):
        group_types = []
        for access_name in self.checklist_access_matrix.keys():
            if access_name in self.read_or_write_access_set:
                group_types.extend(self.checklist_access_matrix[access_name])
        return group_types

    @property
    def can_create_badges(self):
        # Can be overridden via event plugin
        return True

    @property
    def can_delete_badges(self):
        # This is ignored for unassigning group badges as there's no other way to clear group badge info
        # We probably want to add an alternative in the future that doesn't involve deleting the badge
        #
        # Decreasing the number of unassigned badges in a group is not restricted and should probably stay that way
        return any([group.has_full_access('reg_admin') for group in self.unbound_access_groups])

    @property
    def is_super_admin(self):
        return 'devtools' in self.write_access_set

    @property
    def is_mivs_judge_or_admin(self, id=None):
        try:
            from uber.models import Session
            with Session() as session:
                id = id or cherrypy.session.get('account_id', getattr(cherrypy.request, 'admin_account', None))
                admin_account = session.admin_account(id)
                return admin_account.judge or 'showcase_judging' in admin_account.read_or_write_access_set
        except Exception:
            return None

    def can_admin_attraction(self, attraction):
        return self.id == attraction.owner_id or (
            self.full_dept_admin or self.attendee.has_inherent_role_in(attraction.department_id))

    @property
    def api_read(self):
        return any([group.has_any_access('api', read_only=True) for group in self.valid_access_groups])

    @property
    def api_update(self):
        return any([group.has_access_level('api', AccessGroup.LIMITED) for group in self.valid_access_groups])

    @property
    def api_create(self):
        return any([group.has_access_level('api', AccessGroup.CONTACT) for group in self.valid_access_groups])

    @property
    def api_delete(self):
        return any([group.has_full_access('api') for group in self.valid_access_groups])

    @property
    def full_dept_admin(self):
        return any([group.has_full_access('dept_admin') for group in self.valid_access_groups])

    @property
    def full_shifts_admin(self):
        return any([group.has_full_access('shifts_admin') for group in self.valid_access_groups])

    @property
    def full_dept_checklist_admin(self):
        return any([group.has_full_access('dept_checklist') for group in self.valid_access_groups])

    @property
    def full_attractions_admin(self):
        return any([group.has_full_access('attractions_admin') for group in self.valid_access_groups])

    @property
    def full_email_admin(self):
        return any([group.has_full_access('email_admin') for group in self.valid_access_groups])

    @property
    def full_registration_admin(self):
        return any([group.has_full_access('registration') for group in self.valid_access_groups])

    def max_level_access(self, site_section_or_page, read_only=False):
        write_access_list = [int(group.access.get(site_section_or_page, 0)) for group in self.valid_access_groups]
        read_access_list = [int(group.read_only_access.get(site_section_or_page, 0)) for group in self.valid_access_groups]
        return max(write_access_list + read_access_list) if read_only else max(write_access_list)

    @presave_adjustment
    def disable_api_access(self):
        invalid_api = self.invalid_api_accesses()
        if invalid_api:
            self.remove_disabled_api_keys(invalid_api)

    def remove_disabled_api_keys(self, invalid_api):
        revoked_time = datetime.now(UTC)
        for api_token in self.active_api_tokens:
            if invalid_api.intersection(api_token.access_ints):
                api_token.revoked_time = revoked_time

    def invalid_api_accesses(self):
        """
        Builds and returns a set of API accesses that this account does not have.
        Designed to help remove/hide API keys/options that accounts do not have permissions for.
        """
        removed_api = set(c.API_ACCESS.keys())
        for access, label in c.API_ACCESS_OPTS:
            access_name = 'api_' + label.lower()
            if getattr(self, access_name, None):
                removed_api.remove(access)
        return removed_api


class PasswordReset(MagModel, table=True):
    admin_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='admin_account.id', ondelete='CASCADE', unique=True, nullable=True)
    admin_account: 'AdminAccount' = Relationship(
        back_populates="password_reset", sa_relationship_kwargs={'single_parent': True})

    attendee_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee_account.id', ondelete='CASCADE', unique=True, nullable=True)
    attendee_account: 'AttendeeAccount' = Relationship(back_populates="password_reset", sa_relationship_kwargs={'single_parent': True})

    generated: datetime = Field(sa_type=DateTime(timezone=True), default_factory=lambda: datetime.now(UTC))
    hashed: str = Field(sa_type=String, private=True)
    token: str = Field(sa_type=String, private=True)

    @property
    def is_expired(self):
        return self.generated < datetime.now(UTC) - timedelta(hours=c.PASSWORD_RESET_HOURS)


class AccessGroup(MagModel, table=True):
    """
    Sets of accesses to grant to admin accounts.
    """
    NONE: ClassVar = 0
    LIMITED: ClassVar = 1
    CONTACT: ClassVar = 2
    DEPT: ClassVar = 3
    FULL: ClassVar = 5
    READ_LEVEL_OPTS: ClassVar = [
        (NONE, 'Same as Read-Write Access'),
        (LIMITED, 'Limited'),
        (CONTACT, 'Contact Info'),
        (DEPT, 'All Info in Own Dept(s)'),
        (FULL, 'All Info')]
    WRITE_LEVEL_OPTS: ClassVar = [
        (NONE, 'No Access'),
        (LIMITED, 'Limited'),
        (CONTACT, 'Contact Info'),
        (DEPT, 'All Info in Own Dept(s)'),
        (FULL, 'All Info')]
    
    admin_accounts: list['AdminAccount'] = Relationship(
        back_populates='access_groups',
        sa_relationship_kwargs={'secondary': 'admin_access_group'})

    name: str = ''
    access: dict[str, int] = Field(sa_type=MutableDict.as_mutable(JSONB), default_factory=dict)
    read_only_access: dict[str, int] = Field(sa_type=MutableDict.as_mutable(JSONB), default_factory=dict)
    start_time: datetime | None = Field(sa_type=DateTime(timezone=True), nullable=True)
    end_time: datetime | None = Field(sa_type=DateTime(timezone=True), nullable=True)

    def __repr__(self):
        return f"<AccessGroup id='{self.id}' name='{self.name}'>"

    @presave_adjustment
    def _disable_api_access(self):
        # orig_value_of doesn't seem to work for access and read_only_access so we always do this
        for account in self.admin_accounts:
            account.disable_api_access()

    def has_full_access(self, access_to, read_only=False):
        return self.has_access_level(access_to, self.FULL, read_only)

    def has_any_access(self, access_to, read_only=False):
        return self.has_access_level(access_to, self.LIMITED, read_only)

    @property
    def is_valid(self):
        if self.start_time and self.start_time > datetime.now(UTC):
            return False
        if self.end_time and self.end_time < datetime.now(UTC):
            return False
        return True

    def has_access_level(self, access_to, access_level, read_only=False, max_level=False):
        if not self.is_valid:
            return

        import operator
        if max_level:
            compare = operator.eq
        else:
            compare = operator.ge

        if read_only:
            return compare(int(self.access.get(access_to, 0)), access_level) \
                   or compare(int(self.read_only_access.get(access_to, 0)), access_level)

        return compare(int(self.access.get(access_to, 0)), access_level)


class WatchList(MagModel, table=True):
    first_names: str = ''
    last_name: str = ''
    email: str = ''
    birthdate: datetime | None = Field(sa_type=Date, nullable=True, default=None)
    reason: str = ''
    action: str = ''
    expiration: datetime | None = Field(sa_type=Date, nullable=True, default=None)
    active: bool = True
    attendees: list['Attendee'] = Relationship(
        back_populates="watch_list",
        sa_relationship_kwargs={'lazy': 'selectin'})

    @property
    def full_name(self):
        return '{} {}'.format(self.first_names, self.last_name).strip() or 'Unknown'

    @property
    def first_name_list(self):
        return [name.strip().lower() for name in self.first_names.split(',')]

    @presave_adjustment
    def fix_birthdate(self):
        if self.birthdate == '':
            self.birthdate = None


# Many to many association table to tie Attendees to Escalation Tickets
attendee_escalation_ticket = Table(
    'attendee_escalation_ticket',
    MagModel.metadata,
    Column('attendee_id', Uuid(as_uuid=False), ForeignKey('attendee.id')),
    Column('escalation_ticket_id', Uuid(as_uuid=False), ForeignKey('escalation_ticket.id')),
    UniqueConstraint('attendee_id', 'escalation_ticket_id'),
    Index('ix_attendee_escalation_ticket_attendee_id', 'attendee_id'),
    Index('ix_attendee_escalation_ticket_escalation_ticket_id', 'escalation_ticket_id'),
)


class EscalationTicket(MagModel, table=True):
    attendees: list['Attendee'] = Relationship(
        back_populates="escalation_tickets",
        sa_relationship_kwargs={'lazy': 'selectin', 'order_by': 'Attendee.full_name',
                                'secondary': 'attendee_escalation_ticket'})
    ticket_id_seq: ClassVar = Sequence('escalation_ticket_ticket_id_seq')
    ticket_id: int = Field(sa_column=Column(Integer, ticket_id_seq, server_default=ticket_id_seq.next_value(), unique=True))
    who: str = ''
    description: str = ''
    admin_notes: str = ''
    resolved: datetime | None = Field(sa_type=DateTime(timezone=True), nullable=True)

    @property
    def attendee_names(self):
        return [a.full_name for a in self.attendees]


class WorkstationAssignment(MagModel, table=True):
    reg_station_id: int = 0
    printer_id: str = ''
    minor_printer_id: str = ''
    terminal_id: str = ''

    @property
    def separate_printers(self):
        return self.minor_printer_id != '' and self.printer_id != self.minor_printer_id

    @property
    def minor_or_adult_printer_id(self):
        return self.minor_printer_id or self.printer_id


c.ACCESS_GROUP_WRITE_LEVEL_OPTS = AccessGroup.WRITE_LEVEL_OPTS
c.ACCESS_GROUP_READ_LEVEL_OPTS = AccessGroup.READ_LEVEL_OPTS
