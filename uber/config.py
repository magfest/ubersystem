import ast
import contextlib
import csv
import hashlib
import inspect
import math
import os
import pycountry
import pytz
import random
import re
import redis
import six
import yaml
import json
import uuid
import threading
import logging
import functools
import validate
import configobj
import pathlib
from tempfile import NamedTemporaryFile
from collections import defaultdict, OrderedDict
from datetime import date, datetime, time, timedelta
from hashlib import sha512
from markupsafe import Markup
from itertools import chain

import cherrypy
import signnow_python_sdk
from sqlalchemy import or_, func
from sqlalchemy.orm import joinedload, selectinload

import uber

log = logging.getLogger(__name__)

plugins_dir = pathlib.Path(__file__).parents[1] / "plugins"

def reset_threadlocal():
    threadlocal.reset(username=cherrypy.session.get("username"))

cherrypy.tools.reset_threadlocal = cherrypy.Tool('before_handler', reset_threadlocal, priority=51)
cherrypy.config.update({"tools.reset_threadlocal.on": True})

class threadlocal(object):
    """
    This class exposes a dict-like interface on top of the threading.local
    utility class; the "get", "set", "setdefault", and "clear" methods work the
    same as for a dict except that each thread gets its own keys and values.

    Ubersystem clears out all existing values and then initializes some specific
    values in the following situations:

    1) CherryPy page handlers have the 'username' key set to whatever value is
        returned by cherrypy.session['username'].

    2) Service methods called via JSON-RPC have the following two fields set:
        -> username: as above
        -> websocket_client: if the JSON-RPC request has a "websocket_client"
            field, it's value is set here; this is used internally as the
            "originating_client" value in notify() and plugins can ignore this

    3) Service methods called via websocket have the following three fields set:
        -> username: as above
        -> websocket: the WebSocketDispatcher instance receiving the RPC call
        -> message: the RPC request body; this is present on the initial call
            but not on subscription triggers in the broadcast thread
    """
    _threadlocal = threading.local()

    @classmethod
    def get(cls, key, default=None):
        return getattr(cls._threadlocal, key, default)

    @classmethod
    def set(cls, key, val):
        return setattr(cls._threadlocal, key, val)

    @classmethod
    def setdefault(cls, key, val):
        val = cls.get(key, val)
        cls.set(key, val)
        return val

    @classmethod
    def clear(cls):
        cls._threadlocal.__dict__.clear()

    @classmethod
    def get_client(cls):
        """
        If called as part of an initial websocket RPC request, this returns the
        client id if one exists, and otherwise returns None.  Plugins probably
        shouldn't need to call this method themselves.
        """
        return cls.get('client') or cls.get('message', {}).get('client')

    @classmethod
    def reset(cls, **kwargs):
        """
        Plugins should never call this method directly without a good reason; it
        clears out all existing values and replaces them with the key-value
        pairs passed as keyword arguments to this function.
        """
        cls.clear()
        for key, val in kwargs.items():
            cls.set(key, val)

def dynamic(func):
    setattr(func, '_dynamic', True)
    return func

def request_cached_property(func):
    """
    Sometimes we want a property to be cached for the duration of a request,
    with concurrent requests each having their own cached version.  This does
    that via the threadlocal class, such that each HTTP request CherryPy serves
    and each RPC request served via JSON-RPC will have its own
    cached value, which is cleared and then re-generated on later requests.
    """
    name = func.__module__ + '.' + func.__name__

    @property
    @functools.wraps(func)
    def with_caching(self):
        val = threadlocal.get(name)
        if val is None:
            val = func(self)
            threadlocal.set(name, val)
        return val
    return with_caching

class DatabaseConfigSection:
    """A section of settings stored in the `configuration` table.

    Subclasses set:
      section_name - the row's unique key.
      version      - the current structure version.
      defaults     - the full structure; stored values are deep-merged over it.
      migrations   - {from_version: fn(data) -> data}, applied in order on load.
    and may override build() to turn the merged dict into objects.

    Loads are cached per web request, and read fresh outside one.
    TODO: Add process-level caching and invalidation
    """
    section_name = None
    version = 1
    defaults = {}
    migrations = {}

    def build(self, data):
        return data

    def load(self, session=None):
        """The built settings, read through `session` if given."""
        key = f'{__name__}.db_config.{self.section_name}'
        in_request = cherrypy.serving.request.app is not None
        value = threadlocal.get(key) if in_request else None
        if value is None:
            value = self.build(self._merged(self._migrated(*self._fetch(session))))
            if in_request:
                threadlocal.set(key, value)
        return value

    def load_data(self, session=None):
        """The stored structure merged over the defaults, before build().

        A form that edits part of a section starts from this, so saving it
        keeps the fields other forms own.
        """
        return self._merged(self._migrated(*self._fetch(session)))

    def save(self, data, session=None):
        """Store the full structure at the current version. A passed session
        is left for the caller to commit."""
        if session is None:
            with self._new_session() as own:
                self.save(data, own)
                own.commit()
            return
        from uber.models import Configuration  # uber.models imports this module
        row = self._row(session) or Configuration(section_name=self.section_name)
        # A new dict, so change tracking records the old and new values.
        row.config_data = json.loads(json.dumps(data))
        row.version = self.version
        session.add(row)
        session.flush()
        threadlocal.set(f'{__name__}.db_config.{self.section_name}', None)

    def _new_session(self):
        from uber.models import Session  # uber.models imports this module
        return Session()

    def _row(self, session):
        from uber.models import Configuration  # uber.models imports this module
        return session.query(Configuration).filter_by(section_name=self.section_name).first()

    def _fetch(self, session):
        if session is None:
            with self._new_session() as own:
                return self._fetch(own)
        row = self._row(session)
        return (dict(row.config_data), row.version) if row else (None, self.version)

    def _migrated(self, data, version):
        if data is None:
            return {}
        if version > self.version:
            log.warning('Config section %s is stored at version %s, newer than this code (%s)',
                        self.section_name, version, self.version)
        while version < self.version:
            if version in self.migrations:
                data = self.migrations[version](data)
            version += 1
        return data

    def _merged(self, data, defaults=None):
        defaults = self.defaults if defaults is None else defaults
        merged = {}
        for name, default in defaults.items():
            if isinstance(default, dict):
                stored = data.get(name)
                merged[name] = self._merged(stored if isinstance(stored, dict) else {}, default)
            else:
                merged[name] = data.get(name, default)
        return merged


def cached_property(func):
    """Decorator for making readonly, memoized properties."""
    cache_attr = '_cached_{0}'.format(func.__name__)

    @property
    @functools.wraps(func)
    def caching(self, *args, **kwargs):
        if not hasattr(self, cache_attr):
            setattr(self, cache_attr, func(self, *args, **kwargs))
        return getattr(self, cache_attr)
    return caching

def create_namespace_uuid(s):
    return uuid.UUID(hashlib.sha1(s.encode('utf-8')).hexdigest()[:32])


def really_past_mivs_deadline(deadline):
    return uber.utils.localized_now() > (deadline + timedelta(minutes=c.MIVS_SUBMISSION_GRACE_PERIOD))


class _Overridable:
    "Base class we extend below to allow plugins to add/override config options."
    @classmethod
    def mixin(cls, klass):
        for attr in dir(klass):
            if not attr.startswith('_'):
                setattr(cls, attr, getattr(klass, attr))
        return cls

    def include_plugin_config(self, plugin_config):
        """Plugins call this method to merge their own config into the global c object."""

        for attr, val in plugin_config.items():
            if not isinstance(val, dict):
                setattr(self, attr.upper(), val)

        if 'enums' in plugin_config:
            self.make_enums(plugin_config['enums'])

        if 'integer_enums' in plugin_config:
            self.make_integer_enums(plugin_config['integer_enums'])

        if 'dates' in plugin_config:
            self.make_dates(plugin_config['dates'])

        if 'data_dirs' in plugin_config:
            self.make_data_dirs(plugin_config['data_dirs'])

        if 'secret' in plugin_config:
            for attr, val in plugin_config['secret'].items():
                if not isinstance(val, dict):
                    setattr(self, attr.upper(), val)

    def make_dates(self, config_section):
        """
        Plugins can define a [dates] section in their config to create their
        own deadlines on the global c object.  This method is called automatically
        by c.include_plugin_config() if a "[dates]" section exists.
        """
        for _opt, _val in config_section.items():
            if not _val:
                _dt = None
            elif ' ' in _val:
                if ':' in _val:
                    _dt = self.EVENT_TIMEZONE.localize(datetime.strptime(_val, '%Y-%m-%d %H:%M'))
                else:
                    _dt = self.EVENT_TIMEZONE.localize(datetime.strptime(_val, '%Y-%m-%d %H'))
            else:
                _dt = self.EVENT_TIMEZONE.localize(datetime.strptime(_val + ' 23:59', '%Y-%m-%d %H:%M'))
            setattr(self, _opt.upper(), _dt)
            if _dt:
                self.DATES[_opt.upper()] = _dt

    def make_data_dirs(self, config_section):
        """
        Plugins can define a [data_dirs] section in their config to create their
        own data directories on the global c object. Data directories are
        automatically created on server startup.  This method is called automatically
        by c.include_plugin_config() if a "[data_dirs]" section exists.
        """
        for _opt, _val in config_section.items():
            setattr(self, _opt.upper(), _val)
            self.DATA_DIRS[_opt.upper()] = _val

    def make_enums(self, config_section):
        """
        Plugins can define an [enums] section in their config to create their
        own enums on the global c object.  This method is called automatically
        by c.include_plugin_config() if an "[enums]" section exists.
        """
        for name, subsection in config_section.items():
            self.make_enum(name, subsection)

    def make_integer_enums(self, config_section):
        def is_intstr(s):
            if not isinstance(s, six.string_types):
                return isinstance(s, int)
            if s and s[0] in ('-', '+'):
                return str(s[1:]).isdigit()
            return str(s).isdigit()

        for name, val in config_section.items():
            if isinstance(val, int):
                setattr(c, name.upper(), val)

        for name, section in config_section.items():
            if isinstance(section, dict):
                interpolated = OrderedDict()
                for desc, val in section.items():
                    if is_intstr(val):
                        price = int(val)
                    else:
                        price = getattr(c, val.upper())

                    interpolated[desc] = price

                c.make_enum(name, interpolated, prices=name.endswith('_price'), ints_as_enum=True)

    def make_enum(self, enum_name, section, prices=False, ints_as_enum=False):
        """
        Plugins can call this to define individual enums, or call the make_enums
        function to make all enums defined there.  See the [enums] section in
        configspec.ini file, which explains what fields are added to the global
        c object for each enum.
        """
        opts, lookup, varnames = [], {}, []
        other_val = self.create_enum_val('other')
        other_var, other_opt = None, None

        for name, desc in section.items():
            if isinstance(desc, int) and ints_as_enum:
                val, desc = desc, name
            else:
                val = self.create_enum_val(name)
                if val == other_val:
                    other_var = name.upper()
                else:
                    varnames.append(name.upper())

            if desc:
                if val == other_val:
                    other_opt = (val, desc)
                else:
                    opts.append((val, desc))
                    if prices:
                        lookup[desc] = val
                    else:
                        lookup[val] = desc

        if other_var is not None:
            varnames.append(other_var)

        if other_opt is not None:
            opts.append(other_opt)
            if prices:
                lookup[other_opt[1]] = other_opt[0]
            else:
                lookup[other_opt[0]] = other_opt[1]

        enum_name = enum_name.upper()
        setattr(self, enum_name + '_OPTS', opts)
        setattr(self, enum_name + '_VARS', varnames)
        setattr(self, enum_name + ('' if enum_name.endswith('S') else 'S'), lookup)

    def create_enum_val(self, name):
        val = int(sha512(name.upper().encode()).hexdigest()[:7], 16)
        setattr(self, name.upper(), val)
        return val


