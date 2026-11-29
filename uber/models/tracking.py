import json
import six
import sys
import logging
from datetime import datetime
from markupsafe import Markup
from threading import current_thread
from urllib.parse import parse_qsl

import cherrypy
from pytz import UTC

from sqlalchemy import Sequence
from sqlalchemy.types import Boolean, Integer, DateTime, String, Uuid
from sqlalchemy.dialects.postgresql.json import JSONB
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.orm import object_session
from sqlalchemy.orm.exc import NoResultFound
from typing import Any, ClassVar

from uber.serializer import serializer
from uber.config import c
from uber.decorators import presave_adjustment
from uber.models import MagModel
from uber.models.admin import AdminAccount
from uber.models.email import Email
from uber.models.types import Choice, DefaultColumn as Column, MultiChoice, utcnow, DefaultField as Field

log = logging.getLogger(__name__)

__all__ = ['AccessTracking', 'PageViewTracking', 'ReportTracking', 'Tracking', 'TxnRequestTracking']


class AccessTracking(MagModel, table=True):
    when: datetime = Field(sa_type=DateTime(timezone=True), default_factory=lambda: datetime.now(UTC))
    access_type: int = Field(sa_column=Column(Choice(c.ACCESS_TYPE_OPTS)))
    who: str = ''
    supervisor: str = ''
    ip_address: str = ''
    logged_in: datetime | None = Field(sa_type=DateTime(timezone=True), nullable=True)
    logged_out: datetime | None = Field(sa_type=DateTime(timezone=True), nullable=True)

    @property
    def who_repr(self):
        if self.supervisor:
            return Markup(f'{self.who};<br/>{self.supervisor} (Supervisor)')
        return self.who

    @classmethod
    def track_login(cls, session, login_type=c.ADMIN):
        from uber.utils import get_origin_ip

        session.add(AccessTracking(who=AdminAccount.admin_or_volunteer_name(session),
                                    access_type=login_type,
                                    supervisor=AdminAccount.supervisor_name() or '',
                                    ip_address=get_origin_ip(),
                                    logged_in=datetime.now(UTC),
                                    ))
        session.commit()

    @classmethod
    def track_logout(cls, session):
        who = AdminAccount.admin_or_volunteer_name(session)
        last_login = session.query(AccessTracking).filter(
            AccessTracking.who == who).order_by(AccessTracking.logged_in.desc()).first()
        if not last_login or last_login.logged_out != None:
            log.error(f"Tried to track {who} logging out, but there was no valid login tracking entry.")
        else:
            last_login.logged_out = datetime.now(UTC)
            session.add(last_login)
            session.commit()

class ReportTracking(MagModel, table=True):
    when: datetime = Field(sa_type=DateTime(timezone=True), default_factory=lambda: datetime.now(UTC))
    who: str = ''
    supervisor: str = ''
    page: str = ''
    params: dict[str, Any] = Field(sa_type=MutableDict.as_mutable(JSONB), default_factory=dict)

    @property
    def who_repr(self):
        if self.supervisor:
            return Markup(f'{self.who};<br/>{self.supervisor} (Supervisor)')
        return self.who

    @classmethod
    def track_report(cls, params):
        from uber.models import Session
        with Session() as session:
            session.add(ReportTracking(who=AdminAccount.admin_or_volunteer_name(session),
                                       supervisor=AdminAccount.supervisor_name() or '',
                                       page=c.PAGE_PATH,
                                       params={key: val for key, val in params.items()
                                               if key not in ['self', 'out', 'session']}))
            session.commit()


class PageViewTracking(MagModel, table=True):
    when: datetime = Field(sa_type=DateTime(timezone=True), default_factory=lambda: datetime.now(UTC))
    who: str = ''
    supervisor: str = ''
    page: str = ''
    which: str = ''

    @property
    def who_repr(self):
        if self.supervisor:
            return Markup(f'{self.who};<br/>{self.supervisor} (Supervisor)')
        return self.who

    @classmethod
    def track_pageview(cls):
        url, query = cherrypy.request.path_info, cherrypy.request.query_string
        params = dict(parse_qsl(query))
        # Track any views of the budget pages
        if "budget" in url:
            which = "Budget page"
        else:
            # Only log the page view if there's a valid model ID
            if 'id' not in params or params['id'] in [None, '', 'None']:
                return

            from uber.models import Session
            with Session() as session:
                # Get instance repr
                model = None
                id = params.get('id')
                try:
                    model = session.attendee(id)
                except NoResultFound:
                    try:
                        model = session.group(id)
                    except NoResultFound:
                        try:
                            model = session.art_show_application(id)
                        except NoResultFound:
                            pass
                if model:
                    which = repr(model)
                else:
                    return

            session.add(PageViewTracking(
                who=AdminAccount.admin_or_volunteer_name(session),
                supervisor=AdminAccount.supervisor_name() or '',
                page=c.PAGE_PATH, which=which))
            session.commit()