class Config(_Overridable):
    """
    We have two types of configuration.  One is the values which come directly from our config file, such
    as the name of our event.  The other is things which depend on the date/time (such as the badge price,
    which can change over time), or whether we've hit our configured attendance cap (which changes based
    on the state of the database).  See the comments in configspec.ini for explanations of the particilar
    options, which are documented there.

    This class has a single global instance called "c" which contains values of either type of config, e.g.
    if you need to check whether dealer registration is open in your code, you'd say c.DEALER_REG_OPEN
    For all of the datetime config options, we also define BEFORE_ and AFTER_ properties, e.g. you can
    check the booleans returned by c.BEFORE_PLACEHOLDER_DEADLINE or c.AFTER_PLACEHOLDER_DEADLINE
    """
    def get_oneday_price(self, dt=None, badge_type=None, day_name=None):
        if not dt and not badge_type and not day_name:
            return self.DEFAULT_SINGLE_DAY
        if dt:
            day_name = dt.strftime('%A')
        if badge_type:
            day_name = self.BADGES[badge_type]
        return self.BADGE_PRICES['single_day'].get(day_name, self.DEFAULT_SINGLE_DAY)

    def get_attendee_price(self, dt=None):
        price = self.INITIAL_ATTENDEE
        if self.PRICE_BUMPS_ENABLED:
            localized_now = uber.utils.localized_now()
            for day, bumped_price in sorted(self.PRICE_BUMPS.items()):
                if (dt or localized_now) >= day:
                    price = bumped_price

            # Only check bucket-based pricing if we're not checking an existing badge AND
            # we're not on-site (because on-site pricing doesn't involve checking badges sold)
            if not dt and not c.AT_THE_CON and self.PRICE_LIMITS:
                badges_sold = self.BADGES_SOLD

                for badge_cap, bumped_price in sorted(self.PRICE_LIMITS.items()):
                    if badges_sold >= badge_cap and bumped_price > price:
                        price = bumped_price
        return price

    def get_group_price(self, dt=None):
        return self.get_attendee_price(dt) - self.GROUP_DISCOUNT

    def get_table_price(self, table_count):
        return sum(c.TABLE_PRICES[i] for i in range(1, 1 + int(float(table_count))))

    def get_badge_count_by_type(self, badge_type):
        """
        Returns the count of all badges of the given type that we've promised to
        attendees.  This counts uncompleted placeholder badges but NOT unpaid
        badges, since those have by definition not been promised to anyone.
        """
        from uber.models import Session, Attendee
        count = 0
        with Session() as session:
            count = session.query(Attendee).filter(
                Attendee.paid != c.NOT_PAID,
                Attendee.badge_type == badge_type,
                Attendee.has_badge == True).count()  # noqa: E712
        return count

    def has_section_or_page_access(self, page_path='', include_read_only=False, full=False):
        access = uber.models.AdminAccount.get_access_set(include_read_only=include_read_only, full=full)
        page_path = page_path or self.PAGE_PATH

        section = page_path.replace(page_path.split('/')[-1], '').strip('/')

        section_and_page = page_path.strip('/').replace('/', '_')
        if page_path.endswith('/'):
            section_and_page += "_index"

        if section_and_page in access or section in access:
            return True

        if section == 'group_admin' and any(x in access for x in ['dealer_admin', 'guest_admin',
                                                                  'band_admin', 'showcase_admin']):
            return True

        # partition_admin: any admin with at least one PartitionOwner grant
        # (or a global lottery admin) may visit the partition-scoped pages;
        # the per-page methods then gate further via uber.hotel.perms
        # helpers. HAS_HOTEL_LOTTERY_ACCESS is request-cached, so repeated
        # access checks during one render don't re-query.
        if section == 'partition_admin' and self.HAS_HOTEL_LOTTERY_ACCESS:
            return True

    def update_name_problems(self):
        c.PROBLEM_NAMES = {}
        file_loc = os.path.join(c.UPLOADED_FILES_DIR, 'problem_names.csv')
        try:
            result = csv.DictReader(open(file_loc))
        except FileNotFoundError:
            return "File not found!"
        
        for row in result:
            c.PROBLEM_NAMES[row['text']] = [row[f"canonical_form_{x}"] for x in range(1, 4)
                                            if row[f"canonical_form_{x}"]]

    
    @property
    def CHERRYPY(self):
        return _config['cherrypy']
    
    @property
    def RECEIPT_CATEGORY_OPTS(self):
        opts = []
        for key, dict in c.RECEIPT_DEPT_CATEGORIES.items():
            opts.extend([(key, val) for key, val in dict.items()])
        return opts

    @property
    def DEALER_REG_OPEN(self):
        return self.AFTER_DEALER_REG_START and self.BEFORE_DEALER_REG_SHUTDOWN

    @property
    @dynamic
    def DEALER_REG_SOFT_CLOSED(self):
        return self.AFTER_DEALER_REG_DEADLINE or self.DEALER_APPS >= self.MAX_DEALER_APPS \
            if self.MAX_DEALER_APPS else self.AFTER_DEALER_REG_DEADLINE
    
    @property
    def DEALER_INDEFINITE_TERM(self):
        if c.DEALER_TERM.startswith(("a", "e", "i", "o", "u")):
            return "an " + c.DEALER_TERM
        else:
            return "a " + c.DEALER_TERM

    @property
    def TABLE_OPTS(self):
        return [(x, str(x)) for x in list(range(1, c.MAX_TABLES + 1))]

    @property
    def ADMIN_TABLE_OPTS(self):
        return [(0, '0')] + c.TABLE_OPTS

    @property
    def PREREG_TABLE_OPTS(self):
        return [(count, '{}: ${}'.format(desc, self.get_table_price(count)))
                for count, desc in c.TABLE_OPTS]
    
    @property
    def CHECKLIST_OR_SIGNUPS_OPEN(self):
        return not c.VOLUNTEER_CHECKLIST_OPEN and c.AFTER_SHIFTS_CREATED or c.VOLUNTEER_CHECKLIST_OPEN and c.AFTER_VOLUNTEER_CHECKLIST_OPEN
    
    def drop_shifts_email(self, badge_type):
        return c.STAFF_EMAIL if badge_type in [c.STAFF_BADGE, c.CONTRACTOR_BADGE] else c.VOLUNTEER_EMAIL

    @property
    def ART_SHOW_OPEN(self):
        return self.AFTER_ART_SHOW_REG_START and self.BEFORE_ART_SHOW_DEADLINE
    
    @property
    def ART_SHOW_HAS_FEES(self):
        return c.COST_PER_PANEL or c.COST_PER_TABLE or c.BASE_ART_MAILING_FEE

    @property
    def SELF_SERVICE_REFUNDS_OPEN(self):
        return self.REFUND_CUTOFF and self.BEFORE_REFUND_CUTOFF and (self.AFTER_REFUND_START or not self.REFUND_START)
    
    @property
    def DEPT_CHECKLIST_OPEN(self):
        return self.DEPT_CHECKLIST_START and self.AFTER_DEPT_CHECKLIST_START
    
    @property
    def HOTEL_LOTTERY_IN_WINDOW(self):
        return c.AFTER_HOTEL_LOTTERY_FORM_START and c.BEFORE_HOTEL_LOTTERY_FORM_DEADLINE

    @property
    def STAFF_HOTEL_LOTTERY_IN_WINDOW(self):
        return c.AFTER_HOTEL_LOTTERY_STAFF_START and c.BEFORE_HOTEL_LOTTERY_STAFF_DEADLINE

    @property
    def HOTEL_LOTTERY_OPEN(self):
        from uber.hotel.config import hotel_lottery_config  # uber.hotel.config imports this module
        return hotel_lottery_config.load()['attendee'].accepting_entries

    @property
    def STAFF_HOTEL_LOTTERY_OPEN(self):
        from uber.hotel.config import hotel_lottery_config  # uber.hotel.config imports this module
        return hotel_lottery_config.load()['staff'].accepting_entries

    @property
    def HOTEL_LOTTERY_FORM_STEPS(self):
        """
        We have to run our form validations based on which 'step' in the form someone is, but
        the number of steps depends on the entry type and event config. This builds
        a dict that allows you to look up each step number based on a key.

        The lists are the EFFECTIVE steps: 'selection_pref' only renders
        when the selection-priorities feature is on and more than one
        priority option is configured (both config-driven -
        HOTEL_LOTTERY_PRIORITIES_OPTS comes from [hotel_lottery]
        [[priorities]]), so it is dropped here when it wouldn't render.
        That keeps the step numbers - which the form templates' step JS,
        LotteryApplication.last_step, and the hotel_lottery validations
        all use - in sync with the accordion steps actually shown.
        """
        priorities_shown = (
            self.HOTEL_LOTTERY_PRIORITIES_ENABLED
            and len(getattr(self, 'HOTEL_LOTTERY_PRIORITIES_OPTS', [])) > 1)

        steps = {}
        for prefix, step_names in [('room', c.HOTEL_LOTTERY_ROOM_STEPS),
                                   ('suite', c.HOTEL_LOTTERY_SUITE_STEPS)]:
            step = 0
            for step_name in step_names:
                if step_name == 'selection_pref' and not priorities_shown:
                    continue
                step += 1
                steps[f'{prefix}_{step_name}'] = step
            steps[f'{prefix}_final_step'] = step

        return steps

    @request_cached_property
    @dynamic
    def DEALER_APPS(self):
        from uber.models import Session, Group
        with Session() as session:
            return session.query(Group).filter(
                Group.tables > 0,
                Group.cost > 0,
                Group.status == self.UNAPPROVED).count()

    @request_cached_property
    @dynamic
    def ATTENDEE_BADGE_COUNT(self):
        """
        Adds free promo codes to the badge count, since these are promised badges and this property is used for our
        badge sales cap. Free codes in PC groups are excluded as they often have far more badges than will ever be claimed.
        """
        return self.get_badge_count_by_type(c.ATTENDEE_BADGE) + self.get_badge_promo_codes()
    
    def get_stock_count(self, item_check, stock_setting):
        """
        Returns <item_check>_COUNT for an _AVAILABLE check. Every prereg page checks stock, so all
        processes share one cached count: for stock_count_cache_seconds while the count is comfortably
        below the stock (more than stock_count_cache_margin away) or already sold out, and for
        stock_count_near_cap_cache_seconds when it's close to selling out.
        """
        ttl = self.STOCK_COUNT_CACHE_SECONDS
        if not ttl:
            return getattr(self, item_check + '_COUNT', None)

        key = f'{self.REDIS_PREFIX}stock_count:{item_check}'
        try:
            cached = self.REDIS_STORE.get(key)
        except Exception:
            log.warning(f'Could not read cached {item_check} count from Redis', exc_info=True)
            cached = None
        if cached is not None:
            return int(cached)

        count = getattr(self, item_check + '_COUNT', None)
        if count is not None:
            stock = int(stock_setting)
            if stock - self.STOCK_COUNT_CACHE_MARGIN <= int(count) < stock:
                ttl = self.STOCK_COUNT_NEAR_CAP_CACHE_SECONDS
            if not ttl:
                return count
            try:
                self.REDIS_STORE.set(key, int(count), ex=ttl)
            except Exception:
                log.warning(f'Could not cache {item_check} count in Redis', exc_info=True)
        return count

    def get_badge_promo_codes(self):
        # We need a slightly different calculation than normal for base badge promo codes
        from uber.models import Session, PromoCode
        with Session() as session:
            pc_code_sum = session.query(func.sum(PromoCode.uses_remaining)).filter(
                or_(PromoCode.cost > 0, PromoCode.group_id == None),
                PromoCode.discount == None, PromoCode.uses_remaining > 0,
                or_(PromoCode.discount_on.contains(c.EVERYTHING),
                    PromoCode.discount_on.contains(c.BASE_BADGE))).all()
            code_count = pc_code_sum[0][0]
        return int(code_count) if code_count else 0

    def get_comped_promo_codes(self, discount_on, session=None):
        from uber.models import Session, PromoCode

        def count_codes(s):
            pc_code_sum = s.query(func.sum(PromoCode.uses_remaining)).filter(
                or_(PromoCode.cost > 0, PromoCode.group_id == None),
                PromoCode.discount == None, PromoCode.uses_remaining > 0,
                PromoCode.discount_on.contains(discount_on)).all()
            return pc_code_sum[0][0]

        if session is not None:
            code_count = count_codes(session)
        else:
            with Session() as new_session:
                code_count = count_codes(new_session)
        return int(code_count) if code_count else 0

    @request_cached_property
    @dynamic
    def BADGES_SOLD(self):
        """
        The number of badges that we've sold, including all badge types and promo code groups' badges.
        This is used for bucket-based pricing and to estimate year-over-year sales.
        """
        from uber.models import Session, Attendee, Group, PromoCode, PromoCodeGroup
        if self.BADGES_SOLD_ESTIMATE_ENABLED:
            with Session() as session:
                attendee_count = int(session.execute(
                    "SELECT reltuples AS count FROM pg_class WHERE relname = 'attendee'").scalar())

                # This will be efficient because we've indexed attendee(badge_type, badge_status)
                staff_count = self.get_badge_count_by_type(c.STAFF_BADGE)
                return max(0, attendee_count - staff_count)
        else:
            with Session() as session:
                attendees = session.query(Attendee)
                individuals = attendees.filter(Attendee.has_badge == True, or_(  # noqa: E712
                    Attendee.paid == self.HAS_PAID,
                    Attendee.paid == self.REFUNDED)
                ).filter(Attendee.badge_status == self.COMPLETED_STATUS).count()

                group_badges = attendees.join(Attendee.group).filter(
                    Attendee.has_badge == True,  # noqa: E712
                    Attendee.paid == self.PAID_BY_GROUP,
                    Group.amount_paid > 0).count()

                promo_code_badges = session.query(PromoCode).join(PromoCodeGroup).filter(PromoCode.cost > 0).count()

                return individuals + group_badges + promo_code_badges

    @request_cached_property
    @dynamic
    def BADGES_LEFT_AT_CURRENT_PRICE(self):
        """
        Returns a string representing a rough estimate of how many badges are left at the current badge price tier.
        """
        is_badge_price_ordered = c.BADGE_PRICE in c.ORDERED_PRICE_LIMITS
        current_price_tier = c.ORDERED_PRICE_LIMITS.index(c.BADGE_PRICE) if is_badge_price_ordered else -1

        if current_price_tier != -1 and c.ORDERED_PRICE_LIMITS[current_price_tier] == c.ORDERED_PRICE_LIMITS[-1] \
                or not c.ORDERED_PRICE_LIMITS:
            return -1
        else:
            for key, val in c.PRICE_LIMITS.items():
                if c.ORDERED_PRICE_LIMITS[current_price_tier+1] == val:
                    difference = key - c.BADGES_SOLD
        return difference

    @property
    @dynamic
    def ONEDAY_BADGE_PRICE(self):
        return self.get_oneday_price(dt=uber.utils.localized_now())

    @property
    @dynamic
    def BADGE_PRICE(self):
        return self.get_attendee_price()

    @property
    @dynamic
    def GROUP_PRICE(self):
        return self.get_group_price()
    
    @property
    @dynamic
    def ONLINE_PAYMENT_AVAILABLE(self):
        return not c.SPIN_TERMINAL_AUTH_KEY or c.BEFORE_ONLINE_PAYMENT_DEADLINE

    @property
    def PREREG_BADGE_TYPES(self):
        types = [self.ATTENDEE_BADGE, self.PSEUDO_DEALER_BADGE]
        if c.UNDER_13 in c.AGE_GROUP_CONFIGS and c.AGE_GROUP_CONFIGS[c.UNDER_13]['can_register']:
            types.append(self.PSEUDO_UNDER_13_BADGE)
        for reg_open, badge_type in [(self.BEFORE_GROUP_PREREG_TAKEDOWN, self.PSEUDO_GROUP_BADGE)]:
            if reg_open:
                types.append(badge_type)
        for badge_type in self.BADGE_TYPE_PRICES:
            if badge_type not in types:
                types.append(badge_type)
        return types

    @property
    @dynamic
    def PRESOLD_ONEDAY_BADGE_TYPES(self):
        return {
            badge_type: self.BADGES[badge_type]
            for badge_type, desc in self.AT_THE_DOOR_BADGE_OPTS
            if self.BADGES[badge_type] in c.DAYS_OF_WEEK
        }
    
    @request_cached_property
    @dynamic
    def FORMATTED_ATTENDANCE_TYPES(self):
        attendance_types = [{
            'name': c.ATTENDANCE_TYPES[c.WEEKEND],
            'desc': "Allows access to the convention for its duration.",
            'value': c.WEEKEND,
        }]
        if hasattr(self, 'SINGLE_DAY') and c.SINGLE_DAY in c.ATTENDANCE_TYPES:
            attendance_types.append({
            'name': c.ATTENDANCE_TYPES[c.SINGLE_DAY],
            'desc': "Allows access to the convention for one day.",
            'value': c.SINGLE_DAY,
            })
        return attendance_types
    
    @request_cached_property
    @dynamic
    def SOLD_OUT_BADGES_SINGLE(self):
        opts = []

        if not self.FRIDAY_AVAILABLE:
            opts.append(self.FRIDAY)
        if not self.SATURDAY_AVAILABLE:
            opts.append(self.SATURDAY)
        if not self.SUNDAY_AVAILABLE:
            opts.append(self.SUNDAY)

        return opts

    def single_day_opt(self, day_name):
        price = self.get_oneday_price(day_name=day_name)
        badge = getattr(self, day_name.upper())
        if getattr(self, day_name.upper() + '_AVAILABLE', None):
            return {
                        'name': day_name,
                        'desc': "Can be upgraded to an Attendee badge later.",
                        'value': badge,
                        'price': price,
                    }
        
    @request_cached_property
    @dynamic
    def FORMATTED_SINGLE_BADGES(self):
        badge_types = []
        if self.ONE_DAYS_ENABLED and self.PRESELL_ONE_DAYS:
            if "One Day" in self.PRESELL_ONE_DAYS:
                badge_types.append({
                    'name': 'Single Day',
                    'desc': "Can be upgraded to an Attendee badge later.",
                    'value': c.ONE_DAY_BADGE,
                    'price': self.DEFAULT_SINGLE_DAY
                })
            else:
                badge_types.extend(self.build_presold_one_days())
        return badge_types
    
    def build_presold_one_days(self):
        badge_types = []
        day = max(uber.utils.localized_now(), self.EPOCH)
        while day.date() <= self.ESCHATON.date():
            day_name = day.strftime('%A')
            if day_name in self.PRESELL_ONE_DAYS:
                new_opt = self.single_day_opt(day_name)
                badge_types += [new_opt] if new_opt is not None else []
            day += timedelta(days=1)
        return badge_types

    @property
    def FORMATTED_BADGE_TYPES(self):
        badge_types = []
        if c.AT_THE_CON and self.ONE_DAYS_ENABLED:
            if self.PRESELL_ONE_DAYS:
                badge_types.extend(self.build_presold_one_days())
            elif self.ONE_DAY_BADGE_AVAILABLE:
                badge_types.append({
                    'name': 'Single Day',
                    'desc': 'Can be upgraded to an Attendee badge later.',
                    'value': c.ONE_DAY_BADGE,
                    'price': c.ONEDAY_BADGE_PRICE
                })
        badge_types.append({
            'name': 'Attendee',
            'desc': 'Allows access to the convention for its duration.',
            'value': c.ATTENDEE_BADGE,
            'price': c.get_attendee_price()
            })
        for badge_type in sorted(c.BADGE_TYPE_PRICES, key=c.BADGE_TYPE_PRICES.get):
            badge_types.append({
                'name': c.BADGES[badge_type],
                'desc': 'Donate extra to get an upgraded badge with perks.',
                'value': badge_type,
                'price': c.BADGE_TYPE_PRICES[badge_type]
            })
        return badge_types

    @request_cached_property
    @dynamic
    def SOLD_OUT_BADGE_TYPES(self):
        # Override in event plugin based on your specific badge types
        return []

    @property
    def KICKIN_LEVELS(self):
        # A level of 0 means "not configured". Its matrix key would be 0, the "No thanks" price, and a stock set
        # on it would count everyone without merch and mark "No thanks" sold out.
        return [level for level in ['SHIRT', 'SUPPORTER', 'SEASON', 'BONUS'] if getattr(self, level + "_LEVEL", 0) != 0]

    @property
    def LOCKED_ITEMS(self):
        # Return a list of items configured in `unavailable_items` based on their value
        # Mainly for use on the statistics summary page
        locked = []
        for badge_var in self.BADGE_VARS:
            if badge_var.lower() in c.UNAVAILABLE_ITEMS:
                locked.append(getattr(self, badge_var))

        for level in self.KICKIN_LEVELS:
            if level.lower() in c.UNAVAILABLE_ITEMS:
                locked.append(getattr(self, level + "_LEVEL"))

        return locked

    @property
    def BADGE_WAITLIST_OPEN(self):
        return self.BADGE_WAITLIST_ENABLED and self.AFTER_BADGE_WAITLIST_START and self.BEFORE_BADGE_WAITLIST_END

    @property
    def BADGE_WAITLIST_LIMIT_DESC(self):
        from uber.custom_tags import readable_join
        # Human-readable list of how many badges of each type you can sign up for on the waitlist.
        if len(c.WAITLIST_BADGE_TYPES) == 1:
            return f'{list(c.BADGE_WAITLIST_LIMITS.values())[0]} badges'
        else:
            list_badges = []
            for badge_type, limit in c.BADGE_WAITLIST_LIMITS.items():
                list_badges.append(f'{limit} {self.WAITLIST_BADGE_LABELS[badge_type]} badges')
            return readable_join(list_badges)

    @property
    def WAITLIST_BADGE_LABELS(self):
        label_dict = {}
        for badge_type in c.WAITLIST_BADGE_TYPES:
            if badge_type == c.CHILD_BADGE:
                label_dict[badge_type] = 'Under 18'
            elif not c.BADGE_TYPE_PRICES and c.CHILD_BADGE in c.WAITLIST_BADGE_TYPES and badge_type == c.ATTENDEE_BADGE:
                label_dict[badge_type] = 'Adult'
            else:
                label_dict[badge_type] = c.BADGES[badge_type]
        return label_dict

    @property
    def kickin_availability_matrix(self):
        return {getattr(self, level + "_LEVEL"): getattr(self, level + "_AVAILABLE")
                for level in self.KICKIN_LEVELS}
    
    @property
    def kickin_stock_matrix(self):
        return {getattr(self, level + "_LEVEL"): getattr(self, level + "_STOCK", None)
                for level in self.KICKIN_LEVELS}
    
    @property
    def EXTRA_ADDON_STATS(self):
        # Plugins can use this to add basic line items for extra add-on purchases to the stats page
        # Each line item should be a tuple of (desc, count) which will be displayed in a <ul> tag
        return []

    @property
    def PREREG_DONATION_OPTS(self):
        # TODO: Remove this once the admin form is converted to the new form system

        if not self.SHARED_KICKIN_STOCKS:
            return [(amt, desc) for amt, desc in self.DONATION_TIER_OPTS
                    if amt not in self.kickin_availability_matrix or self.kickin_availability_matrix[amt]]

        if self.BEFORE_SHIRT_DEADLINE and not self.SHIRT_AVAILABLE:
            return [(amt, desc) for amt, desc in self.DONATION_TIER_OPTS if amt < self.SHIRT_LEVEL]
        elif self.BEFORE_SUPPORTER_DEADLINE and not self.SUPPORTER_AVAILABLE:
            return [(amt, desc) for amt, desc in self.DONATION_TIER_OPTS if amt < self.SUPPORTER_LEVEL]
        elif self.BEFORE_SUPPORTER_DEADLINE and not self.SEASON_AVAILABLE:
            return [(amt, desc) for amt, desc in self.DONATION_TIER_OPTS if amt < self.SEASON_LEVEL]
        else:
            return self.DONATION_TIER_OPTS

    @property
    def UNAVAILABLE_REG_TYPES(self):
        unavailable_types = []

        if c.GROUPS_ENABLED and c.AFTER_GROUP_PREREG_TAKEDOWN:
            unavailable_types.append(c.PSEUDO_GROUP_BADGE)

        if c.PSEUDO_UNDER_13_BADGE in c.PREREG_BADGE_TYPES and not c.CHILD_BADGE_AVAILABLE:
            unavailable_types.append(c.PSEUDO_UNDER_13_BADGE)

        return unavailable_types

    @property
    def FORMATTED_REG_TYPES(self):
        # Returns a formatted list to help attendees select between different types of registrations,
        # particularly between individual reg, group reg, and a child badge. Note that all values should
        # correspond to a badge type and will change the hidden badge type input on the prereg page.

        reg_type_opts = [{
            'name': "Attendee",
            'desc': "A single registration; you can register more before paying.",
            'value': c.ATTENDEE_BADGE,
            'price': c.BADGE_PRICE,
            }]

        if c.GROUPS_ENABLED and (c.BEFORE_GROUP_PREREG_TAKEDOWN or not c.AT_THE_CON):
            reg_type_opts.append({
                'name': "Group Leader",
                'desc': Markup(f"Register a group of {c.MIN_GROUP_SIZE} people or more at ${c.GROUP_PRICE} per badge."
                               "<br/><br/><span class='form-text'>Please purchase badges for children 12 and under "
                               "separate from your group.</span>"),
                'value': c.PSEUDO_GROUP_BADGE,
                'price': c.GROUP_PRICE,
            })

        if c.PSEUDO_UNDER_13_BADGE in c.PREREG_BADGE_TYPES:
            reg_type_opts.append({
                'name': "12 and Under",
                'desc': Markup(f"Attendees 12 and younger at the start of {c.EVENT_NAME} must be accompanied "
                               "by an adult with a valid Attendee badge. <br/><br/>"
                               "<span class='form-text text-danger'>Price is always half that of the Single "
                               "Attendee badge price. Badges for attendees 5 and younger are free.</span>"),
                'value': c.PSEUDO_UNDER_13_BADGE,
                'price': str(c.BADGE_PRICE - math.ceil(c.BADGE_PRICE / 2)),
            })

        return reg_type_opts

    @request_cached_property
    def SOLD_OUT_MERCH_TIERS(self):
        # Cached per request: one stock snapshot per page. Purchase handlers re-count live before they commit.
        incomplete = self.INCOMPLETE_TIMED_MERCH_TIERS
        return incomplete + [price for price in self._stocked_out_merch_tiers() if price not in incomplete]

    def _stocked_out_merch_tiers(self):
        if not self.SHARED_KICKIN_STOCKS:
            return [price for price, available in self.kickin_availability_matrix.items() if available is False]

        if self.BEFORE_SHIRT_DEADLINE and not self.SHIRT_AVAILABLE:
            return [price for price, name in self.DONATION_TIERS.items() if price >= self.SHIRT_LEVEL]
        elif self.BEFORE_SUPPORTER_DEADLINE and not self.SUPPORTER_AVAILABLE:
            return [price for price, name in self.DONATION_TIERS.items() if price >= self.SUPPORTER_LEVEL]
        elif self.BEFORE_SUPPORTER_DEADLINE and not self.SEASON_AVAILABLE:
            return [price for price, name in self.DONATION_TIERS.items() if price >= self.SEASON_LEVEL]

        return []

    @property
    def INCOMPLETE_TIMED_MERCH_TIERS(self):
        """Return prices of levels with a <level>_start but no [[donation_tier]] label or card. They are not sold."""
        incomplete = []
        for level in self.KICKIN_LEVELS:
            price = getattr(self, level + '_LEVEL')
            if getattr(self, level + '_START', None) and (
                    price not in self.DONATION_TIERS or price not in self.DONATION_TIER_ITEMS):
                incomplete.append(price)
        return incomplete

    def merch_tier_stock(self, price):
        """Return the stock limit for a kick-in level's price, or None when it has none."""
        stock = self.kickin_stock_matrix.get(price)
        if stock is None or str(stock).strip() == '':
            return None
        return int(stock)

    def merch_tier_live_count(self, price, session, exclude_ids=()):
        """Count holders of a kick-in level inside the caller's transaction, uncached.

        Unlike <LEVEL>_COUNT, this sees rows the session has flushed but not committed.
        """
        return self.get_kickin_count(price, session, exclude_ids) + self.get_comped_promo_codes(price, session)

    @property
    def AVAILABLE_MERCH_TIERS(self):
        return sorted([price for price, name in self.DONATION_TIERS.items()
                       if price not in self.SOLD_OUT_MERCH_TIERS and price not in self.NOT_YET_OPEN_MERCH_TIERS])

    @property
    def MERCH_TIER_OPENS(self):
        # Evaluated per request, not at import, so a level opens at its <level>_start without a restart.
        now = uber.utils.localized_now()
        opens = {}
        for level in self.KICKIN_LEVELS:
            start = getattr(self, level + '_START', None)
            if start and now < start:
                opens[getattr(self, level + '_LEVEL')] = start
        return opens

    @property
    def NOT_YET_OPEN_MERCH_TIERS(self):
        # Sold out wins. A release postponed with unavailable_items must not tell attendees it "opens at" a time.
        return [price for price in self.MERCH_TIER_OPENS if price not in self.SOLD_OUT_MERCH_TIERS]

    def merch_opens_phrase(self, opens):
        """Return an opening datetime as attendee copy, e.g. "12:00 PM EDT on October 20"."""
        return f"{opens:%I:%M %p %Z}".lstrip('0') + f" on {opens:%B} {opens.day}"

    def merch_pending_opts(self, values=None):
        """Return card_select pending_opts for every tier not yet open, limited to `values` when given.

        Seconds count from the server's clock at render. The browser adds them to its own clock, so a device
        clock that is wrong does not shift the unlock.
        """
        now = uber.utils.localized_now()
        # One snapshot: a second read of MERCH_TIER_OPENS can miss a tier that opened in between.
        opens_by_price = self.MERCH_TIER_OPENS
        sold_out = self.SOLD_OUT_MERCH_TIERS
        pending = {}
        for price, opens in opens_by_price.items():
            if price in sold_out or (values is not None and price not in values):
                continue
            pending[price] = {
                # Rounded up plus one second, so the browser never unlocks before the server opens.
                'seconds': math.ceil((opens - now).total_seconds()) + 1,
                'label': f"Opens {opens:%b} {opens.day}, " + f"{opens:%I:%M %p %Z}".lstrip('0'),
                'phrase': self.merch_opens_phrase(opens),
            }
        return pending

    def merch_pending_groups(self, pending_opts):
        """Group merch_pending_opts by opening time, earliest first, with tier names in price order."""
        groups = {}
        for price, pending in sorted(pending_opts.items()):
            group = groups.setdefault(pending['seconds'], {'names': [], 'seconds': pending['seconds'],
                                                           'phrase': pending['phrase']})
            group['names'].append(self.DONATION_TIERS[price])
        return [groups[seconds] for seconds in sorted(groups)]

    def merch_keepalive_schedule(self, openings, rng=random):
        """Return the badge page's keepalive plan, in milliseconds from render, or None when every opening is too close.

        `openings` lists seconds from render, one per opening time. Pings every `gap` keep the CherryPy session and
        OIDC refresh token alive until the last opening. One final ping lands 60 to 240 seconds before each
        opening. It checks the login just before opening and refreshes it if the access token has expired. Its jitter
        spreads those refreshes.
        """
        interval = self.MERCH_KEEPALIVE_MINUTES * 60 * 1000
        opens = sorted(seconds * 1000 for seconds in openings)
        finals = sorted(final for final in (int(at - rng.uniform(60, 240) * 1000) for at in opens) if final > 0)
        if not finals:
            return None
        # Browsers fire any setTimeout delay above 2^31-1 ms (24.8 days) at once.
        cap = 24 * 60 * 60 * 1000
        return {
            'gap': [min(int(interval * 0.8), cap), min(int(interval * 1.2), cap)],
            'opens': opens,
            'finals': finals,
            'cap': cap,
            # Retries back off from 15 s, past the seconds a CDN may replay a cached 5xx.
            # The timeout outlasts a 30 s CDN origin wait.
            'retry': 15_000,
            'retries': 3,
            'timeout': 40_000,
        }

    @property
    def FORMATTED_MERCH_TIERS(self):
        # Formats the data from DONATION_TIER_DESCRIPTIONS to match what the 'card_select' form macro expects.

        donation_list = self.DONATION_TIER_DESCRIPTIONS.items()

        donation_list = sorted(donation_list, key=lambda tier: tier[1]['price'])

        merch_tiers = []

        for entry in donation_list:
            tier = entry[1].copy()
            if '|' in tier['description']:
                item_list = tier['description'].split('|')
                formatted_desc = item_list[0]
                for item in item_list[1:]:
                    formatted_desc += "<hr class='m-2'>" + item
                tier['desc'] = Markup(formatted_desc)
            else:
                tier['desc'] = tier['description']

            tier.pop('description', '')
            tier.pop('merch_items', '')

            merch_tiers.append(tier)

        return merch_tiers

    @property
    def PREREG_DONATION_TIERS(self):
        return dict(self.PREREG_DONATION_OPTS)
    
    def get_amount_extra_tax(self, amount_extra):
        if c.MERCH_TAX:
            return amount_extra * (c.MERCH_TAX / 10000)
        return 0

    @property
    def ONE_WEEK_OR_TAKEDOWN_OR_EPOCH(self):
        week_from_now = c.EVENT_TIMEZONE.localize(datetime.combine(date.today() + timedelta(days=7), time(23, 59)))
        return min(week_from_now, c.UBER_TAKEDOWN, c.EPOCH)

    @request_cached_property
    @dynamic
    def AT_THE_DOOR_BADGE_OPTS(self):
        """
        This provides the dropdown on the /registration/register page with its
        list of badges available at-door.  It includes a "Full Weekend Badge"
        if attendee badges are available.  If one-days are enabled, it includes
        either a generic "Single Day Badge" or a list of specific day badges,
        based on the c.PRESELL_ONE_DAYS setting.
        """
        opts = []
        if self.ATTENDEE_BADGE_AVAILABLE:
            opts.append((self.ATTENDEE_BADGE, 'Full Weekend Badge (${})'.format(self.BADGE_PRICE)))
        for badge_type in self.BADGE_TYPE_PRICES:
            if badge_type not in opts:
                opts.append(
                    (badge_type, '{} (${})'.format(self.BADGES[badge_type], self.BADGE_TYPE_PRICES[badge_type])))
            opts.append((self.ATTENDEE_BADGE, 'Standard (${})'.format(self.BADGE_PRICE)))
        if self.ONE_DAYS_ENABLED:
            if self.PRESELL_ONE_DAYS:
                day = max(uber.utils.localized_now(), self.EPOCH)
                while day.date() <= self.ESCHATON.date():
                    day_name = day.strftime('%A')
                    price = self.get_oneday_price(day_name=day_name)
                    badge = getattr(self, day_name.upper())
                    if getattr(self, day_name.upper() + '_AVAILABLE', None):
                        opts.append((badge, day_name + ' Badge (${})'.format(price)))
                    day += timedelta(days=1)
            elif self.ONE_DAY_BADGE_AVAILABLE:
                opts.append((self.ONE_DAY_BADGE, 'Single Day Badge (${})'.format(self.ONEDAY_BADGE_PRICE)))
        return opts

    @property
    def PREREG_AGE_GROUP_OPTS(self):
        return [opt for opt in self.AGE_GROUP_OPTS if opt[0] != self.AGE_UNKNOWN]

    @property
    def NOW_OR_AT_CON(self):
        return c.EPOCH.date() if date.today() <= c.EPOCH.date() else uber.utils.localized_now().date()

    @property
    def AT_OR_POST_CON(self):
        return self.AT_THE_CON or self.POST_CON

    @property
    def PRE_CON(self):
        return not self.AT_OR_POST_CON

    @property
    def FINAL_EMAIL_DEADLINE(self):
        return min(c.UBER_TAKEDOWN, c.EPOCH)

    @property
    def CSRF_TOKEN(self):
        uber.utils.ensure_csrf_token_exists()
        return cherrypy.session.get('csrf_token', '')

    def query_str_without_params(self, remove_keys):
        from urllib.parse import parse_qsl, urlencode
        query = parse_qsl(cherrypy.request.query_string, keep_blank_values=True)

        query = [(key, val) for (key, val) in query if key not in (remove_keys)]
        return urlencode(query)
    
    def query_str_for_search(self, search_term=''):
        # For use in server-side search pages
        # Preserves most existing search terms while removing the search term that's being changed
        return self.query_str_without_params(['message', 'page', search_term])

    @property
    def QUERY_STRING(self):
        return cherrypy.request.query_string

    @property
    def QUERY_STRING_NO_MSG(self):
        return self.query_str_without_params(['message'])

    @property
    def PAGE_PATH(self):
        return cherrypy.request.path_info

    @property
    def PAGE(self):
        return cherrypy.request.path_info.split('/')[-1]
    
    @property
    def INDEXABLE_PAGE_PATHS(self):
        """
        Even if we ban crawlers via robots.txt, if anyone publishes a link to a protected
        page it will end up on Bing, private UUID and all. Instead we want to ban indexing
        via the meta tag for everything except these pages.
        """
        index_pages = ['/landing/', '/landing/index', '/pregistration/form', '/accounts/login']
        if c.TRANSFERABLE_BADGE_TYPES:
            index_pages.append('/preregistration/start_badge_transfer')
        if not c.ATTENDEE_ACCOUNTS_ENABLED:
            index_pages.append('/preregistration/check_if_preregistered')
        return index_pages

    @request_cached_property
    @dynamic
    def ALLOWED_ACCESS_OPTS(self):
        with uber.models.Session() as session:
            return session.current_admin_account().allowed_access_opts

    @request_cached_property
    @dynamic
    def DISALLOWED_ACCESS_OPTS(self):
        return set(self.ACCESS_OPTS).difference(set(self.ALLOWED_ACCESS_OPTS))

    @request_cached_property
    @dynamic
    def CURRENT_ADMIN(self):
        try:
            admin_account_id = cherrypy.session.get('account_id', getattr(cherrypy.request, 'admin_account', None))
            if not admin_account_id:
                return {}  # not an admin; skip the query that could only raise NoResultFound

            from uber.models import Session, AdminAccount, Attendee
            with Session() as session:
                attrs = Attendee.to_dict_default_attrs + ['admin_account', 'assigned_depts', 'logged_in_name']
                admin_attendee = session.query(Attendee).join(Attendee.admin_account) \
                    .filter(AdminAccount.id == admin_account_id) \
                    .options(
                        joinedload(Attendee.admin_account),
                        selectinload(Attendee.assigned_depts)).one()
                admin_attendee_dict = admin_attendee.to_dict(attrs)
                admin_attendee_dict['full_registration_admin'] = admin_attendee.admin_account.full_registration_admin
                return admin_attendee_dict
        except Exception:
            return {}

    @request_cached_property
    @dynamic
    def CURRENT_VOLUNTEER(self):
        try:
            from uber.models import Session, Attendee
            with Session() as session:
                attrs = Attendee.to_dict_default_attrs + ['logged_in_name']
                attendee = session.volunteer_from_id(cherrypy.session.get('staffer_id'))
                data = attendee.to_dict(attrs)
                # to_dict only serializes column attrs cleanly; the shifts
                # page's compliance banner needs these computed properties,
                # so serialize them by hand (violations are model rows).
                data['weighted_hours'] = attendee.weighted_hours
                data['shift_compliance_violations'] = [
                    {'night_date': req.night_date,
                     'required_weighted_hours': req.required_weighted_hours}
                    for req in attendee.shift_compliance_violations]
                return data
        except Exception:
            return {}

    @request_cached_property
    @dynamic
    def CURRENT_KIOSK_SUPERVISOR(self):
        try:
            from uber.models import Session
            with Session() as session:
                admin_account = session.current_supervisor_admin()
                return admin_account.attendee.to_dict()
        except Exception:
            return {}
    
    @request_cached_property
    @dynamic
    def CURRENT_KIOSK_OPERATOR(self):
        try:
            from uber.models import Session
            with Session() as session:
                attendee = session.kiosk_operator_attendee()
                return attendee.to_dict()
        except Exception:
            return {}
        
    @request_cached_property
    @dynamic
    def CURRENT_ATTENDEE_ACCOUNT(self):
        from uber.models import Session
        with Session() as session:
            account = session.current_attendee_account()
        return account
        
    @property
    def LOCAL_ACCOUNTS_DISABLED(self):
        return c.OIDC_ENABLED and not c.SSO_EMAIL_DOMAINS
    
    def get_dept_opts(self, admin_access=False, public=False, has_email=False, include_desc=False):
        from uber.models import Session, Department
        with Session() as session:
            if include_desc:
                query = session.query(Department.id, Department.name, Department.description)
            else:
                query = session.query(Department.id, Department.name)

            if not query.first():
                return [(-1, -1, '')] if include_desc else [(-1, -1)]
            
            if has_email:
                query = query.filter(Department.from_email != '')
            if public:
                query = query.filter(Department.solicits_volunteers == True)

            if admin_access and not self.has_section_or_page_access(full=True):
                admin_memberships = [str(d.department_id) for d in 
                                     session.current_admin_account().attendee.dept_memberships_with_inherent_role]
                query = query.filter(Department.id.in_(admin_memberships))

            return [tuple(info) for info in query.order_by(Department.name)]

    @request_cached_property
    @dynamic
    def DEPARTMENTS(self):
        return dict(self.DEPARTMENT_OPTS)

    @request_cached_property
    @dynamic
    def DEPARTMENT_OPTS(self):
        return self.get_dept_opts()

    @request_cached_property
    @dynamic
    def DEPARTMENT_OPTS_WITH_DESC(self):
        return self.get_dept_opts(include_desc=True)

    @request_cached_property
    @dynamic
    def PUBLIC_DEPARTMENT_OPTS_WITH_DESC(self):
        return [('', 'Anywhere', '')] + self.get_dept_opts(public=True, include_desc=True)

    @request_cached_property
    @dynamic
    def ADMIN_DEPARTMENTS(self):
        return dict(self.ADMIN_DEPARTMENT_OPTS)

    @request_cached_property
    @dynamic
    def ADMIN_DEPARTMENT_OPTS(self):
        return self.get_dept_opts(admin_access=True)

    @request_cached_property
    @dynamic
    def DEFAULT_DEPARTMENT_ID(self):
        return list(c.ADMIN_DEPARTMENTS.keys())[0] if c.ADMIN_DEPARTMENTS else 0

    @property
    def HTTP_METHOD(self):
        return cherrypy.request.method.upper()

    def get_kickin_count(self, kickin_level, session=None, exclude_ids=()):
        from uber.models import Session, Attendee

        def count_kickins(s):
            query = s.query(Attendee).filter_by(amount_extra=kickin_level).filter(
                ~Attendee.badge_status.in_([c.INVALID_GROUP_STATUS, c.INVALID_STATUS,
                                            c.IMPORTED_STATUS, c.REFUNDED_STATUS]))
            if exclude_ids:
                query = query.filter(~Attendee.id.in_(exclude_ids))
            return query.count()

        if session is not None:
            return count_kickins(session)
        with Session() as new_session:
            return count_kickins(new_session)

    def get_shirt_count(self, shirt_enum_key):
        from uber.models import Session, Attendee
        with Session() as session:
            shirt_count = 0

            base_filters = [Attendee.shirt == shirt_enum_key,
                            ~Attendee.badge_status.in_([c.INVALID_GROUP_STATUS, c.INVALID_STATUS,
                                                        c.IMPORTED_STATUS, c.REFUNDED_STATUS])]
            base_query = session.query(Attendee).filter(*base_filters)

            # Paid event shirts
            shirt_count += base_query.filter(Attendee.amount_extra >= c.SHIRT_LEVEL).count()

            if c.SHIRTS_PER_STAFFER > 0:
                staff_event_shirts = session.query(func.sum(Attendee.num_event_shirts)).filter(*base_filters).filter(
                    Attendee.badge_type == c.STAFF_BADGE, Attendee.num_event_shirts != -1).scalar()
                shirt_count += staff_event_shirts or 0

            if c.HOURS_FOR_SHIRT:
                shirt_count += base_query.filter(Attendee.ribbon.contains(c.VOLUNTEER_RIBBON)).count()

        return shirt_count

    @property
    def STAFF_SHIRT_FIELD_ENABLED(self):
        return c.SHIRTS_PER_STAFFER > 0 and c.SHIRT_OPTS != c.STAFF_SHIRT_OPTS

    @property
    def STAFF_GET_EVENT_SHIRTS(self):
        return (c.SHIRTS_PER_STAFFER > 0 and c.STAFF_EVENT_SHIRT_OPTS) or (c.SHIRTS_PER_STAFFER == 0 and c.HOURS_FOR_SHIRT)

    @request_cached_property
    @dynamic
    def SEASON_COUNT(self):
        return self.get_kickin_count(self.SEASON_LEVEL) + self.get_comped_promo_codes(self.SEASON_LEVEL)

    @request_cached_property
    @dynamic
    def SUPPORTER_COUNT(self):
        return self.get_kickin_count(self.SUPPORTER_LEVEL) + self.get_comped_promo_codes(self.SUPPORTER_LEVEL)

    @request_cached_property
    @dynamic
    def SHIRT_COUNT(self):
        return self.get_kickin_count(self.SHIRT_LEVEL) + self.get_comped_promo_codes(self.SHIRT_LEVEL)

    @request_cached_property
    @dynamic
    def BONUS_COUNT(self):
        return self.get_kickin_count(self.BONUS_LEVEL) + self.get_comped_promo_codes(self.BONUS_LEVEL)

    @property
    @dynamic
    def REMAINING_BADGES(self):
        if not c.ATTENDEE_BADGE_AVAILABLE:
            return 0
        return max(0, self.ATTENDEE_BADGE_STOCK - self.get_stock_count('ATTENDEE_BADGE', self.ATTENDEE_BADGE_STOCK))

    @request_cached_property
    @dynamic
    def MENU_FILTERED_BY_ACCESS_LEVELS(self):
        return c.MENU.render_items_filtered_by_current_access()

    @request_cached_property
    @dynamic
    def ACCESS_GROUPS(self):
        return dict(self.ACCESS_GROUP_OPTS)

    @request_cached_property
    @dynamic
    def ACCESS_GROUP_OPTS(self):
        from uber.models import Session, AccessGroup
        with Session() as session:
            query = session.query(AccessGroup).order_by(AccessGroup.name)
            return [(a.id, a.name) for a in query]

    @request_cached_property
    @dynamic
    def ADMIN_ACCESS_SET(self):
        return uber.models.AdminAccount.get_access_set(include_read_only=True)

    @request_cached_property
    @dynamic
    def ADMIN_WRITE_ACCESS_SET(self):
        return uber.models.AdminAccount.get_access_set()
    
    @request_cached_property
    @dynamic
    def ADMIN_FULL_ACCESS_SET(self):
        return uber.models.AdminAccount.get_access_set(full=True)

    @request_cached_property
    @dynamic
    def HAS_HOTEL_LOTTERY_ACCESS(self):
        """True iff the current admin can see the hotel lottery admin area
        at all - either as a global lottery admin (HAS_HOTEL_LOTTERY_ADMIN_ACCESS)
        or as a per-partition owner with at least one PartitionOwner grant.

        Used to gate the cross-section "Hotel" menu entry under People;
        partition owners need a way to reach their dashboard even though
        they don't carry the site-section permission.
        """
        if self.HAS_HOTEL_LOTTERY_ADMIN_ACCESS:
            return True
        try:
            # OIDC logins put the id on the request, not the session.
            account_id = cherrypy.session.get('account_id', getattr(cherrypy.request, 'admin_account', None))
            if not account_id:
                return False
            from uber.hotel.perms import has_any_lottery_access
            with uber.models.Session() as sess:
                return has_any_lottery_access(sess, account_id)
        except Exception:
            return False

    @cached_property
    def ADMIN_PAGES(self):
        public_site_sections, public_pages, pages = self.GETTABLE_SITE_PAGES
        site_sections = cherrypy.tree.apps[c.CHERRYPY_MOUNT_PATH].root

        return {
            section: [opt for opt in dir(getattr(site_sections, section))
                      if opt not in public_pages and not opt.startswith('_')]
            for section in dir(site_sections) if section not in public_site_sections and not section.startswith('_')
        }

    @request_cached_property
    def SITE_MAP(self):
        public_site_sections, public_pages, pages = self.GETTABLE_SITE_PAGES

        accessible_site_sections = defaultdict(list)
        for section in pages:
            accessible_pages = [page for page in pages[section]
                                if c.has_section_or_page_access(page_path=page['path'], include_read_only=True)]
            if accessible_pages:
                accessible_site_sections[section] = accessible_pages

        return sorted(accessible_site_sections.items())

    @cached_property
    def GETTABLE_SITE_PAGES(self):
        """
        Introspects all available pages in the application and returns several data structures for use
        in displaying them.
        Returns:
            public_site_sections (list): a list of site sections that are accessible to the public, e.g.,
                'preregistration'
            public_pages (list): a list of individual pages in non-public site sections that are accessible to the
                public, prepended by their site section; e.g., 'registration_register' for registration/register
            pages (defaultdict(list)): a dictionary with keys corresponding to site sections, each key containing
                a list of key/value pairs for each page inside that section.
                Example:
                    pages['registration'] = [
                        {'name': 'Arbitrary Charge Form', 'path': '/merch_admin/arbitrary_charge_form'},
                        {'name': 'Comments', 'path': '/registration/comments'},
                        {'name': 'Discount', 'path': '/registration/discount'},
                    ]
        """
        public_site_sections = ['static_views', 'public', 'staffing']
        public_pages = []
        site_sections = cherrypy.tree.apps[c.CHERRYPY_MOUNT_PATH].root
        modules = {name: getattr(site_sections, name) for name in dir(site_sections) if not name.startswith('_')}
        pages = defaultdict(list)
        for module_name, module_root in modules.items():
            page_method = getattr(site_sections, module_name)
            if getattr(page_method, 'public', False):
                public_site_sections.append(module_name)
            for name in dir(module_root):
                method = getattr(module_root, name)
                if getattr(page_method, 'public', False):
                    public_pages.append(module_name + "_" + name)
                if getattr(method, 'exposed', False):
                    spec = inspect.getfullargspec(inspect.unwrap(method))
                    has_defaults = len([arg for arg in spec.args[1:] if arg != 'session']) == len(spec.defaults or [])
                    if not getattr(method, 'ajax', False) and (getattr(method, 'site_mappable', False)
                                                               or has_defaults and not spec.varkw) \
                            and not getattr(method, 'not_site_mappable', False):
                        pages[module_name].append({
                            'name': name.replace('_', ' ').title(),
                            'path': '/{}/{}'.format(module_name, name),
                            'is_download': getattr(method, 'site_map_download', False)
                        })
        return public_site_sections, public_pages, pages
    
    def get_signature_by_sender(self, sender):
        from uber.custom_tags import email_only

        config_opt = email_only(sender).split('@')[0]
        signature_key = getattr(self, config_opt.upper(), None)
        if signature_key:
            return self.EMAIL_SIGNATURES.get(signature_key, '')
        return ""
    
    @property
    def RELATED_EMAILS(self):
        # A list of department emails and their other related configured email addresses
        from uber.custom_tags import email_only

        email_dict = {
            c.MARKETPLACE_EMAIL: [c.MARKETPLACE_NOTIFICATIONS_EMAIL],
            c.ART_SHOW_EMAIL: [c.ART_SHOW_NOTIFICATIONS_EMAIL, c.ART_SHOW_BCC_EMAIL],
        }
        email_dict.pop('', '')

        indie_emails = [c.INDIE_SHOWCASE_EMAIL, c.INDIE_ARCADE_EMAIL, c.INDIE_RETRO_EMAIL, c.MIVS_EMAIL]

        for email in indie_emails:
            email_dict[email] = [e for e in indie_emails if e != email]

        # Run email_only on all the keys and values of email_dict and then return it
        return dict(map(lambda x: (email_only(x), list(map(email_only, email_dict[x]))), email_dict))
    
    @request_cached_property
    def DEPTS_BY_SENDER(self):
        # Helps pages display which department is associated with a particular email or fixture
        from uber.models import Session
        from uber.email import EmailService
        with Session() as session:
            depts_by_sender = EmailService.emails_from_depts(session)
        return depts_by_sender


    # =========================
    # indie showcases (mivs, indie arcade, indie retro)
    # =========================

    @property
    def ENABLED_INDIES_STR(self):
        from uber.custom_tags import readable_join
        # Convenience function to list enabled (not necessarily open) applications
        # This only includes apps that use the /showcase/ form, which MITS does not
        list = []
        if c.MIVS_START:
            list.append("the Indie Videogame Showcase (MIVS)")
        if c.INDIE_ARCADE_START:
            list.append("the Indie Arcade")
        if c.INDIE_RETRO_START:
            list.append("Indie Retro")
        return readable_join(list)

    @property
    @dynamic
    def INDIE_SHOWCASE_OPEN(self):
        return self.MIVS_SUBMISSIONS_OPEN or self.INDIE_ARCADE_SUBMISSIONS_OPEN or self.INDIE_RETRO_SUBMISSIONS_OPEN

    @property
    @dynamic
    def MIVS_SUBMISSIONS_OPEN(self):
        return self.MIVS_START and not really_past_mivs_deadline(c.MIVS_DEADLINE) and self.AFTER_MIVS_START

    @property
    @dynamic
    def INDIE_ARCADE_SUBMISSIONS_OPEN(self):
        return self.INDIE_ARCADE_START and self.BEFORE_INDIE_ARCADE_DEADLINE and self.AFTER_INDIE_ARCADE_START
    
    @property
    @dynamic
    def INDIE_RETRO_SUBMISSIONS_OPEN(self):
        return self.INDIE_RETRO_START and self.BEFORE_INDIE_RETRO_DEADLINE and self.AFTER_INDIE_RETRO_START

    @property
    @dynamic
    def MITS_SUBMISSIONS_OPEN(self):
        return self.MITS_START and self.BEFORE_MITS_SUBMISSION_DEADLINE and self.AFTER_MITS_START

    @property
    @dynamic
    def BEFORE_SHOWCASES_OPEN(self):
        if self.MITS_START and self.AFTER_MITS_START:
            return
        if self.MIVS_START and self.AFTER_MIVS_START:
            return
        if self.INDIE_ARCADE_START and self.AFTER_INDIE_ARCADE_START:
            return
        if self.INDIE_RETRO_START and self.AFTER_INDIE_RETRO_START:
            return
        return True
    
    @property
    @dynamic
    def ALL_SHOWCASES_CLOSED(self):
        if self.MITS_START and self.BEFORE_MITS_SUBMISSION_DEADLINE:
            return
        if self.MIVS_START and not really_past_mivs_deadline(c.MIVS_DEADLINE):
            return
        if self.INDIE_ARCADE_START and self.BEFORE_INDIE_ARCADE_DEADLINE:
            return
        if self.INDIE_RETRO_START and self.BEFORE_INDIE_RETRO_DEADLINE:
            return
        return True

    # =========================
    # panels
    # =========================

    @request_cached_property
    @dynamic
    def PANEL_POC_OPTS(self):
        from uber.models import Session, AdminAccount
        with Session() as session:
            return sorted([
                (a.attendee.id, a.attendee.full_name)
                for a in session.query(AdminAccount).options(joinedload(AdminAccount.attendee))
                if 'panels_admin' in a.read_or_write_access_set
            ], key=lambda tup: tup[1], reverse=False)
        
    @request_cached_property
    @dynamic
    def get_panels_id(self):
        from uber.models import Session, Department

        with Session() as session:
            panels_dept = session.query(Department).filter(Department.manages_panels == True, 
                                                           Department.name == "Panels").first()
            if panels_dept:
                return panels_dept.id
            else:
                return c.PANELS

    @request_cached_property
    @dynamic
    def SCHEDULE_LOCATION_OPTS(self):
        from uber.models import Session, EventLocation
        opt_list = []

        with Session() as session:
            event_locations = session.query(EventLocation)

            if not event_locations.count():
                return opt_list

            for location in event_locations:
                opt_list.append((location.id, location.schedule_name))
        
        return opt_list
    
    @request_cached_property
    @dynamic
    def SCHEDULE_LOCATIONS(self):
        return {key: name for key, name in self.SCHEDULE_LOCATION_OPTS}
    
    @request_cached_property
    @dynamic
    def ROOM_TRIE(self):
        def make_room_trie(rooms):
            root = defaultdict(defaultdict)
            for index, (location, description) in enumerate(rooms):
                for word in filter(lambda s: s, re.split(r'\W+', description)):
                    current_dict = root
                    current_dict['__rooms__'][location] = index
                    for letter in word:
                        current_dict = current_dict.setdefault(letter.lower(), defaultdict(defaultdict))
                        current_dict['__rooms__'][location] = index
            return root

        return make_room_trie(c.SCHEDULE_LOCATION_OPTS)

    @request_cached_property
    @dynamic
    def EVENT_DEPTS_OPTS(self):
        from uber.models import Session, Department
        opt_list = []

        with Session() as session:
            event_depts = session.query(Department)

            if not event_depts.count():
                return opt_list

            for dept in event_depts:
                opt_list.append((dept.id, dept.name))
        
        return opt_list
    
    @request_cached_property
    @dynamic
    def EVENT_DEPTS(self):
        return {key: name for key, name in self.EVENT_DEPTS_OPTS}

    @request_cached_property
    @dynamic
    def PANELS_DEPT_OPTS_WITH_DESC(self):
        from uber.models import Session, Department
        opt_list = []

        with Session() as session:
            panel_depts = session.query(Department).filter(Department.manages_panels == True)
            panels = panel_depts.filter(Department.name == "Panels").first()

            if panels:
                opt_list.append((panels.id, panels.name, panels.panels_desc))
            else:
                opt_list.append((str(c.PANELS), "Panels", ''))
            
            if not panel_depts.count():
                return opt_list

            for dept in panel_depts:
                if dept.name != "Panels":
                    opt_list.append((dept.id, dept.name, dept.panels_desc))

        return opt_list
    
    @request_cached_property
    @dynamic
    def PANELS_DEPT_OPTS(self):
        return [(key, name) for key, name, _ in self.PANELS_DEPT_OPTS_WITH_DESC]

    @request_cached_property
    @dynamic
    def PANELS_DEPTS(self):
        return {key: name for key, name, _ in self.PANELS_DEPT_OPTS_WITH_DESC}
    
    @request_cached_property
    @dynamic
    def EMAILLESS_PANEL_DEPTS(self):
        from uber.models import Session, Department
        from uber.custom_tags import email_only

        id_list = [str(c.PANELS)]
        with Session() as session:
            panels_email = email_only(c.PANELS_EMAIL)
            panels_depts_query = session.query(Department).filter(Department.manages_panels == True)
            for dept in panels_depts_query.filter(or_(Department.from_email == '',
                                                      Department.from_email == panels_email)):
                id_list.append(dept.id)
        return id_list

    def __getattr__(self, name):
        if name.split('_')[0] in ['BEFORE', 'AFTER']:
            date_setting = getattr(c, name.split('_', 1)[1])
            if not date_setting:
                return False
            elif name.startswith('BEFORE_'):
                return uber.utils.localized_now() < date_setting
            else:
                return uber.utils.localized_now() > date_setting
        elif name.startswith('HAS_') and name.endswith('_ACCESS'):
            access_name = '_'.join(name.split('_')[1:-1]).lower()

            # No page specified means current page or section
            if access_name == '':
                return self.has_section_or_page_access()
            elif access_name == 'read':
                return self.has_section_or_page_access(include_read_only=True)

            if access_name.startswith('full_'):
                return access_name[5:] in self.ADMIN_FULL_ACCESS_SET
            if access_name.endswith('_read'):
                return access_name[:-5] in self.ADMIN_ACCESS_SET
            return access_name in self.ADMIN_WRITE_ACCESS_SET
        elif name.endswith('_COUNT'):
            item_check = name.rsplit('_', 1)[0]
            badge_type = getattr(self, item_check, None)
            return self.get_badge_count_by_type(badge_type) if badge_type else None
        elif name.endswith('_AVAILABLE'):
            item_check = name.rsplit('_', 1)[0]
            if item_check.lower() in c.UNAVAILABLE_ITEMS:
                return False

            stock_setting = getattr(self, item_check + '_STOCK', None)
            if stock_setting is None:
                # Defaults to unlimited stock for any stock not configured
                return True

            # Only poll the DB if stock is configured
            count_check = self.get_stock_count(item_check, stock_setting)
            if count_check is None:
                # Things with no count are never considered available
                return False
            else:
                return int(count_check) < int(stock_setting)
        elif name.lower() in _config['secret']:
            return _config['secret'][name.lower()]
        else:
            raise AttributeError('no such attribute {}'.format(name))


class AWSSecretFetcher:
    """
    This class manages fetching secrets from AWS. Some secrets only need to be
    fetched once, while others may be re-fetched to refresh tokens.
    """

    def __init__(self):
        self.start_session()

    def start_session(self):
        import boto3

        aws_session = boto3.session.Session(
            aws_access_key_id=c.AWS_ACCESS_KEY,
            aws_secret_access_key=c.AWS_SECRET_KEY
        )

        self.client = aws_session.client(
            service_name=c.AWS_SECRET_SERVICE_NAME,
            region_name=c.AWS_REGION
        )

        self.session_expiration = datetime.now() + timedelta(hours=6)

    def get_secret(self, secret_name):
        import json
        from botocore.exceptions import ClientError

        if not self.client:
            self.start_session()

        try:
            get_secret_value_response = self.client.get_secret_value(
                SecretId=secret_name
            )
        except ClientError as e:
            if e.response['Error']['Code'] == 'DecryptionFailureException':
                # Secrets Manager can't decrypt the protected secret text using the provided KMS key.
                log.error("Retrieving secret error: Wrong KMS key ({}).".format(str(e)))
                return
            elif e.response['Error']['Code'] == 'InternalServiceErrorException':
                # An error occurred on the server side.
                log.error("Retrieving secret error: Server error ({}).".format(str(e)))
                return
            elif e.response['Error']['Code'] == 'InvalidParameterException':
                # You provided an invalid value for a parameter.
                log.error("Retrieving secret error: Invalid parameter ({}).".format(str(e)))
                return
            elif e.response['Error']['Code'] == 'InvalidRequestException':
                # You provided a parameter value that is not valid for the current state of the resource.
                log.error("Retrieving secret error: Invalid parameter ({}).".format(str(e)))
                return
            elif e.response['Error']['Code'] == 'ResourceNotFoundException':
                # We can't find the resource that you asked for.
                log.error("Retrieving secret error: Resource not found ({}).".format(str(e)))
                return
        else:
            # Decrypts secret using the associated KMS key.
            if 'SecretString' in get_secret_value_response:
                secret = json.loads(get_secret_value_response['SecretString'])
            else:
                log.error("Could not retrieve secret from AWS, instead we got: {}".format(str(secret)))
                return

            return secret
        log.error("Could not retrieve secret from AWS. Is the secret name (\"{}\") correct?".format(secret_name))

    def get_all_secrets(self):
        self.get_signnow_secret()

    def get_signnow_secret(self):
        if not c.AWS_SIGNNOW_SECRET_NAME:
            return

        signnow_secret = self.get_secret(c.AWS_SIGNNOW_SECRET_NAME)
        if signnow_secret:
            c.SIGNNOW_CLIENT_ID = signnow_secret.get('CLIENT_ID', '') or c.SIGNNOW_CLIENT_ID
            c.SIGNNOW_CLIENT_SECRET = signnow_secret.get('CLIENT_SECRET', '') or c.SIGNNOW_CLIENT_SECRET
            return signnow_secret