class Tracking(MagModel, table=True):
    fk_id: str = Field(sa_type=Uuid(as_uuid=False), index=True)
    model: str = ''
    when: datetime = Field(sa_type=DateTime(timezone=True), default_factory=lambda: datetime.now(UTC), index=True)
    who: str = Field(default='', index=True)
    supervisor: str = ''
    page: str = ''
    which: str = ''
    links: str = ''
    action: int = Field(sa_column=Column(Choice(c.TRACKING_OPTS)))
    data: str = ''
    snapshot: str = ''

    @property
    def who_repr(self):
        if self.supervisor:
            return Markup(f'{self.who};<br/>{self.supervisor} (Supervisor)')
        return self.who

    @classmethod
    def format(cls, values):
        return ', '.join('{}={}'.format(k, v) for k, v in values.items())

    @classmethod
    def repr(cls, value, column=None):
        if column is None:
            return value

        try:
            if column.name == 'hashed':
                return '<bcrypted>'
            elif getattr(column, 'private', None):
                return '<private>'
            elif isinstance(column.type, MultiChoice):
                if not value:
                    return ''
                opts = dict(column.type.choices)
                value_opts = map(lambda s: int(s or 0), str(value).split(','))
                return repr(','.join(str(opts.get(i, opts.get(str(i), f"Unknown ({i})"))) for i in value_opts))
            elif isinstance(column.type, Choice) and value not in [None, '']:
                opts = dict(column.type.choices)
                return repr(opts.get(int(value), '<nonstandard>'))
            else:
                return repr(value)
        except Exception as e:
            raise ValueError('Error formatting {} ({!r})'.format(column.name, value)) from e

    @classmethod
    def differences(cls, instance):
        diff = {}
        for attr, column in instance.__table__.columns.items():
            if attr in ['last_updated', 'last_synced', 'inventory_updated']:
                continue

            new_val = getattr(instance, attr)
            if new_val:
                new_val = instance.coerce_column_data(column, new_val)
            old_val = instance.orig_value_of(attr)
            if old_val != new_val:
                """
                Important note: here we try and show the old vs new value for
                something that has been changed so that we can report it in the
                tracking page.

                Sometimes, however, if we changed the type of the value in the
                database (via a database migration) the old value might not be
                able to be shown as the new type (i.e. it used to be a string,
                now it's int).

                In that case, we won't be able to show a representation of the
                old value and instead we'll log it as '<ERROR>'. In theory the
                database migration SHOULD be the thing handling this, but if it
                doesn't, it becomes our problem to deal with.

                We are overly paranoid with exception handling here because the
                tracking code should be made to never, ever, ever crash, even
                if it encounters insane/old data that really shouldn't be our
                problem.
                """
                # Don't track whitespace changes
                if isinstance(old_val, six.string_types) and old_val.strip() == new_val:
                    continue

                try:
                    old_val_repr = cls.repr(old_val, column)
                except Exception:
                    log.error('Tracking repr({}) failed on old value'.format(attr), exc_info=True)
                    old_val_repr = '<ERROR>'

                try:
                    new_val_repr = cls.repr(new_val, column)
                except Exception:
                    log.error('Tracking repr({}) failed on new value'.format(attr), exc_info=True)
                    new_val_repr = '<ERROR>'

                diff[attr] = "'{} -> {}'".format(old_val_repr, new_val_repr)
        return diff

    @classmethod
    def track_collection_change(cls, action, target, instance, also_link=()):
        """Record an add or remove on a many-to-many collection, such as the badges on an attendee account.

        The row joins the session that owns the change, so it commits or rolls back with it. A failure here
        is logged and skipped; tracking must never block the change it records.
        """
        session = object_session(target) or object_session(instance)
        if session is None:
            log.warning(f"Could not track {target.__class__.__name__} {target.id} collection change: "
                        f"neither object is attached to a session")
            return

        try:
            if sys.argv == ['']:
                who = 'server admin'
            else:
                who = AdminAccount.acting_name() or (current_thread().name if current_thread().daemon else 'non-admin')
                if who == 'non-admin' and c.ATTENDEE_ACCOUNTS_ENABLED:
                    logged_in_account = session.current_attendee_account()
                    if logged_in_account:
                        who = f"{logged_in_account.email}"

            target_email = getattr(target, 'email', '')
            target_label = f'{repr(target)} ({target_email})' if target_email else repr(target)
            entry = Tracking(
                model=target.__class__.__name__,
                fk_id=target.id,
                which=target_label,
                who=who,
                supervisor=AdminAccount.supervisor_name() or '',
                page=c.PAGE_PATH,
                links=', '.join([f'{instance.__table__.name}({instance.id})', *also_link]),
                action=action,
                data=f'{repr(instance)} id={instance.id}; {target_label}',
            )
        except Exception:
            log.error(f"Could not track {target.__class__.__name__} {target.id} collection change",
                      exc_info=True)
            return

        session.add(entry)

    @classmethod
    def track_transfer_code(cls, session, code, instance=None):
        if sys.argv == ['']:
            who = 'server admin'
        else:
            who = AdminAccount.acting_name() or (current_thread().name if current_thread().daemon else 'non-admin')
            if who == 'non-admin' and c.ATTENDEE_ACCOUNTS_ENABLED:
                logged_in_account = session.current_attendee_account()
                if logged_in_account:
                    who = f"{logged_in_account.email}"

        session.add(Tracking(
            model=instance.__class__.__name__ if instance else 'N/A',
            fk_id=instance.id if instance else 'N/A',
            which=repr(instance) if instance else 'None',
            who=who,
            supervisor=AdminAccount.supervisor_name() or '',
            page=c.PAGE_PATH,
            action=c.TRANSFER_CODE,
            data=code,
        ))

    @classmethod
    def track(cls, session, action, instance):
        from uber.models import ApiJob
        from uber.payments import PreregCart

        if action in [c.UNPAID_PREREG, c.EDITED_PREREG]:
            attrs = PreregCart.prereg_attrs(instance) or instance.__table__.columns
            vals = {
                attr: cls.repr(getattr(instance, attr), instance.__table__.columns.get(attr, None))
                for attr in attrs
            }
            data = cls.format(vals)
        elif action == c.CREATED:
            vals = {
                attr: cls.repr(getattr(instance, attr), column)
                for attr, column in instance.__table__.columns.items()}
            data = cls.format(vals)
        elif action == c.UPDATED:
            diff = cls.differences(instance)
            data = cls.format(diff)
            if not data:
                return
        else:
            data = 'id={}'.format(instance.id)

        links = ', '.join(
            '{}({})'.format(list(column.foreign_keys)[0].column.table.name, getattr(instance, name))
            for name, column in instance.__table__.columns.items() if column.foreign_keys
            and 'creator' not in str(column)
            and getattr(instance, name))

        if sys.argv == ['']:
            who = 'server admin'
        else:
            who = AdminAccount.acting_name() or (current_thread().name if current_thread().daemon else 'non-admin')
            if who == 'non-admin' and c.ATTENDEE_ACCOUNTS_ENABLED:
                logged_in_account = session.current_attendee_account()
                if logged_in_account:
                    who = f"{logged_in_account.email}"

        if isinstance(instance, ApiJob) and who == 'non-admin':
            # Automated processing of API jobs is tracked in the jobs themselves
            # Skipping these logs saves us tens of thousands of extra rows
            return

        try:
            dict = instance.to_dict()
            dict.pop('receipt_changes', None)
            snapshot = json.dumps(dict, cls=serializer)
        except TypeError as e:
            snapshot = "Could not save JSON dump due to error: {}".format(e)

        session.add(Tracking(
            model=instance.__class__.__name__,
            fk_id=instance.id,
            which=repr(instance),
            who=who,
            supervisor=AdminAccount.supervisor_name() or '',
            page=c.PAGE_PATH,
            links=links,
            action=action,
            data=data,
            snapshot=snapshot,
        ))


class TxnRequestTracking(MagModel, table=True):
    incr_id_seq: ClassVar = Sequence('txn_request_tracking_incr_id_seq')
    incr_id: int = Field(sa_column=Column(Integer, incr_id_seq, server_default=incr_id_seq.next_value(), unique=True))
    fk_id: str | None = Field(sa_type=Uuid(as_uuid=False), nullable=True)
    workstation_num: int = 0
    terminal_id: str = ''
    who: str = ''
    requested: datetime = Field(sa_type=DateTime(timezone=True), default_factory=lambda: datetime.now(UTC))
    resolved: datetime | None = Field(sa_type=DateTime(timezone=True), nullable=True)
    success: bool = False
    response: dict[Any, Any] = Field(sa_type=MutableDict.as_mutable(JSONB), default_factory=dict)
    internal_error: str = ''

    @presave_adjustment
    def log_internal_error(self):
        if self.internal_error and not self.orig_value_of('internal_error'):
            c.REDIS_STORE.hset(c.REDIS_PREFIX + 'spin_terminal_txns:' + self.terminal_id,
                               'last_error',
                               self.internal_error)


Tracking.UNTRACKED = [Tracking, Email, AccessTracking, PageViewTracking, ReportTracking, TxnRequestTracking]