def get_config_files(plugin_name, module_dir):
    config_files_str = os.environ.get(f"{plugin_name.upper()}_CONFIG_FILES", "")
    absolute_config_files = []
    if config_files_str:
        config_files = [pathlib.Path(x) for x in config_files_str.split(";")]
        for path in config_files:
            if path.is_absolute():
                if not path.exists():
                    raise ValueError(f"Config file {path} specified in {plugin_name.upper()}_CONFIG_FILES does not exist!")
                absolute_config_files.append(path)
            else:
                if not (module_dir.parents[0] / path).exists():
                    raise ValueError(f"Config file {module_dir.parents[0] / path} specified in {plugin_name.upper()}_CONFIG_FILES does not exist!")
                absolute_config_files.append(module_dir.parents[0] / path)
    return absolute_config_files

def normalize_name(name):
    return name.replace(".", "_")

def load_section_from_environment(path, section):
    """
    Looks for configuration in environment variables. 
    
    Args:
        path (str): The prefix of the current config section. For example,
            uber.ini:
                [cherrypy]
                server.thread_pool: 10
            would translate to uber_cherrypy_server.thread_pool
        section (configobj.ConfigObj): The section of the configspec to search
            for the current path in.
    """
    config = {}
    for setting in section:
        if setting == "__many__":
            prefix = f"{path}_"
            for envvar in os.environ:
                if envvar.startswith(prefix) and not envvar.split(prefix, 1)[1] in [normalize_name(x) for x in section]:
                    config[envvar.split(prefix, 1)[1]] = os.environ[envvar]
        else:
            if isinstance(section[setting], configobj.Section):
                child_path = f"{path}_{setting}"
                child = load_section_from_environment(child_path, section[setting])
                if child:
                    config[setting] = child
            else:
                name = normalize_name(f"{path}_{setting}")
                if name in os.environ:
                    config[setting] = yaml.safe_load(os.environ.get(normalize_name(name)))
    return config

def parse_config(plugin_name, module_dir):
    specfile = module_dir / 'configspec.ini'
    spec = configobj.ConfigObj(str(specfile), interpolation=False, list_values=False, encoding='utf-8', _inspec=True)

    # to allow more/better interpolations
    root_conf = ['root = "{}"\n'.format(module_dir.parents[0]), 'module_root = "{}"\n'.format(module_dir)]
    temp_config = configobj.ConfigObj(root_conf, interpolation=False, encoding='utf-8')

    for config_path in get_config_files(plugin_name, module_dir):
        # this gracefully handles nonexistent files
        file_config = configobj.ConfigObj(str(config_path), encoding='utf-8', interpolation=False)
        if os.environ.get("LOG_CONFIG", "false").lower() == "true":
            print(f"File config for {plugin_name} from {config_path}")
            print(json.dumps(file_config, indent=2, sort_keys=True))
        temp_config.merge(file_config)

    environment_config = load_section_from_environment(plugin_name, spec)
    if os.environ.get("LOG_CONFIG", "false").lower() == "true":
        print(f"Environment config for {plugin_name}")
        print(json.dumps(environment_config, indent=2, sort_keys=True))
    temp_config.merge(configobj.ConfigObj(environment_config, encoding='utf-8', interpolation=False))

    # combining the merge files to one file helps configspecs with interpolation
    with NamedTemporaryFile(delete=False) as config_outfile:
        temp_config.write(config_outfile)
        temp_name = config_outfile.name

    config = configobj.ConfigObj(temp_name, encoding='utf-8', configspec=spec)

    validation = config.validate(validate.Validator(), preserve_errors=True)
    os.unlink(temp_name)

    if validation is not True:
        raise RuntimeError('configuration validation error(s) (): {!r}'.format(
            configobj.flatten_errors(config, validation))
        )

    return config


def create_hour_opts(start_hour, end_hour, step, prefix=''):
    """
    Takes a start and end hour integer (in 24-hour time) and
    iterates over the range in chunks according to `step`.
    Returns a list of tuples to, e.g., use in dropdown lists.
    """
    opt_list = []
    for index, start_time in enumerate(range(start_hour, end_hour, step), 1):
        start_dt = time(start_time)
        end_time = min(start_time + 2, end_hour)
        end_dt = time(end_time)
        opt_list.append((index,
                         f"{prefix}{start_dt.strftime('%-I%p').lower()}-{end_dt.strftime('%-I%p').lower()}"))
        if end_time == end_hour:
            return opt_list


    

c = Config()
_config = parse_config("uber", pathlib.Path("/app/uber"))  # outside this module, we use the above c global instead of using this directly
db_connection_string = os.environ.get('DB_CONNECTION_STRING')

for conf, val in _config['secret'].items():
    conf_env = os.environ.get(conf.upper())

    if conf_env is not None:
        setattr(c, conf.upper(), conf_env)
    elif conf == "sqlalchemy_url" and db_connection_string is not None:  # Backwards compatibility
        setattr(c, conf.upper(), db_connection_string)
    else:
        setattr(c, conf.upper(), val)

c.SPIN_REST_SECRETS = _config['secret'].get('spin_rest_secrets', '{}')

if c.AWS_SECRET_SERVICE_NAME:
    AWSSecretFetcher().get_all_secrets()

signnow_python_sdk.Config(client_id=c.SIGNNOW_CLIENT_ID,
                          client_secret=c.SIGNNOW_CLIENT_SECRET,
                          environment=c.SIGNNOW_ENV)
signnow_sdk = signnow_python_sdk


def _unrepr(d):
    for opt in d:
        val = d[opt]
        if val in ['True', 'False']:
            d[opt] = ast.literal_eval(val)
        elif isinstance(val, str) and val.isdigit():
            d[opt] = int(val)
        elif isinstance(d[opt], dict):
            _unrepr(d[opt])


_unrepr(_config['appconf'])
c.APPCONF = _config['appconf'].dict()
c.SENTRY = _config['sentry'].dict()
c.HSTS = _config['hsts'].dict()
c.REDISCONF = _config['redis'].dict()
c.REDIS_PREFIX = c.REDISCONF['prefix']
c.REDIS_STORE = redis.Redis(host=c.REDISCONF['host'], port=c.REDISCONF['port'],
                            db=c.REDISCONF['db'], decode_responses=True)

c.BADGE_PRICES = _config['badge_prices']
for _opt, _val in chain(_config.items(), c.BADGE_PRICES.items()):
    if not isinstance(_val, dict) and not hasattr(c, _opt.upper()):
        setattr(c, _opt.upper(), _val)
for _opt, _val in c.BADGE_PRICES['stocks'].items():
    _opt = _opt.upper() + '_STOCK'
    if not hasattr(c, _opt):
        setattr(c, _opt, _val)

c.DATES = {}
c.TIMESTAMP_FORMAT = '%Y-%m-%d %H:%M:%S'
c.DATE_FORMAT = '%Y-%m-%d'
c.EVENT_TIMEZONE = pytz.timezone(c.EVENT_TIMEZONE)
c.make_dates(_config['dates'])

c.DATA_DIRS = {}
c.make_data_dirs(_config['data_dirs'])

if "sqlite" in c.SQLALCHEMY_URL:
    # SQLite does not suport pool_size and max_overflow,
    # so disable them if sqlite is used.
    c.SQLALCHEMY_POOL_SIZE = -1
    c.SQLALCHEMY_MAX_OVERFLOW = -1

# Set database connections to recycle after 10 minutes
c.SQLALCHEMY_POOL_RECYCLE = 3600

c.PRICE_BUMPS = {}
c.PRICE_LIMITS = {}
for _opt, _val in c.BADGE_PRICES['attendee'].items():
    try:
        if ' ' in _opt:
            price_date = c.EVENT_TIMEZONE.localize(datetime.strptime(_opt, '%Y-%m-%d %H%M'))
        else:
            price_date = c.EVENT_TIMEZONE.localize(datetime.strptime(_opt, '%Y-%m-%d'))
    except ValueError:
        c.PRICE_LIMITS[int(_opt)] = _val
    else:
        c.PRICE_BUMPS[price_date] = _val
c.ORDERED_PRICE_LIMITS = sorted([val for key, val in c.PRICE_LIMITS.items()])


# Under certain conditions, we want to completely remove certain payment options from the system.
# However, doing so cleanly also risks an exception being raised if these options are referenced elsewhere in the code
# (i.e., c.STRIPE). So we create an enum val to allow code to check for these variables without exceptions.
if not c.KIOSK_CC_ENABLED and 'stripe' in _config['enums']['door_payment_method']:
    del _config['enums']['door_payment_method']['stripe']
    c.create_enum_val('stripe')

if c.ONLY_PREPAY_AT_DOOR:
    del _config['enums']['door_payment_method']['cash']
    del _config['enums']['door_payment_method']['manual']
    c.create_enum_val('cash')
    c.create_enum_val('manual')

c.make_enums(_config['enums'])

c.make_integer_enums(_config['integer_enums'])

c.BADGE_RANGES = {}
for _badge_type, _range in _config['badge_ranges'].items():
    c.BADGE_RANGES[getattr(c, _badge_type.upper())] = _range

c.BADGE_TYPE_PRICES = {}
for _badge_type, _price in _config['badge_type_prices'].items():
    try:
        c.BADGE_TYPE_PRICES[getattr(c, _badge_type.upper())] = _price
    except AttributeError:
        pass

orig_discount_opts = c.DISCOUNT_ON_OPTS.copy()
current_idx = len(orig_discount_opts) - 1

if c.BADGE_TYPE_PRICES:
    for key in c.BADGE_TYPE_PRICES:
        c.DISCOUNT_ON_OPTS.insert(current_idx, (key, c.BADGES[key] + " Upgrade"))
        current_idx += 1

if len(c.DONATION_TIERS) > 1:
    for price, name in c.DONATION_TIERS.items():
        if price > 0:
            c.DISCOUNT_ON_OPTS.insert(current_idx, (price, name + " Merch"))
            current_idx += 1

c.DISCOUNT_ONS = dict(c.DISCOUNT_ON_OPTS)

c.MAX_BADGE_TYPE_UPGRADE = sorted(c.BADGE_TYPE_PRICES, key=c.BADGE_TYPE_PRICES.get,
                                  reverse=True)[0] if c.BADGE_TYPE_PRICES else None

c.make_enum('age_group', OrderedDict([(name, section['desc']) for name, section in _config['age_groups'].items()]))
c.AGE_GROUP_CONFIGS = {}
for _name, _section in _config['age_groups'].items():
    _val = getattr(c, _name.upper())
    c.AGE_GROUP_CONFIGS[_val] = dict(_section.dict(), val=_val)
c.AGE_GROUP_OPTS = [(key, value['desc']) for key,value in c.AGE_GROUP_CONFIGS.items()]

c.RECEIPT_DEPT_CATEGORIES = {}
for _name, _val in _config['enums']['receipt_item_dept'].items():
    _val = getattr(c, _name.upper())
    c.RECEIPT_DEPT_CATEGORIES[_val] = {getattr(c, key.upper()): val for key, val in _config['enums'][_name].items()}

c.TABLE_PRICES = defaultdict(lambda: _config['table_prices']['default_price'],
                             {int(k): v for k, v in _config['table_prices'].items() if k != 'default_price'})

# Let admins remove door payment methods by making their label blank
c.DOOR_PAYMENT_METHOD_OPTS = [opt for opt in c.DOOR_PAYMENT_METHOD_OPTS if opt[1]]
c.DOOR_PAYMENT_METHODS = {key: val for key, val in c.DOOR_PAYMENT_METHODS.items() if val}

c.TERMINAL_ID_TABLE = {k.lower().replace('-', ''): v for k, v in _config['secret']['terminal_ids'].items()}

c.SHIFTLESS_DEPTS = {getattr(c, dept.upper()) for dept in c.SHIFTLESS_DEPTS}
c.DEPT_MEMBERSHIP_SYNC = dict(_config['dept_membership_sync'])
c.PREASSIGNED_BADGE_TYPES = [getattr(c, badge_type.upper()) for badge_type in c.PREASSIGNED_BADGE_TYPES]
c.DEFAULT_COMPED_BADGE_TYPES = [getattr(c, badge_type.upper()) for badge_type in c.DEFAULT_COMPED_BADGE_TYPES]
c.TRANSFERABLE_BADGE_TYPES = [getattr(c, badge_type.upper()) for badge_type in c.TRANSFERABLE_BADGE_TYPES]
c.ONSITE_CONTACTLESS_BADGE_TYPES = [getattr(c, badge_type.upper()) for badge_type in c.ONSITE_CONTACTLESS_BADGE_TYPES]

c.MIVS_CHECKLIST = _config['mivs_checklist']
for key, val in c.MIVS_CHECKLIST.items():
    val['deadline'] = c.EVENT_TIMEZONE.localize(datetime.strptime(val['deadline'] + ' 23:59', '%Y-%m-%d %H:%M'))
    if val['start']:
        val['start'] = c.EVENT_TIMEZONE.localize(datetime.strptime(val['start'] + ' 23:59', '%Y-%m-%d %H:%M'))
    showcases = val['showcases']
    val['showcases'] = [getattr(c, label.upper()) for label in showcases]

c.DEPT_HEAD_CHECKLIST = {key: val for key, val in _config['dept_head_checklist'].items() if val['deadline']}

c.CON_LENGTH = int((c.ESCHATON - c.EPOCH).total_seconds() // 3600)
c.START_TIME_OPTS = [
    (dt, dt.strftime('%I %p %a')) for dt in (c.EPOCH + timedelta(hours=i) for i in range(c.CON_LENGTH))]

if not c.SHIFTS_EPOCH:
    c.SHIFTS_EPOCH = c.EPOCH - timedelta(days=5)
if not c.SHIFTS_ESCHATON:
    c.SHIFTS_ESCHATON = c.ESCHATON + timedelta(days=1, hours=23)

c.JOB_DAYS = {}
c.JOB_DAY_OPTS = []
_day = c.SHIFTS_EPOCH
while _day.date() != c.SHIFTS_ESCHATON.date():
    c.JOB_DAYS[int(_day.strftime('%Y%m%d'))] = _day.strftime('%A %-m/%d')
    c.JOB_DAY_OPTS.append((int(_day.strftime('%Y%m%d')), _day.strftime('%A %-m/%d')))
    _day += timedelta(days=1)

c.CON_TOTAL_DAYS = -(-(int((c.SHIFTS_ESCHATON - c.SHIFTS_EPOCH).total_seconds() // 3600)) // 24)
c.PANEL_STRICT_LENGTH_OPTS = [opt for opt in c.PANEL_LENGTH_OPTS if opt != c.OTHER]

c.EVENT_YEAR = c.EPOCH.strftime('%Y')
c.EVENT_DATE = c.EPOCH.strftime('%b %Y')
c.EVENT_NAME_AND_YEAR = c.EVENT_NAME + (' {}'.format(c.EVENT_YEAR) if c.EVENT_YEAR else '')
c.EVENT_MONTH = c.EPOCH.strftime('%B')
c.EVENT_START_DAY = int(c.EPOCH.strftime('%d')) % 100
c.EVENT_END_DAY = int(c.ESCHATON.strftime('%d')) % 100

c.DAYS = sorted({(dt.strftime('%Y-%m-%d'), dt.strftime('%a')) for dt, desc in c.START_TIME_OPTS})
c.HOURS = ['{:02}'.format(i) for i in range(24)]
c.MINUTES = ['{:02}'.format(i) for i in range(60)]

c.DAYS_OF_WEEK = {'Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'}
if c.ONE_DAYS_ENABLED and c.PRESELL_ONE_DAYS:
    _day = c.EPOCH.date()
    while _day <= c.ESCHATON.date():
        _name = _day.strftime('%A')
        _val = c.create_enum_val(_name)
        c.BADGES[_val] = _name
        c.BADGE_OPTS.append((_val, _name))
        c.BADGE_VARS.append(_name.upper())
        c.BADGE_RANGES[_val] = c.BADGE_RANGES[c.ONE_DAY_BADGE]
        if c.ONE_DAY_BADGE in c.TRANSFERABLE_BADGE_TYPES:
            c.TRANSFERABLE_BADGE_TYPES.append(_val)
        if c.ONE_DAY_BADGE in c.PREASSIGNED_BADGE_TYPES:
            c.PREASSIGNED_BADGE_TYPES.append(_val)
        _day += timedelta(days=1)

c.COUNTRY_OPTS = []
for country in list(pycountry.countries):
    insert_idx = None
    country_name = country.name if "Taiwan" not in country.name else "Taiwan"
    country_dict = country.__dict__['_fields']
    alt_spellings = [val for val in map(lambda x: country_dict.get(x), ['alpha_2', 'common_name']) if val]
    if country_name == 'United States':
        alt_spellings.extend(["USA", "United States of America"])
        insert_idx = 0
    elif country_name == 'United Kingdom':
        alt_spellings.extend(["Great Britain", "England", "UK", "Wales", "Scotland", "Northern Ireland"])
        insert_idx = 2
    elif country_name == 'Canada':
        insert_idx = 1

    opt = {'value': country_name, 'label': country_name, 'alt_spellings': " ".join(alt_spellings)}
    if insert_idx is not None:
        c.COUNTRY_OPTS.insert(insert_idx, opt)
    else:
        c.COUNTRY_OPTS.append(opt)

c.REGION_OPTS_US = sorted([{'value': region.name, 'label': region.name, 'alt_spellings': region.code[2:]
      } for region in list(pycountry.subdivisions.get(country_code='US'))], key=lambda x: x['label'])
c.REGION_OPTS_CANADA = sorted([{'value': region.name, 'label': region.name, 'alt_spellings': region.code[2:]
      } for region in list(pycountry.subdivisions.get(country_code='CA'))], key=lambda x: x['label'])

c.MAX_BADGE = max(xs[1] for xs in c.BADGE_RANGES.values())

c.JOB_PAGE_OPTS = (
    ('index', 'Calendar View'),
    ('signups', 'Signups View'),
    ('staffers', 'Staffer Summary'),
)
c.WEIGHT_OPTS = (
    ('0.5', 'x0.5'),
    ('1.0', 'x1.0'),
    ('1.5', 'x1.5'),
    ('2.0', 'x2.0'),
)
c.JOB_DEFAULTS = ['name', 'description', 'duration', 'slots', 'weight', 'visibility', 'required_roles_ids', 'extra15']

c.PREREG_SHIRT_OPTS = sorted(c.PREREG_SHIRT_OPTS if c.PREREG_SHIRT_OPTS else c.SHIRT_OPTS)[1:]
c.PREREG_SHIRTS = {key: val for key, val in c.PREREG_SHIRT_OPTS}
c.STAFF_SHIRT_OPTS = sorted(c.STAFF_SHIRT_OPTS if len(c.STAFF_SHIRT_OPTS) > 1 else c.SHIRT_OPTS)
c.SHIRT_OPTS = sorted(c.SHIRT_OPTS)
shirt_label_lookup = {val: key for key, val in c.SHIRT_OPTS}
c.SHIRT_SIZE_STOCKS = {shirt_label_lookup[val]: key for key, val in c.SHIRT_STOCK_OPTS}
c.WAITLIST_BADGE_TYPE_NAMES = sorted(c.WAITLIST_BADGE_TYPE_NAMES, key=lambda x: x == 'child_badge')
c.WAITLIST_BADGE_TYPES = [getattr(c, badge_type_name.upper()) for badge_type_name in c.WAITLIST_BADGE_TYPE_NAMES]

from uber.custom_tags import format_currency
if c.MERCH_TAX and c.INCLUDE_MERCH_TAX:
    new_opts = []
    for amt, desc in c.DONATION_TIER_OPTS:
        total = amt + c.get_amount_extra_tax(amt)
        new_opts.append((amt, f'+ {format_currency(total)}: {desc}' if amt else desc))
    c.DONATION_TIER_OPTS = new_opts
else:
    c.DONATION_TIER_OPTS = [(amt, '+ ${}: {}'.format(amt, desc) if amt else desc) for amt, desc in c.DONATION_TIER_OPTS]

c.DONATION_TIER_ITEMS = {}
c.STANDALONE_DONATION_TIERS = set()
c.DONATION_TIER_DESCRIPTIONS = _config.get('donation_tier_descriptions', {})
for _ident, _tier in list(c.DONATION_TIER_DESCRIPTIONS.items()):
    _matches = [amt for amt, name in c.DONATION_TIERS.items() if name == _tier['name']]
    if len(_matches) != 1:
        # Keeping the entry would reuse `price` from the previous entry or the DISCOUNT_ON_OPTS loop above.
        # Its items, card and standalone flag would then attach to the wrong tier.
        log.warning(f"Ignoring [donation_tier_descriptions] entry '{_ident}': name '{_tier['name']}' "
                    f"matches {len(_matches)} [[donation_tier]] labels, expected exactly 1")
        del c.DONATION_TIER_DESCRIPTIONS[_ident]
        continue
    [price] = _matches

    if price and c.MERCH_TAX and c.INCLUDE_MERCH_TAX:
        total = price + c.get_amount_extra_tax(price)
        _tier['price'] = total
    else:
        _tier['price'] = price

    _tier['value'] = price
    if price:  # ignore the $0 kickin level
        c.DONATION_TIER_ITEMS[price] = _tier['merch_items'] or _tier['description'].split('|')
        if _tier.get('standalone'):
            c.STANDALONE_DONATION_TIERS.add(price)

c.STORE_ITEM_NAMES = [desc for val, desc in c.STORE_PRICE_OPTS]
c.FEE_ITEM_NAMES = [desc for val, desc in c.FEE_PRICE_OPTS]

c.WRISTBAND_COLORS = defaultdict(lambda: c.WRISTBAND_COLORS[c.DEFAULT_WRISTBAND], c.WRISTBAND_COLORS)

c.SAME_NUMBER_REPEATED = r'^(\d)\1+$'

c.HOTEL_LOTTERY = _config.get('hotel_lottery', {})

# Ranking options for the optional "selection priorities" step. Built from the
# [hotel_lottery] [[priorities]] config; each entry becomes a (key, info) pair
# the Ranking widget can render. Only used when HOTEL_LOTTERY_PRIORITIES_ENABLED.
c.HOTEL_LOTTERY_PRIORITIES_OPTS = [
    (key, {
        'name': item.get('name', key),
        'description': item.get('description', ''),
        'footnote': item.get('footnote', ''),
    })
    for key, item in c.HOTEL_LOTTERY.get('priorities', {}).items()
    if isinstance(item, dict)
]

# How rooms are paid for, built from [hotel_lottery] [[payment_types]].
# RoomAssignment.payment_type stores the section name, so export_name can be
# changed freely. Look up with c.HOTEL_PAYMENT_TYPES.get() and fall back to the
# raw key, otherwise a renamed section blanks the display instead of showing
# that the row is orphaned.
c.HOTEL_PAYMENT_TYPES = {
    key: {
        'name': item.get('name', '') or key,
        'export_name': item.get('export_name', ''),
        'require_cc': item.get('require_cc', True),
        'event_pays_parking': item.get('event_pays_parking', False),
    }
    for key, item in c.HOTEL_LOTTERY.get('payment_types', {}).items()
    if isinstance(item, dict)
}

c.HOTEL_PAYMENT_TYPE_OPTS = [(key, item['name']) for key, item in c.HOTEL_PAYMENT_TYPES.items()]

# The payment types that oblige the guest to guarantee the room with a card.
# Both RoomAssignment.require_cc and its SQL expression read this one list.
c.HOTEL_PAYMENT_TYPES_REQUIRING_CC = [
    key for key, item in c.HOTEL_PAYMENT_TYPES.items() if item['require_cc']]

c.HOTEL_PAYMENT_TYPES_WITH_PARKING = [
    key for key, item in c.HOTEL_PAYMENT_TYPES.items() if item['event_pays_parking']]

c.DEFAULT_HOTEL_PAYMENT_TYPE = 'credit_card' if 'credit_card' in c.HOTEL_PAYMENT_TYPES else (
    c.HOTEL_PAYMENT_TYPE_OPTS[0][0] if c.HOTEL_PAYMENT_TYPE_OPTS else '')

c.HOTEL_LOTTERY_AWARD_STATUSES = [c.PROCESSED, c.AWARDED, c.SECURED]

# RoomAssignment statuses that still hold inventory - the canonical "live
# room" predicate used by capacity math, exports, and the attendee-facing
# rooms views. Prefer RoomAssignment.is_live / Attendee.active_room_assignments
# over spelling this list out at call sites.
c.HOTEL_LIVE_ASSIGNMENT_STATUSES = [c.ASSIGNED, c.SECURED]

# Allows 0-9, a-z, A-Z, and a handful of punctuation characters
c.VALID_BADGE_PRINTED_CHARS = r'[a-zA-Z0-9!"#$%&\'()*+,\-\./:;<=>?@\[\\\]^_`\{|\}~ "]'
c.EVENT_QR_ID = c.EVENT_QR_ID or c.EVENT_NAME_AND_YEAR.replace(' ', '_').lower()
c.update_name_problems()

try:
    _items = sorted([int(step), url] for step, url in _config['volunteer_checklist'].items() if url)
except ValueError:
    log.error('[volunteer_checklist] config options must have integer option names')
    raise
else:
    c.VOLUNTEER_CHECKLIST = [url for step, url in _items]

if not c.AUTHORIZENET_LOGIN_ID:
    import stripe
    stripe.api_key = c.STRIPE_SECRET_KEY


# plugins can use this to append paths which will be included as <script> tags, e.g. if a plugin
# appends '../static/foo.js' to this list, that adds <script src="../static/foo.js"></script> to
# all of the pages on the site except for preregistration pages (for performance)
c.JAVASCRIPT_INCLUDES = []

# If receiving static content from a CDN, define a dictionary of strings where the key is the
# relative URL of the resource (e.g., theme/prereg.css) and the value is the hash for that resource
c.STATIC_HASH_LIST = {}

if not c.ALLOW_SHARED_TABLES:
    c.DEALER_STATUS_OPTS = [(key, val) for key, val in c.DEALER_STATUS_OPTS if key != c.SHARED]
dealer_status_label_lookup = {val: key for key, val in c.DEALER_STATUS_OPTS}
c.DEALER_EDITABLE_STATUSES = [dealer_status_label_lookup[name] for name in c.DEALER_EDITABLE_STATUS_LIST]
c.DEALER_CANCELLABLE_STATUSES = [dealer_status_label_lookup[name] for name in c.DEALER_CANCELLABLE_STATUS_LIST]
c.DEALER_ACCEPTED_STATUSES = [c.APPROVED, c.SHARED] if c.ALLOW_SHARED_TABLES else [c.APPROVED]


# A list of models that have properties defined for exporting for Guidebook
c.GUIDEBOOK_MODELS = [
    ('GuestGroup_guest', 'Guest'),
    ('GuestGroup_arena', 'Arena'),
    ('GuestGroup_band', 'Band'),
    ('GuestGroup_sidestage', 'Side Stage'),
    ('MITSGame', 'MITS'),
    ('IndieGame', 'MIVS'),
    ('Group_dealer', 'Marketplace'),
]


# A list of properties that we will check for when export for Guidebook
# and the column headings Guidebook expects for them
c.GUIDEBOOK_PROPERTIES = [
    ('guidebook_name', 'Name'),
    ('guidebook_subtitle', 'Sub-Title (i.e. Location, Table/Booth, or Title/Sponsorship Level)'),
    ('guidebook_desc', 'Description (Optional)'),
    ('guidebook_location', 'Location/Room'),
    ('guidebook_header', 'Image (Optional)'),
    ('guidebook_thumbnail', 'Thumbnail (Optional)'),
]


# =============================
# hotel
# =============================

c.NIGHT_NAMES = [name.lower() for name in c.NIGHT_VARS]
c.NIGHT_DISPLAY_ORDER = [getattr(c, night.upper()) for night in c.NIGHT_DISPLAY_ORDER]

c.NIGHT_DATES = {c.ESCHATON.strftime('%A'): c.ESCHATON.date()}

c.CORE_NIGHTS = []
_day = c.EPOCH
while _day.date() != c.ESCHATON.date():
    c.NIGHT_DATES[_day.strftime('%A')] = _day.date()
    c.CORE_NIGHTS.append(getattr(c, _day.strftime('%A').upper()))
    _day += timedelta(days=1)

for _before in range(1, 4):
    _day = c.EPOCH.date() - timedelta(days=_before)
    c.NIGHT_DATES[_day.strftime('%A')] = _day

c.SETUP_NIGHTS = c.NIGHT_DISPLAY_ORDER[:c.NIGHT_DISPLAY_ORDER.index(c.CORE_NIGHTS[0])]
c.TEARDOWN_NIGHTS = c.NIGHT_DISPLAY_ORDER[1 + c.NIGHT_DISPLAY_ORDER.index(c.CORE_NIGHTS[-1]):]

for _attr in ['CORE_NIGHT', 'SETUP_NIGHT', 'TEARDOWN_NIGHT']:
    setattr(c, _attr + '_NAMES', [c.NIGHTS[night] for night in getattr(c, _attr + 'S')])


# =============================
# mivs
# =============================

c.MIVS_CODES_REQUIRING_INSTRUCTIONS = [
    getattr(c, code_type.upper()) for code_type in c.MIVS_CODES_REQUIRING_INSTRUCTIONS]

# c.MIVS_JUDGE_GENRE* should be the same as c.MIVS_GENRE* but with a c.MIVS_ALL_GENRES option
_mivs_all_genres_desc = 'All genres'
c.create_enum_val('mivs_all_genres')
c.make_enum('mivs_judge_genre', _config['enums']['mivs_genre'])
c.MIVS_JUDGE_GENRES[c.MIVS_ALL_GENRES] = _mivs_all_genres_desc
c.MIVS_JUDGE_GENRE_OPTS.insert(0, (c.MIVS_ALL_GENRES, _mivs_all_genres_desc))

c.MIVS_PROBLEM_STATUSES = {getattr(c, status.upper()) for status in c.MIVS_PROBLEM_STATUSES.split(',')}

c.FINAL_MIVS_GAME_STATUSES = [c.ACCEPTED, c.WAITLISTED, c.DECLINED, c.CANCELLED]

# used for computing the difference between the "drop-dead deadline" and the "soft deadline"
if c.MIVS_START:
    c.SOFT_MIVS_JUDGING_DEADLINE = c.MIVS_JUDGING_DEADLINE - timedelta(days=7)


# =============================
# mits
# =============================

# The number of steps to the MITS application process.  Since changing this requires a code change
# anyway (in order to add another step), this is hard-coded here rather than being a config option.
c.MITS_APPLICATION_STEPS = 4

c.MITS_DESC_BY_AGE = {age: c.MITS_AGE_DESCRIPTIONS[age] for age in c.MITS_AGES}

# =============================
# panels
# =============================

c.PANEL_SCHEDULE_DAYS = math.ceil((c.PANELS_ESCHATON - c.PANELS_EPOCH.replace(hour=0)).total_seconds() / 86400)
c.PANEL_SCHEDULE_LENGTH = int((c.PANELS_ESCHATON - c.PANELS_EPOCH).total_seconds() // 3600)
c.EVENT_START_TIME_OPTS = [(dt, dt.strftime('%I %p %a') if not dt.minute else dt.strftime('%I:%M %a'))
                           for dt in [c.EPOCH + timedelta(minutes=i * 30) for i in range(c.PANEL_SCHEDULE_LENGTH)]]
c.EVENT_DURATION_OPTS = [(i, '%.1f hour%s' % (i/2, 's' if i != 2 else '')) for i in range(1, 19)]
c.EVENT_BOOKED = {'colspan': 0}
c.EVENT_OPEN = {'colspan': 1}

c.PRESENTATION_OPTS.sort(key=lambda tup: 'zzz' if tup[0] == c.OTHER else tup[1])
with contextlib.suppress(Exception):
    c.PANEL_LENGTH_OPTS.sort(key=lambda tup: 'zzz' if tup[0] == c.OTHER else int(tup[1].split(' ')[0]))


# =============================
# guests
# =============================

c.ROCK_ISLAND_GROUPS = [getattr(c, group.upper()) for group in c.ROCK_ISLAND_GROUPS if group or group.strip()]

# A list of checklist items for display on the guest group admin page
c.GUEST_CHECKLIST_ITEMS = [
    {'name': 'bio', 'header': 'Announcement Info Provided'},
    {'name': 'performer_badges', 'header': 'Performer Badges'},
    {'name': 'panel', 'header': 'Panel'},
    {'name': 'autograph'},
    {'name': 'info', 'header': 'Agreement Completed'},
    {'name': 'merch', 'header': 'Merch'},
    {'name': 'interview'},
    {'name': 'mc', 'header': 'MC'},
    {'name': 'stage_plot', 'header': 'Stage Plans', 'is_link': True},
    {'name': 'rehearsal'},
    {'name': 'taxes', 'header': 'Payment Info Uploaded', 'is_link': True},
    {'name': 'badges', 'header': 'Badges Claimed'},
    {'name': 'hospitality'},
    {'name': 'travel_plans'},
    {'name': 'charity', 'header': 'Charity'},
    {'name': 'media_request'},
]

# Generate the possible template prefixes per step
for item in c.GUEST_CHECKLIST_ITEMS:
    item['deadline_template'] = ['guest_checklist/', item['name'] + '_deadline.html']


c.GUEST_MERCH_CHECKIN_TIMES = []
wed_checkins = create_hour_opts(*c.ROCK_ISLAND_CHECKIN_HOURS[:2], 2, prefix="Wednesday ")
thu_checkins = create_hour_opts(*c.ROCK_ISLAND_CHECKIN_HOURS[2:], 2, prefix="Thursday ")
for index, opt in enumerate(wed_checkins + thu_checkins, 1):
    c.GUEST_MERCH_CHECKIN_TIMES.append((index, opt[1]))
c.GUEST_MERCH_CHECKOUT_TIMES = create_hour_opts(*c.ROCK_ISLAND_CHECKOUT_HOURS, 2, prefix="Sunday ")
c.GUEST_MERCH_CHECKIN_TIMES.append((c.OTHER, "Other (please explain arrival/departure plans below)"))
c.GUEST_MERCH_CHECKOUT_TIMES.append((c.OTHER, "Other (please explain arrival/departure plans below)"))


c.SAML_SETTINGS = {}
if c.SAML_SP_SETTINGS["privateKey"]:
    sp_settings = {
            "entityId": c.URL_BASE + "/saml/metadata",
            "assertionConsumerService": {
                "url": c.URL_BASE + "/saml/acs",
                "binding": "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
            },
            "singleLogoutService": {
                "url": c.URL_BASE + "/saml/logout",
                "binding": "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect"
            },
            "NameIDFormat": "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress",
            "x509cert": c.SAML_SP_SETTINGS["x509cert"],
            "privateKey": c.SAML_SP_SETTINGS["privateKey"]
        }
    c.SAML_SETTINGS["idp"] = c.SAML_IDP_SETTINGS
    c.SAML_SETTINGS["sp"] = sp_settings
    if c.DEV_BOX:
        c.SAML_SETTINGS["debug"] = True
    else:
        c.SAML_SETTINGS["strict"] = True
