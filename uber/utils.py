import base64
import bcrypt
import cherrypy
import importlib
import math
import os
import phonenumbers
import unicodedata
import random
import re
import string
import textwrap
import traceback
import uber
import urllib
import logging
import warnings
import six

from collections import defaultdict, OrderedDict
from collections.abc import Iterable, Mapping, Sized
from datetime import date, datetime, timedelta, timezone
from glob import glob
from os.path import basename
from rpctools.jsonrpc import ServerProxy
from urllib.parse import urlparse, urljoin
from uuid import UUID, uuid4
from phonenumbers import PhoneNumberFormat
from pytz import UTC
from sqlalchemy import func, or_, cast, literal, select, DateTime
from sqlalchemy.orm import aliased, make_transient, selectinload
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from uber.config import c, _config, signnow_sdk, threadlocal
from uber.errors import CSRFException, HTTPRedirect
log = logging.getLogger(__name__)


# ======================================================================
# String manipulation
# ======================================================================

def readable_join(xs, conjunction='and', sep=','):
    """
    Accepts a list of strings and separates them with commas as grammatically
    appropriate with a conjunction before the final entry. For example:

    >>> readable_join(['foo'])
    'foo'
    >>> readable_join(['foo', 'bar'])
    'foo and bar'
    >>> readable_join(['foo', 'bar', 'baz'])
    'foo, bar, and baz'
    >>> readable_join(['foo', 'bar', 'baz'], 'or')
    'foo, bar, or baz'
    >>> readable_join(['foo', 'bar', 'baz'], 'but never')
    'foo, bar, but never baz'

    """
    if len(xs) > 1:
        xs = list(xs)
        xs[-1] = conjunction + ' ' + xs[-1]
    return (sep + ' ' if len(xs) > 2 else ' ').join(xs)

def filename_extension(s):
    """
    Extract the extension portion of a filename, lowercased.
    """
    return s.split('.')[-1].lower()


def filename_safe(s):
    """
    Adapted from https://gist.github.com/seanh/93666

    Take a string and return a valid filename constructed from the
    string. Uses a whitelist approach: any characters not present in
    valid_chars are removed. Also spaces are replaced with underscores.

    Note:
        This method may produce invalid filenames such as
        ``, `.`, or `..`. When using this method on unknown data,
        consider prepending a date string like '2009_01_15_19_46_32_',
        and appending a file extension like '.txt', to avoid the
        potential of generating an invalid filename.

    """
    valid_chars = '-_.() {}{}'.format(string.ascii_letters, string.digits)
    filename = ''.join(c for c in s if c in valid_chars)
    return filename.replace(' ', '_')


def mask_string(s, mask_char='*', min_unmask=1, max_unmask=2):
    """
    Masks the trailing portion of the given string with asterisks.

    The number of unmasked characters will never be less than
    `min_unmask` or greater than `max_unmask`. Within those bounds, the
    number of unmasked characters always be smaller than half the
    length of `s`.

    Example::

        >>> for i in range(0, 12):
        ...     mask('A' * i, min_unmask=1, max_unmask=4)
        ... ''
        ... 'A'
        ... 'A*'
        ... 'A**'
        ... 'A***'
        ... 'AA***'
        ... 'AA****'
        ... 'AAA****'
        ... 'AAA*****'
        ... 'AAAA*****'
        ... 'AAAA******'
        ... 'AAAA*******'
        >>>

    Arguments:
        s (str): The string to be masked.
        mask_char (str): The character that should be used as the mask.
            Defaults to an asterisk "*".
        min_unmask (int): Defines the minimum number of characters that
            are allowed to be unmasked. If the length of `s` is less
            than or equal to `min_unmask`, then `s` is returned
            unmodified. Defaults to 1.
        max_unmask (int): Defines the maximum number of characters that
            are allowed to be unmasked. Defaults to 2.

    Returns:
        str: A copy of `s` with a portion of the string masked
            by `mask_char`.

    """
    s_len = len(s)
    if s_len <= min_unmask:
        return s
    elif s_len <= (2 * max_unmask):
        unmask = max(min_unmask, math.ceil(s_len / 2) - 1)
        return s[:unmask] + (mask_char * (s_len - unmask))
    return s[:max_unmask] + (mask_char * (s_len - max_unmask))


def normalize_newlines(text):
    """
    Replaces instances of "\r\n" and "\r" with "\n" in the given string.
    """
    if text:
        return re.sub(r'\r\n|\r|\n', '\n', str(text))
    else:
        return ''


def normalize_email(email, split_address=False):
    from email_validator import validate_email
    if not email:
        return '', '' if split_address else ''
    
    response = validate_email(email, check_deliverability=False)
    if split_address:
        return response.local_part, response.domain
    return response.normalized


def normalize_email_legacy(email):
    # We're trialing a new way to normalize email for attendee accounts
    # This is for attendee records themselves
    return email.strip().lower().replace('.', '')


def convert_to_absolute_url(relative_uber_page_url):
    """
    In ubersystem, we always use relative url's of the form
    "../{some_site_section}/{somepage}" or
    "/{c.PATH}/{some_site_section}/{somepage}". We use relative URLs so that no
    matter what proxy server we are behind on the web, it always works.

    We normally avoid using absolute URLs at all costs, but sometimes
    it's needed when creating URLs for use with emails or CSV exports.
    In that case, we need to take a relative URL and turn it into
    an absolute URL.

    Note:
        Do not use this function unless you absolutely need to, instead
        use relative URLs as much as possible.
    """

    if not relative_uber_page_url:
        return ''

    if relative_uber_page_url.startswith('../'):
        return urljoin(c.URL_BASE + '/', relative_uber_page_url[3:])

    if relative_uber_page_url.startswith(c.PATH):
        return urljoin(c.URL_ROOT, relative_uber_page_url)

    if relative_uber_page_url.startswith(c.URL_BASE):
        return relative_uber_page_url

    raise ValueError("relative url MUST start with '../' or '{}'".format(c.PATH))


def make_url(s):
    """
    Prepends "http://" to a string, if it doesn't already start with it.
    """
    return ('http://' + s) if s and not s.startswith('http') else s


def url_domain(url):
    """
    Extract the domain portion of a URL.

    Note:
        Omits "www.", but does not omit other subdomains.

    """
    url = url.strip().replace('//', '/')
    url = re.sub(r'^https?:/', '', url)
    url = re.sub(r'^www\.', '', url)
    return url.split('/', 1)[0].strip('@#?=. ')


def extract_urls(text):
    """
    Extract all URLs from a block of text and returns them in a list.
    Designed for use with attendee-submitted URLs, e.g., URLs inside
    seller application fields.

    This is a simplified version of https://stackoverflow.com/a/50790119.
    We don't look for IP addresses of any kind, and we assume that
    attendees put whitespace after each URL so we can match complex
    resources paths with a wide variety of characters.
    """
    if not text:
        return

    regex = (r"\b((?:https?:\/\/)?(?:(?:www\.)?(?:[\da-z\.-]+)\.(?:[a-z]{2,6}))"
             r"(?::[0-9]{1,4}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5])?(?:\/\S*)*\/?)\b")
    return re.findall(regex, text, re.IGNORECASE)


def create_valid_user_supplied_redirect_url(url, default_url):
    """
    Create a valid redirect from user-supplied data.

    If there is invalid data, or a security issue is detected, then
    ignore and redirect to the homepage.

    Ignores cross-site redirects that aren't for local pages, i.e. if
    an attacker passes in something like:
    "original_location=https://badsite.com/stuff/".

    Args:
        url (str): User-supplied URL that is requested as a redirect.
        default_url (str): The URL we should use if there's an issue
            with `url`.

    Returns:
        str: A secure and valid URL that we allow for redirects.

    """
    parsed_url = urlparse(url)
    security_issue = parsed_url.scheme or parsed_url.netloc

    if not url or 'login' in url or security_issue:
        return default_url

    url = url.removeprefix(c.PATH)

    return url


def redirect_with_params(base, **params):
    """Build a redirect URL with each query value individually URL-quoted,
    for passing to HTTPRedirect as a single pre-formatted string.

    The HTTPRedirect footgun, documented once here: HTTPRedirect quotes
    each ``{}`` substitution *as a whole*, so passing a pre-built
    ``id=X&attendee_id=Y`` (or a full URL) as one substitution emits
    ``id%3DX%26attendee_id%3DY`` - the ``?``/``&``/``=`` get
    percent-encoded and CherryPy parses a single garbled query param.
    The fix is to build the final URL ourselves, quoting only the
    values, and raise ``HTTPRedirect(redirect_with_params(...))`` with
    no further substitution.

    Details:
      * ``base`` may already contain a query string; params are appended
        with ``&`` in that case.
      * Params with empty/None values are skipped entirely.
      * Params appear in keyword order - callers conventionally put
        ``message`` last.
      * Any stray ``{``/``}`` (e.g. from a malformed client-supplied
        return URL) are doubled so HTTPRedirect's str.format pass
        leaves them intact instead of blowing up.
    """
    from urllib.parse import quote
    parts = ['{}={}'.format(name, quote(str(value)))
             for name, value in params.items()
             if value is not None and value != '']
    url = base
    if parts:
        url += ('&' if '?' in base else '?') + '&'.join(parts)
    return url.replace('{', '{{').replace('}', '}}')


def get_origin_ip():
    # Discards any proxy IPs included in X-Forwarded-For to return just the origin IP
    ip_address = cherrypy.request.headers.get('X-Forwarded-For', cherrypy.request.remote.ip)
    if ip_address:
        ip_list = ip_address.split(',')
        return ip_list[0]


def normalize_phone(phone_number, country='US'):
    return phonenumbers.format_number(
        phonenumbers.parse(phone_number, country),
        PhoneNumberFormat.E164)


RE_NONWORD = re.compile(r'[\W_]+')
def slugify(s):
    """Convert a string into a URL-friendly slug."""
    if not s: return ''
    
    # Normalize to decompose unicode characters (e.g., 'ñ' -> 'n' + '~')
    s = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode('ascii')
    return RE_NONWORD.sub('-', s).lower().strip('-')
    
    
RE_WHITESPACE_GROUP = re.compile(r'(\s+)', re.M | re.U)
def camel(s, sep='_', lower_initial=False, upper_segments=None,
          preserve_upper=False):
    """
    Convert underscore_separated string (aka snake_case) to CamelCase.

    Works on full sentences as well as individual words:

    >>> camel("hello_world!")
    'HelloWorld!'
    >>> camel("Totally works as_expected, even_with_whitespace!")
    'Totally Works AsExpected, EvenWithWhitespace!'

    Args:
        sep (string, optional): Delineates segments of `s` that will be
            CamelCased. Defaults to an underscore "_".

            For example, if you want to CamelCase a dash separated word:

            >>> camel("xml-http-request", sep="-")
            'XmlHttpRequest'

        lower_initial (bool, int, or list, optional): If True, the initial
            character of each camelCased word will be lowercase. If False, the
            initial character of each CamelCased word will be uppercase.
            Defaults to False:

            >>> camel("http_request http_response")
            'HttpRequest HttpResponse'
            >>> camel("http_request http_response", lower_initial=True)
            'httpRequest httpResponse'

            Optionally, `lower_initial` can be an int or a list of ints,
            indicating which individual segments of each CamelCased word
            should start with a lowercase. Supports negative numbers to index
            segments from the right:

            >>> camel("xml_http_request", lower_initial=0)
            'xmlHttpRequest'
            >>> camel("xml_http_request", lower_initial=-1)
            'XmlHttprequest'
            >>> camel("xml_http_request", lower_initial=[0, 1])
            'xmlhttpRequest'

        upper_segments (int or list, optional): Indicates which segments of
           CamelCased words should be fully uppercased, instead of just
           capitalizing the first letter.

           Can be an int, indicating a single segment, or a list of ints,
           indicating multiple segments. Supports negative numbers to index
           segments from the right.

           `upper_segments` is helpful when dealing with acronyms:

            >>> camel("tcp_socket_id", upper_segments=0)
            'TCPSocketId'
            >>> camel("tcp_socket_id", upper_segments=[0, -1])
            'TCPSocketID'
            >>> camel("tcp_socket_id", upper_segments=[0, -1], lower_initial=1)
            'TCPsocketID'

        preserve_upper (bool): If True, existing uppercase characters will
            not be automatically lowercased. Defaults to False.

            >>> camel("xml_HTTP_reQuest")
            'XmlHttpRequest'
            >>> camel("xml_HTTP_reQuest", preserve_upper=True)
            'XmlHTTPReQuest'

    Returns:
        str: CamelCased version of `s`.

    """
    if isinstance(lower_initial, bool):
        lower_initial = [0] if lower_initial else []
    else:
        lower_initial = listify(lower_initial)
    upper_segments = listify(upper_segments)
    result = []
    for word in RE_WHITESPACE_GROUP.split(s):
        segments = [segment for segment in word.split(sep) if segment]
        count = len(segments)
        for i, segment in enumerate(segments):
            upper = i in upper_segments or (i - count) in upper_segments
            lower = i in lower_initial or (i - count) in lower_initial
            if upper and lower:
                if preserve_upper:
                    segment = segment[0] + segment[1:].upper()
                else:
                    segment = segment[0].lower() + segment[1:].upper()
            elif upper:
                segment = segment.upper()
            elif lower:
                if not preserve_upper:
                    segment = segment.lower()
            elif preserve_upper:
                segment = segment[0].upper() + segment[1:]
            else:
                segment = segment[0].upper() + segment[1:].lower()
            result.append(segment)

    return "".join(result)

# ======================================================================
# Collection functions
# ======================================================================
    
# We probably shouldn't do this ever. We should type inputs more strongly.
# This is here to maintain compatibility with pockets.listify
def listify(x):
    """
    Wraps `x` in a list if it isn't one already. 
    Preserves None as an empty list.
    """
    warnings.warn("ensure_list is deprecated.", stacklevel=2)
    if x is None:
        return []
    
    if isinstance(x, list):
        return x
    
    # Handle other common sequences (tuples, sets) by converting them
    if isinstance(x, (tuple, set)):
        return list(x)
    
    # Treat strings, dicts, and scalars as single items
    return [x]

def groupify(items, keys, val_key=None):
    """
    Groups a list of items into nested OrderedDicts based on the given keys.

    Note:
        On Python 2.6 the return value will use regular dicts instead of
        OrderedDicts.

    >>> from json import dumps
    >>>
    >>> class Reminder:
    ...   def __init__(self, when, where, what):
    ...     self.when = when
    ...     self.where = where
    ...     self.what = what
    ...   def __repr__(self):
    ...     return 'Reminder({0.when}, {0.where}, {0.what})'.format(self)
    ...
    >>> reminders = [
    ...   Reminder('Fri', 'Home', 'Eat cereal'),
    ...   Reminder('Fri', 'Work', 'Feed Ivan'),
    ...   Reminder('Sat', 'Home', 'Sleep in'),
    ...   Reminder('Sat', 'Home', 'Play Zelda'),
    ...   Reminder('Sun', 'Home', 'Sleep in'),
    ...   Reminder('Sun', 'Work', 'Reset database')]
    >>>
    >>> print(dumps(groupify(reminders, None),
    ...             indent=2,
    ...             sort_keys=True,
    ...             default=repr)) # doctest: +NORMALIZE_WHITESPACE
    [
      "Reminder(Fri, Home, Eat cereal)",
      "Reminder(Fri, Work, Feed Ivan)",
      "Reminder(Sat, Home, Sleep in)",
      "Reminder(Sat, Home, Play Zelda)",
      "Reminder(Sun, Home, Sleep in)",
      "Reminder(Sun, Work, Reset database)"
    ]
    >>>
    >>> print(dumps(groupify(reminders, 'when'),
    ...             indent=2,
    ...             sort_keys=True,
    ...             default=repr)) # doctest: +NORMALIZE_WHITESPACE
    {
      "Fri": [
        "Reminder(Fri, Home, Eat cereal)",
        "Reminder(Fri, Work, Feed Ivan)"
      ],
      "Sat": [
        "Reminder(Sat, Home, Sleep in)",
        "Reminder(Sat, Home, Play Zelda)"
      ],
      "Sun": [
        "Reminder(Sun, Home, Sleep in)",
        "Reminder(Sun, Work, Reset database)"
      ]
    }
    >>>
    >>> print(dumps(groupify(reminders, ['when', 'where']),
    ...             indent=2,
    ...             sort_keys=True,
    ...             default=repr)) # doctest: +NORMALIZE_WHITESPACE
    {
      "Fri": {
        "Home": [
          "Reminder(Fri, Home, Eat cereal)"
        ],
        "Work": [
          "Reminder(Fri, Work, Feed Ivan)"
        ]
      },
      "Sat": {
        "Home": [
          "Reminder(Sat, Home, Sleep in)",
          "Reminder(Sat, Home, Play Zelda)"
        ]
      },
      "Sun": {
        "Home": [
          "Reminder(Sun, Home, Sleep in)"
        ],
        "Work": [
          "Reminder(Sun, Work, Reset database)"
        ]
      }
    }
    >>>
    >>> print(dumps(groupify(reminders, ['when', 'where'], 'what'),
    ...             indent=2,
    ...             sort_keys=True)) # doctest: +NORMALIZE_WHITESPACE
    {
      "Fri": {
        "Home": [
          "Eat cereal"
        ],
        "Work": [
          "Feed Ivan"
        ]
      },
      "Sat": {
        "Home": [
          "Sleep in",
          "Play Zelda"
        ]
      },
      "Sun": {
        "Home": [
          "Sleep in"
        ],
        "Work": [
          "Reset database"
        ]
      }
    }
    >>>
    >>> print(dumps(groupify(reminders,
    ...                      lambda r: '{0.when} - {0.where}'.format(r),
    ...                      'what'),
    ...             indent=2,
    ...             sort_keys=True)) # doctest: +NORMALIZE_WHITESPACE
    {
      "Fri - Home": [
        "Eat cereal"
      ],
      "Fri - Work": [
        "Feed Ivan"
      ],
      "Sat - Home": [
        "Sleep in",
        "Play Zelda"
      ],
      "Sun - Home": [
        "Sleep in"
      ],
      "Sun - Work": [
        "Reset database"
      ]
    }

    Args:
        items (list): The list of items to arrange in groups.
        keys (str|callable|list): The key or keys that should be used to group
            `items`. If multiple keys are given, then each will correspond to
            an additional level of nesting in the order they are given.
        val_key (str|callable): A key or callable used to generate the leaf
            values in the nested OrderedDicts. If `val_key` is `None`, then
            the item itself is used. Defaults to `None`.

    Returns:
        OrderedDict: Nested OrderedDicts with `items` grouped by `keys`.

    """
    warnings.warn("groupify is deprecated.", stacklevel=2)
    if not keys:
        return items
    keys = listify(keys)
    last_key = keys[-1]
    is_callable = callable(val_key)
    groupified = dict()
    for item in items:
        current = groupified
        for key in keys:
            attr = key(item) if callable(key) else getattr(item, key)
            if attr not in current:
                current[attr] = [] if key is last_key else dict()
            current = current[attr]
        if val_key:
            value = val_key(item) if is_callable else getattr(item, val_key)
        else:
            value = item
        current.append(value)
    return groupified

def is_listy(x):
    """
    Return True if `x` is "listy", i.e. a list-like object.

    "Listy" is defined as a sized iterable which is neither a map nor a string:

    >>> is_listy(['a', 'b'])
    True
    >>> is_listy(set())
    True
    >>> is_listy(iter(['a', 'b']))
    False
    >>> is_listy({'a': 'b'})
    False
    >>> is_listy('a regular string')
    False

    Note:
        Iterables and generators fail the "listy" test because they
        are not sized.

    Args:
        x (any value): The object to test.

    Returns:
        bool: True if `x` is "listy", False otherwise.

    """
    return (
        isinstance(x, Sized)
        and isinstance(x, Iterable)
        and not isinstance(x, (Mapping, type(b"")))
        and not isinstance(x, six.string_types)
    )

# ======================================================================
# Datetime functions
# ======================================================================

def localized_now():
    """
    Returns datetime.now() but localized to the event's timezone.
    """
    return datetime.now(c.EVENT_TIMEZONE)


def localize_datetime(dt):
    """
    Converts `dt` to the event's timezone.
    """
    # 1. If the datetime is naive (no timezone), assume it is UTC first
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(c.EVENT_TIMEZONE)


def hour_day_format(dt):
    """
    Accepts a datetime object and returns a formatted string showing
    only the localized day and hour, e.g "7pm Thu" or "10am Sun".
    """
    hour = dt.astimezone(c.EVENT_TIMEZONE).strftime('%I%p ').strip('0').lower()
    day = dt.astimezone(c.EVENT_TIMEZONE).strftime('%a')
    return hour + day


def evening_datetime(dt):
    """
    Returns a datetime object for 5pm on the day specified by `dt`.
    """
    dt = dt.replace(microsecond=0)
    dt_min = datetime.min.replace(tzinfo=dt.tzinfo)
    secs = (dt - dt_min).total_seconds()
    nearest_secs = timedelta(days=1).total_seconds()
    total_delta_secs = secs % nearest_secs
    delta_days = total_delta_secs // 86400  # (60 * 60 * 24)
    delta_secs = total_delta_secs % 86400.0  # (60 * 60 * 24)
    return dt - timedelta(days=delta_days, seconds=delta_secs)  + timedelta(hours=17)


def noon_datetime(dt):
    """
    Returns a datetime object for noon on the day given by `dt`.
    """
    dt = dt.replace(microsecond=0)
    dt_min = datetime.min.replace(tzinfo=dt.tzinfo)
    secs = (dt - dt_min).total_seconds()
    nearest_secs = timedelta(days=1).total_seconds()
    total_delta_secs = secs % nearest_secs
    delta_days = total_delta_secs // 86400  # (60 * 60 * 24)
    delta_secs = total_delta_secs % 86400.0  # (60 * 60 * 24)
    return dt - timedelta(days=delta_days, seconds=delta_secs)  + timedelta(hours=12)


def get_age_from_birthday(birthdate, today=None):
    """
    Determines a person's age in the US.

    DO NOT use this to find other timespans, like the duration of an
    event. This function does not calculate a fully accurate timespan
    between two datetimes. This function assumes that a person's age
    begins at zero, and increments when `today.day == birthdate.day`.
    This will not be accurate for cultures which calculate age
    differently than the US, such as Korea.

    Args:
        birthdate: A date, should be earlier than the second parameter
        today:  Optional, age will be found as of this date

    Returns: An integer indicating the age.

    """
    from uber.models import Attendee

    if not today:
        today = date.today()

    birthdate_col = Attendee.__table__.columns.get('birthdate')

    if isinstance(birthdate, six.string_types):
        birthdate = Attendee.coerce_column_data(Attendee, birthdate_col, birthdate)

    if isinstance(today, six.string_types):
        today = Attendee.coerce_column_data(Attendee, birthdate_col, today)

    if isinstance(birthdate, six.string_types) or isinstance(today, six.string_types):
        log.error(f"get_age_from_birthday called with malformed birthdate ({birthdate}) or today ({today}) value")
        return

    # int(True) == 1 and int(False) == 0
    upcoming_birthday = int(
        (today.month, today.day) < (birthdate.month, birthdate.day))
    return today.year - birthdate.year - upcoming_birthday


def get_age_conf_from_birthday(birthdate, today=None):
    """
    Combines get_age_from_birthday with our age configuration groups
    to allow easy access to age-related config when doing validations.
    """
    if not birthdate:
        return c.AGE_GROUP_CONFIGS[c.AGE_UNKNOWN]

    age = get_age_from_birthday(birthdate, today)

    for val, age_group in c.AGE_GROUP_CONFIGS.items():
        if val != c.AGE_UNKNOWN and age_group['min_age'] <= age <= age_group['max_age']:
            return age_group

    return c.AGE_GROUP_CONFIGS[c.AGE_UNKNOWN]


def date_trunc_day(dt):
    dt_correct_time = func.timezone(c.EVENT_TIMEZONE.zone, func.timezone('UTC', dt))
    return func.date_trunc(literal('day'), dt_correct_time)


def load_locations_from_config(session):
    from uber.models import EventLocation

    existing_location = session.query(EventLocation).first()
    if existing_location:
        return

    for _, name in c.EVENT_LOCATION_OPTS:
        name_room = re.match(r'^(.*) \((.*?)\)$', name)
        if name_room:
            new_location = EventLocation(name=name_room[1], room=name_room[2])
        else:
            new_location = EventLocation(name=name)
        session.add(new_location)
    session.commit()


class DateBase:
    _when_dateformat = '%m/%d'

    @staticmethod
    def now():
        # This exists so we can patch this in unit tests
        return localized_now()

    @property
    def active_after(self):
        return None

    @property
    def active_before(self):
        return None


class after(DateBase):
    """
    Returns true if today is anytime after a deadline.

    :param: deadline - datetime of the deadline

    Examples:
        after(c.POSITRON_BEAM_DEADLINE)() - True if it's after c.POSITRON_BEAM_DEADLINE
    """
    def __init__(self, deadline):
        self.deadline = deadline

    def __call__(self):
        return bool(self.deadline) and self.now() > self.deadline

    @property
    def active_after(self):
        return self.deadline

    @property
    def active_when(self):
        return 'after {}'.format(self.deadline.strftime(self._when_dateformat)) if self.deadline else ''


class before(DateBase):
    """
    Returns true if today is anytime before a deadline.

    :param: deadline - datetime of the deadline

    Examples:
        before(c.POSITRON_BEAM_DEADLINE)() - True if it's before c.POSITRON_BEAM_DEADLINE
    """
    def __init__(self, deadline):
        self.deadline = deadline

    def __call__(self):
        return bool(self.deadline) and self.now() < self.deadline

    @property
    def active_before(self):
        return self.deadline

    @property
    def active_when(self):
        return 'before {}'.format(self.deadline.strftime(self._when_dateformat)) if self.deadline else ''


class days_after(DateBase):
    """
    Returns true if today is at least a certain number of days after a deadline.

    :param: days - number of days after deadline to start
    :param: deadline - datetime of the deadline

    Examples:
        days_after(6, c.TRANSPORTER_ROOM_DEADLINE)() - True if it's at least 6 days after c.TRANSPORTER_ROOM_DEADLINE
    """
    def __init__(self, days, deadline):
        if days is None:
            days = 0

        if days < 0:
            raise ValueError("'days' parameter must be >= 0. days={}".format(days))

        self.starting_date = None if not deadline else deadline + timedelta(days=days)

    def __call__(self):
        return bool(self.starting_date) and (self.now() > self.starting_date)

    @property
    def active_after(self):
        return self.starting_date

    @property
    def active_when(self):
        return 'after {}'.format(self.starting_date.strftime(self._when_dateformat)) if self.starting_date else ''


class days_before(DateBase):
    """
    Returns true if today is # days before a deadline.

    :param: days - number of days before deadline to start
    :param: deadline - datetime of the deadline
    :param: until - (optional) number of days prior to deadline to end (default: 0)

    Examples:
        days_before(45, c.POSITRON_BEAM_DEADLINE)() - True if it's 45 days before c.POSITRON_BEAM_DEADLINE
        days_before(10, c.WARP_COIL_DEADLINE, 2)() - True if it's between 10 and 2 days before c.WARP_COIL_DEADLINE
    """
    def __init__(self, days, deadline, until=None):
        if days <= 0:
            raise ValueError("'days' parameter must be > 0. days={}".format(days))

        if until and days <= until:
            raise ValueError("'days' parameter must be less than 'until'. days={}, until={}".format(days, until))

        self.days, self.deadline, self.until = days, deadline, until

        if deadline:
            self.starting_date = self.deadline - timedelta(days=self.days)
            self.ending_date = deadline if not until else (deadline - timedelta(days=until))
            assert self.starting_date < self.ending_date
        else:
            self.starting_date = None
            self.ending_date = None

    def __call__(self):
        if not self.deadline:
            return False

        return self.starting_date < self.now() < self.ending_date

    @property
    def active_after(self):
        return self.starting_date

    @property
    def active_before(self):
        return self.ending_date

    @property
    def active_when(self):
        if not self.deadline:
            return ''

        start_txt = self.starting_date.strftime(self._when_dateformat)
        end_txt = self.ending_date.strftime(self._when_dateformat)

        return 'between {} and {}'.format(start_txt, end_txt)


class days_between(DateBase):
    """
    Returns true if today is between two deadlines, with optional values for days before and after each deadline.

    :param: days - number of days before deadline to start
    :param: deadline - datetime of the deadline
    :param: until - (optional) number of days prior to deadline to end (default: 0)

    Examples:
        days_between((14, c.POSITRON_BEAM_DEADLINE), (5, c.EPOCH))():
            True if it's 14 days before c.POSITRON_BEAM_DEADLINE and 5 days before c.EPOCH
        days_between((c.WARP_COIL_DEADLINE, 5), c.EPOCH)():
            True if it's 5 days after c.WARP_COIL_DEADLINE up to c.EPOCH
    """
    def __init__(self, first_deadline_tuple, second_deadline_tuple):
        self.errors = []

        self.starting_date = self.process_deadline_tuple(first_deadline_tuple)
        self.ending_date = self.process_deadline_tuple(second_deadline_tuple)

        if self.errors:
            raise ValueError(f"{' '.join(self.errors)} Please use the following format: "
                             "optional days_before(int), deadline(datetime), optional days_after(int). "
                             "Note that you cannot set both days_before and days_after.")

        assert self.starting_date < self.ending_date

    def process_deadline_tuple(self, deadline_tuple):
        days_before, deadline, days_after = None, None, None

        try:
            first_val, second_val = deadline_tuple
            if isinstance(first_val, int) and isinstance(second_val, int):
                self.errors.append(f"Couldn't find a deadline in the tuple: {deadline_tuple}.")
                return
            elif isinstance(first_val, int):
                days_before, deadline, days_after = first_val, second_val, 0
            elif isinstance(second_val, int):
                days_before, deadline, days_after = 0, first_val, second_val
            else:
                self.errors.append(f"Malformed tuple: {deadline_tuple}.")
                return
        except TypeError:
            days_before, deadline, days_after = 0, deadline_tuple, 0

        if days_before:
            return deadline - timedelta(days=days_before)
        else:
            return deadline + timedelta(days=days_after)

    def __call__(self):
        if not self.starting_date or not self.ending_date:
            return False

        return self.starting_date < self.now() < self.ending_date

    @property
    def active_after(self):
        return self.starting_date

    @property
    def active_before(self):
        return self.ending_date

    @property
    def active_when(self):
        if not self.starting_date or not self.ending_date:
            return ''

        start_txt = self.starting_date.strftime(self._when_dateformat)
        end_txt = self.ending_date.strftime(self._when_dateformat)

        return 'between {} and {}'.format(start_txt, end_txt)


# ======================================================================
# Security
# ======================================================================

def check(model, *, prereg=False):
    """
    Runs all default validations against the supplied model instance.

    Args:
        model (sqlalchemy.Model): A single model instance.
        prereg (bool): True if this is an ephemeral model used in the
            preregistration workflow.

    Returns:
        str: None for success, or a failure message if validation fails.
    """
    errors = []
    for field, name in model.required:
        if not getattr(model, field) or not str(getattr(model, field)).strip():
            errors.append(name + ' is a required field')

    validations = [uber.model_checks.validation.validations]
    prereg_validations = [uber.model_checks.prereg_validation.validations] if prereg else []
    for v in validations + prereg_validations:
        for validator in v[model.__class__.__name__].values():
            message = validator(model)
            if message:
                if isinstance(message, tuple):
                    message = message[1]
                errors.append(message)
    return "ERROR: " + "<br>".join(errors) if errors else None


def check_all(models, *, prereg=False):
    """
    Runs all default validations against multiple model instances.

    Args:
        models (list): A single model instance or a list of instances.
        prereg (bool): True if this is an ephemeral model used in the
            preregistration workflow.

    Returns:
        str: None for success, or the first failure message encountered.
    """
    models = listify(models) if models else []
    for model in models:
        message = check(model, prereg=prereg)
        if message:
            return message


def check_pii_consent(params, attendee=None):
    """
    Checks that the "pii_consent" field was passed up in the POST params if consent is needed.

    Returns:
        Empty string if "pii_consent" was given or not needed, or an error message otherwise.
    """
    if cherrypy.request.method == 'POST':
        has_pii_consent = params.get('pii_consent') == '1'
        needs_pii_consent = not attendee or attendee.needs_pii_consent
        if needs_pii_consent and not has_pii_consent:
            return 'You must agree to allow us to store your personal information in order to register.'
    return ''


class GuidebookUtils():
    IMAGE_FLAGS = ('guidebook_header', 'guidebook_thumbnail')

    @classmethod
    def check_guidebook_image_filetype(cls, pic):
        if pic.filename.split('.')[-1].lower() not in c.GUIDEBOOK_ALLOWED_IMAGE_TYPES:
            return f'Image {pic.filename} is not one of the allowed extensions: '\
                f'{readable_join(c.GUIDEBOOK_ALLOWED_IMAGE_TYPES)}.'
        return ''

    @classmethod
    def parse_guidebook_model(cls, selected_model=''):
        from uber.models import Session, Event
        if selected_model == 'schedule':
            return Event

        model = selected_model.split('_')[0] if '_' in selected_model else selected_model
        return Session.resolve_model(model)

    @classmethod
    def get_guidebook_models(cls, session, selected_model=''):
        from uber.models import File, GuestBio, GuestGroup

        model_cls = cls.parse_guidebook_model(selected_model)
        model_query = session.query(model_cls)
        last_sync = cls.cast_jsonb_to_datetime(model_cls.last_synced['guidebook'])
        stale_filters = [model_cls.last_synced['guidebook'] == None,
                        last_sync < model_cls.last_updated]

        # Uncorrelated subqueries let Postgres evaluate the image check once instead of scanning file per row.
        synced = aliased(model_cls)
        synced_at = cls.cast_jsonb_to_datetime(synced.last_synced['guidebook'])
        flagged_newer = [or_(*[File.flags[flag].astext == 'true' for flag in cls.IMAGE_FLAGS]),
                         File.last_updated > synced_at]
        stale_filters.append(model_cls.id.in_(
            select(synced.id).join(File, File.fk_id == synced.id).where(*flagged_newer)))
        if model_cls is GuestGroup:
            # The event plugin attaches guest images to the bio, and a bio edit leaves the group's last_updated alone.
            stale_filters.append(GuestGroup.bio.has(GuestBio.last_updated > last_sync))
            stale_filters.append(model_cls.id.in_(
                select(synced.id).join(GuestBio, GuestBio.guest_id == synced.id)
                .join(File, File.fk_id == GuestBio.id).where(*flagged_newer)))

        if '_band' in selected_model:
            model_query = model_query.filter_by(group_type=c.BAND)
        elif '_guest' in selected_model:
            model_query = model_query.filter_by(group_type=c.GUEST)
        elif '_arena' in selected_model:
            model_query = model_query.filter_by(group_type=c.ARENA)
        elif '_sidestage' in selected_model:
            model_query = model_query.filter_by(group_type=c.SIDE_STAGE)
        elif '_dealer' in selected_model:
            model_query = model_query.filter(model_cls.status.in_([c.APPROVED])).filter_by(is_dealer=True)
        elif 'IndieGame' in selected_model:
            model_query = model_query.filter_by(has_been_accepted=True)
        elif 'MITSGame' in selected_model:
            model_query = model_query.filter_by(has_been_accepted=True)
            
        return model_query, stale_filters

    LIST_CATEGORY_MODELS = {
        'guest': 'GuestGroup_guest',
        'arena': 'GuestGroup_arena',
        'band': 'GuestGroup_band',
        'sidestage': 'GuestGroup_sidestage',
        'mits': 'MITSGame',
        'mivs': 'IndieGame',
        'indie_arcade': 'IndieGame',
        'indie_retro': 'IndieGame',
        'dealer': 'Group_dealer',
    }

    @classmethod
    def guidebook_category(cls, selected_model, model):
        """Returns the LIST_CATEGORY_MODELS key for a record loaded under `selected_model`."""
        if selected_model == 'IndieGame':
            return {c.MIVS: 'mivs', c.INDIE_ARCADE: 'indie_arcade', c.INDIE_RETRO: 'indie_retro'}[model.showcase_type]
        return next(key for key, value in cls.LIST_CATEGORY_MODELS.items() if value == selected_model)

    @classmethod
    def guidebook_list_items(cls, session):
        """Builds the feed rows for every record on a Guidebook custom list."""
        from uber.files import FileService
        from uber.models import GuestGroup

        def image_info(file):
            if not file:
                return None
            updated = file.last_updated
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=UTC)
            return {'file_id': file.id, 'last_updated': updated.isoformat(), 'extension': file.extension}

        records = []
        for selected_model in dict.fromkeys(cls.LIST_CATEGORY_MODELS.values()):
            query, _ = cls.get_guidebook_models(session, selected_model)
            if selected_model.startswith('GuestGroup'):
                # Each guest reads its bio for the description and the image parent id.
                query = query.options(selectinload(GuestGroup.bio))
            for model in query:
                try:
                    category = cls.guidebook_category(selected_model, model)
                except KeyError:
                    log.warning(
                        f"Skipping Guidebook list item {model.id}: unmapped showcase_type {model.showcase_type}")
                    continue
                records.append((category, model))

        parent_ids = {model.id: cls.image_parent_ids(model) for _, model in records}
        files = FileService.files_by_fk_id(
            session, [i for ids in parent_ids.values() for i in ids], or_flags=list(cls.IMAGE_FLAGS))

        items = []
        for category, model in records:
            current = model.guidebook_data
            newest = cls.newest_guidebook_files(
                [f for parent_id in parent_ids[model.id] for f in files.get(parent_id, [])])
            synced = 'guidebook' in model.last_synced
            items.append({
                'id': model.id,
                'category': category,
                'current': current,
                'approved': (model.last_synced.get('data') or {}).get('guidebook'),
                'synced_at': model.last_synced_dt('guidebook').isoformat() if synced else None,
                # GuestGroup.guidebook_data strips a leading bracket tag from the group name; the feed keeps it.
                'raw_name': model.group.name if category in ('guest', 'arena', 'band', 'sidestage')
                else current['guidebook_name'],
                'header': image_info(newest.get('guidebook_header')),
                'thumbnail': image_info(newest.get('guidebook_thumbnail')),
            })
        return items

    @classmethod
    def qualifying_list_record(cls, session, model_cls, record_id):
        """Returns the record if a list feed row exists for it, else None."""
        for selected_model in dict.fromkeys(cls.LIST_CATEGORY_MODELS.values()):
            if cls.parse_guidebook_model(selected_model) is not model_cls:
                continue
            query, _ = cls.get_guidebook_models(session, selected_model)
            record = query.filter(model_cls.id == record_id).first()
            if not record:
                continue
            try:
                cls.guidebook_category(selected_model, record)
            except KeyError:
                continue
            return record
        return None

    @classmethod
    def guidebook_list_image(cls, session, file_id):
        """Returns a base64 image for the current Guidebook header or thumbnail of a list record."""
        from uber.models import File, GuestBio

        not_found = {'success': False, 'reason': 'not_found'}
        try:
            file_id = str(UUID(str(file_id)))
        except ValueError:
            return not_found

        file = session.query(File).filter(File.id == file_id).first()
        if not file or not file.filepath or not any(file.flags.get(flag) for flag in cls.IMAGE_FLAGS):
            return not_found

        # Other uploads, such as tax forms, are also File rows, so this check is the method's permission boundary.
        parent_id = file.fk_id
        if file.fk_model == 'GuestBio':
            bio = session.query(GuestBio).filter(GuestBio.id == file.fk_id).first()
            if not bio:
                return not_found
            parent_id = bio.guest_id
            model_name = 'GuestGroup'
        else:
            model_name = file.fk_model
        try:
            model_cls = session.resolve_model(model_name)
        except ValueError:
            return not_found

        record = cls.qualifying_list_record(session, model_cls, parent_id)
        if not record:
            return not_found

        if file.id not in {f.id for f in cls.newest_guidebook_files_for(session, record).values()}:
            return not_found

        try:
            with open(file.filepath, 'rb') as f:
                data = f.read()
        except OSError:
            return not_found
        return {'content_type': file.content_type, 'data': base64.b64encode(data).decode('ascii')}

    @classmethod
    def mark_guidebook_list_item_synced(cls, session, category, record_id, expected):
        """Records `expected` as the synced snapshot of a list record, once its data and images are approved."""
        from uber.models import File

        not_found = {'success': False, 'reason': 'not_found'}
        selected_model = cls.LIST_CATEGORY_MODELS.get(category)
        try:
            record_id = str(UUID(str(record_id)))
        except ValueError:
            return not_found
        if not selected_model:
            return not_found

        model_cls = cls.parse_guidebook_model(selected_model)
        # The row stays locked until commit so a concurrent edit cannot be overwritten by this snapshot.
        query, _ = cls.get_guidebook_models(session, selected_model)
        record = query.filter(model_cls.id == record_id).with_for_update(of=model_cls).first()
        if not record:
            return not_found
        try:
            if cls.guidebook_category(selected_model, record) != category:
                return not_found
        except KeyError:
            return not_found

        if model_cls.__name__ == 'GuestGroup':
            # guidebook_data reads the bio and group rows; locking them makes a pending edit finish first.
            from uber.models import Group, GuestBio
            session.query(GuestBio).filter(GuestBio.guest_id == record.id).with_for_update(
                of=GuestBio).populate_existing().all()
            session.query(Group).filter(Group.id == record.group_id).with_for_update(
                of=Group).populate_existing().all()

        if record.guidebook_data != expected:
            return {'success': False, 'reason': 'changed'}

        synced_at = record.last_synced_dt('guidebook')
        for file in cls.newest_guidebook_files_for(session, record).values():
            updated = file.last_updated
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=UTC)
            if 'guidebook' not in record.last_synced or updated > synced_at:
                return {'success': False, 'reason': 'image_pending'}

        # Reassigning the top-level key first is what flags the MutableDict column as dirty.
        record.update_last_synced('guidebook', str(datetime.now(UTC)))
        if not record.last_synced.get('data'):
            record.last_synced['data'] = {}
        record.last_synced['data']['guidebook'] = expected
        record.skip_last_updated = True
        session.add(record)
        session.commit()
        return {'success': True}

    @classmethod
    def cast_jsonb_to_datetime(cls, jsonb_col):
        return cast(jsonb_col.astext, DateTime)
    
    @classmethod
    def image_parent_ids(cls, model):
        """Ids of the rows whose Guidebook images belong to this model: the model, plus a guest's bio."""
        ids = [model.id]
        if model.__class__.__name__ == 'GuestGroup' and model.bio:
            ids.append(model.bio.id)
        return ids

    @classmethod
    def newest_guidebook_files(cls, files):
        """Maps each flag in IMAGE_FLAGS to its file with the latest last_updated; a flag with no file is absent."""
        newest = {}
        for file in files:
            for flag in cls.IMAGE_FLAGS:
                best = newest.get(flag)
                if file.flags.get(flag) and (not best or (file.last_updated, file.id) > (best.last_updated, best.id)):
                    newest[flag] = file
        return newest

    @classmethod
    def newest_guidebook_files_for(cls, session, model):
        """Queries the model's flagged image files and returns newest_guidebook_files for them."""
        from uber.models import File

        files = session.query(File).filter(
            File.fk_id.in_(cls.image_parent_ids(model)),
            or_(*[File.flags[flag].astext == 'true' for flag in cls.IMAGE_FLAGS])).all()
        return cls.newest_guidebook_files(files)

    @classmethod
    def get_guidebook_images(cls, session, model):
        newest = cls.newest_guidebook_files_for(session, model)

        files_list = []
        for flag, label in zip(cls.IMAGE_FLAGS, ('header', 'thumbnail')):
            file = newest.get(flag)
            files_list.append((f"{model.guidebook_filename}_{label}.{file.extension}", file) if file else ('', ''))

        return files_list
    
    @classmethod
    def get_changed_models(cls, session):
        """
        Returns a dictionary of changed "custom list" models and a list of changed "sessions" (Events)
        """
        from uber.models import Event

        cl_updates, image_updates = defaultdict(list), defaultdict(list)
        for key, label in c.GUIDEBOOK_MODELS:
            model_query, filters = GuidebookUtils.get_guidebook_models(session, key)
            model_query = model_query.filter(or_(*filters))
            for model in model_query:
                changed = model.guidebook_data != model.last_synced.get('data', {}).get('guidebook', {})
                header_file, thumbnail_file = GuidebookUtils.get_guidebook_images(session, model)
                if header_file[1] and header_file[1].last_updated > model.last_synced_dt('guidebook'):
                    changed = True
                    image_updates[model.id].append('guidebook_header')
                if thumbnail_file[1] and thumbnail_file[1].last_updated > model.last_synced_dt('guidebook'):
                    changed = True
                    image_updates[model.id].append('guidebook_thumbnail')
                if changed:
                    cl_updates[label].append(model)

        schedule_updates = []
        schedule_query = session.query(Event).filter(
            or_(Event.last_synced['guidebook'] == None,
                GuidebookUtils.cast_jsonb_to_datetime(Event.last_synced['guidebook']) < Event.last_updated,
            ))

        for event in schedule_query:
            if event.guidebook_data != event.last_synced.get('data', {}).get('guidebook', {}):
                schedule_updates.append(event)
        
        return cl_updates, schedule_updates, image_updates


def validate_model(session, forms, model, create_preview_model=True, is_admin=False):
    # Create_preview_model should only be false if we're re-checking a model with no changes

    from uber.models import File
    from uber.files import FileService

    all_errors = defaultdict(list)
    rollback_session = None

    extra_validators = {}

    for form in forms.values():
        extra_validators[form] = defaultdict(list)
        for key, field in form.field_list:
            extra_validators[form][key].extend(form.field_validation.get_validations_by_field(key))
            if field and (model.is_new or getattr(model, key, None) != field.data):
                extra_validators[form][key].extend(form.new_or_changed.get_validations_by_field(key))

    preview_model = model
    new_objs = []
    if not preview_model.session:
        session.add(preview_model)

    if create_preview_model:
        if preview_model in session.new:
            try:
                rollback_session = session.begin_nested()
                preview_model.is_actually_new = True
                new_objs.append(preview_model)
            except SQLAlchemyError:
                # Many new objects being validated aren't ready to be committed to the DB
                # So we'll just work with this as a transient object
                session.rollback()
        else:
            rollback_session = session.begin_nested()

        for form in forms.values():
            form.populate_obj(preview_model, is_admin=is_admin, dry_run=True)

    for form in forms.values():
        form.is_admin = is_admin
        form.model = preview_model

        valid = form.validate(extra_validators=extra_validators[form])
        if not valid:
            for key, val in form.errors.items():
                all_errors[form._prefix + key].extend(map(str, val))

    validations = [uber.model_checks.validation.validations]
    prereg_validations = [uber.model_checks.prereg_validation.validations] if not is_admin else []

    for v in validations + prereg_validations:
        for validator in v[model.__class__.__name__].values():
            error = validator(preview_model)
            if error and isinstance(error, tuple):
                all_errors[error[0]].append(error[1])
            elif error:
                all_errors[''].append(error)
    
    if rollback_session:
        for obj in list(session.new) + new_objs:
            if isinstance(obj, File):
                # We have to save files to run some validations on them, this cleans them up
                file_handler = FileService.file_handler(session, obj)
                file_handler.delete()
        session.rollback()

        for obj in new_objs:
            make_transient(obj)

    if all_errors:
        return all_errors


def check_csrf(csrf_token=None):
    """
    Accepts a csrf token (and checks the request headers if None is provided)
    and compares it to the token stored in the session.  An exception is raised
    if the values do not match or if no token is found.
    """
    if csrf_token is None:
        csrf_token = cherrypy.request.headers.get('CSRF-Token')

    if not csrf_token:
        raise CSRFException("CSRF token missing")

    session_csrf_token = cherrypy.session.get('csrf_token', None)
    if csrf_token != session_csrf_token:
        raise CSRFException(
            "CSRF check failed: csrf tokens don't match: {!r} != {!r}".format(
                csrf_token, session_csrf_token))
    else:
        cherrypy.request.headers['CSRF-Token'] = csrf_token


def ensure_csrf_token_exists():
    """
    Generate a new CSRF token if none exists in our session already.
    """
    if not cherrypy.session.get('csrf_token'):
        cherrypy.session['csrf_token'] = uuid4().hex


def genpasswd(short=False):
    """
    Admin accounts have passwords auto-generated; this function tries to combine
    three random dictionary words but returns a string of 8 random characters if
    no dictionary is installed.
    """
    import glob
    words = []
    # Word lists source: https://bitbucket.org/jvdl/correcthorsebatterystaple/src/master/data/
    word_lists = glob.glob(c.ROOT + '/uber/static/correcthorsebatterystaple/*.txt')
    for word_list in word_lists:
        words.extend(open(word_list).read().strip().split(','))
    else:
        if words and not short:
            words = [s.strip() for s in words if "'" not in s and s.islower() and 3 < len(s) < 8]
            return ' '.join(random.choice(words) for i in range(4))
        characters = string.ascii_letters + string.digits
        return ''.join(random.choice(characters) for i in range(8))


def create_new_hash(password):
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')


# ======================================================================
# Miscellaneous helpers
# ======================================================================

def redirect_to_allowed_dept(session, department_id, page):
    error_msg = ('You have been given admin access to this page, but you are not in any departments '
                 'that you can admin. Please contact STOPS to remedy this.')

    if c.DEFAULT_DEPARTMENT_ID == -1:
        raise HTTPRedirect('../accounts/homepage?message={}', "Please add at least one department to manage staffers.")
    if c.DEFAULT_DEPARTMENT_ID == 0:
        raise HTTPRedirect('../accounts/homepage?message={}', error_msg)

    if department_id == 'All':
        if len(c.ADMIN_DEPARTMENT_OPTS) == 1:
            raise HTTPRedirect('{}?department_id={}', page, c.DEFAULT_DEPARTMENT_ID)
        return

    if department_id is None and c.DEFAULT_DEPARTMENT_ID and len(c.ADMIN_DEPARTMENTS) < 5:
        raise HTTPRedirect('{}?department_id={}', page, c.DEFAULT_DEPARTMENT_ID)

    if not department_id:
        raise HTTPRedirect('{}?department_id=None', page)
    if 'shifts_admin' in c.PAGE_PATH:
        can_access = session.admin_attendee().can_admin_shifts_for(department_id)
    elif 'dept_checklist' in c.PAGE_PATH:
        can_access = session.admin_attendee().can_admin_checklist_for(department_id)
    else:
        can_access = session.admin_attendee().can_admin_dept_for(department_id)

    if not can_access:
        if department_id == c.DEFAULT_DEPARTMENT_ID:
            raise HTTPRedirect('../accounts/homepage?message={}', error_msg)
        raise HTTPRedirect('{}?department_id={}', page, c.DEFAULT_DEPARTMENT_ID)


def valid_email(email):
    from email_validator import validate_email, EmailNotValidError
    if len(email) > 255:
        return 'Email addresses cannot be longer than 255 characters.'
    elif not email:
        return 'Please enter an email address.'

    try:
        validate_email(email)
    except EmailNotValidError as e:
        message = str(e)
        return 'Enter a valid email address. ' + message


def valid_password(password):
    import re

    if not password:
        return 'Please enter a password.'

    if len(password) < c.MINIMUM_PASSWORD_LENGTH:
        return 'Password must be at least {} characters long.'.format(c.MINIMUM_PASSWORD_LENGTH)
    if re.search("[^a-zA-Z0-9{}]".format(c.PASSWORD_SPECIAL_CHARS), password):
        return 'Password must contain only letters, numbers, and the following symbols: ' + c.PASSWORD_SPECIAL_CHARS
    if 'lowercase_char' in c.PASSWORD_CONDITIONS and not re.search("[a-z]", password):
        return 'Password must contain at least one lowercase letter.'
    if 'uppercase_char' in c.PASSWORD_CONDITIONS and not re.search("[A-Z]", password):
        return 'Password must contain at least one uppercase letter.'
    if 'letter' in c.PASSWORD_CONDITIONS and not re.search("[A-Za-z]", password):
        return 'Password must contain at least one letter.'
    if 'number' in c.PASSWORD_CONDITIONS and not re.search("[0-9]", password):
        return 'Password must contain at least one number.'
    if 'special_char' in c.PASSWORD_CONDITIONS and not re.search("[{}]".format(c.PASSWORD_SPECIAL_CHARS), password):
        return 'Password must contain at least one of the following symbols: {}'.format(c.PASSWORD_SPECIAL_CHARS)


class Order:
    def __init__(self, order):
        self.order = order

    def __getitem__(self, field):
        return ('-' + field) if field == self.order else field

    def __str__(self):
        return '&order='.join(listify(self.order))

class RegistrationCode():
    """
    A class that provides functions to manage human-readable unique codes that
    attendees can enter at registration, e.g., promo codes.
    """

    _AMBIGUOUS_CHARS = {
        '0': 'OQD',
        '1': 'IL',
        '2': 'Z',
        '5': 'S',
        '6': 'G',
        '8': 'B'}

    _UNAMBIGUOUS_CHARS = string.digits + string.ascii_uppercase
    for _, s in _AMBIGUOUS_CHARS.items():
        _UNAMBIGUOUS_CHARS = re.sub('[{}]'.format(s), '', _UNAMBIGUOUS_CHARS)
    
    @classmethod
    def sql_normalized_code(cls, code):
        return func.replace(func.replace(func.lower(code), '-', ''), ' ', '')
    
    @classmethod
    def _generate_code(cls, generator, code_col, count=None):
        """
        Helper method to limit collisions for the other generate() methods.

        Arguments:
            generator (callable): Function that returns a newly generated code.
            count (int): The number of codes to generate. If `count` is `None`,
                then a single code will be generated. Defaults to `None`.

        Returns:
            If an `int` value was passed for `count`, then a `list` of newly
            generated codes is returned. If `count` is `None`, then a single
            `str` is returned.
        """
        from uber.models import Session
        with Session() as session:
            # Kind of inefficient, but doing one big query for all the existing
            # codes will be faster than a separate query for each new code.
            old_codes = set(s for (s,) in session.query(code_col).all())

        # Set an upper limit on the number of collisions we'll allow,
        # otherwise this loop could potentially run forever.
        max_collisions = 100
        collisions = 0
        codes = set()
        while len(codes) < (1 if count is None else count):
            code = generator().strip()
            if not code:
                break
            if code in codes or code in old_codes:
                collisions += 1
                if collisions >= max_collisions:
                    break
            else:
                codes.add(code)
        return (codes.pop() if codes else None) if count is None else codes

    @classmethod
    def generate_random_code(cls, code_col, count=None, length=9, segment_length=3):
        """
        Generates a random promo code.

        With `length` = 12 and `segment_length` = 3::

            XXX-XXX-XXX-XXX

        With `length` = 6 and `segment_length` = 2::

            XX-XX-XX

        Arguments:
            count (int): The number of codes to generate. If `count` is `None`,
                then a single code will be generated. Defaults to `None`.
            length (int): The number of characters to use for the code.
            segment_length (int): The length of each segment within the code.

        Returns:
            If an `int` value was passed for `count`, then a `list` of newly
            generated codes is returned. If `count` is `None`, then a single
            `str` is returned.
        """

        # The actual generator function, called repeatedly by `_generate_code`
        def _generate_random_code():
            letters = ''.join(random.choice(cls._UNAMBIGUOUS_CHARS) for _ in range(length))
            return '-'.join(textwrap.wrap(letters, segment_length))

        return cls._generate_code(_generate_random_code, code_col, count=count)

    @classmethod
    def generate_word_code(cls, count=None):
        """
        Generates a promo code consisting of words from `PromoCodeWord`.

        Arguments:
            count (int): The number of codes to generate. If `count` is `None`,
                then a single code will be generated. Defaults to `None`.

        Returns:
            If an `int` value was passed for `count`, then a `list` of newly
            generated codes is returned. If `count` is `None`, then a single
            `str` is returned.
        """
        from uber.models import Session, PromoCodeWord
        with Session() as session:
            words = PromoCodeWord.group_by_parts_of_speech(
                session.query(PromoCodeWord).order_by(PromoCodeWord.normalized_word).all())

        # The actual generator function, called repeatedly by `_generate_code`
        def _generate_word_code():
            code_words = []
            for part_of_speech, _ in PromoCodeWord._PART_OF_SPEECH_OPTS:
                if words[part_of_speech]:
                    code_words.append(random.choice(words[part_of_speech]))
            return ' '.join(code_words)

        return cls._generate_code(_generate_word_code, count=count)

    @classmethod
    def disambiguate_code(cls, code):
        """
        Removes ambiguous characters in a promo code supplied by an attendee.

        Arguments:
            code (str): A promo code as typed by an attendee.

        Returns:
            str: A copy of `code` with all ambiguous characters replaced by
                their unambiguous equivalent.
        """
        code = cls.normalize_code(code)
        if not code:
            return ''
        for unambiguous, ambiguous in cls._AMBIGUOUS_CHARS.items():
            ambiguous_pattern = '[{}]'.format(ambiguous.lower())
            code = re.sub(ambiguous_pattern, unambiguous.lower(), code)
        return code

    @classmethod
    def normalize_code(cls, code):
        """
        Normalizes a promo code supplied by an attendee.

        Arguments:
            code (str): A promo code as typed by an attendee.

        Returns:
            str: A copy of `code` converted to all lowercase, with dashes ("-")
                and whitespace characters removed.
        """
        if not code:
            return ''
        return re.sub(r'[\s\-]+', '', code.lower())

class Registry:
    """
    Base class for configurable registries such as the Dept Head Checklist and
    event-specific features such as MAGFest Season Pass events.
    """
    @classmethod
    def register(cls, slug, kwargs):
        cls.instances[slug] = cls(slug, **kwargs)


class DeptChecklistConf(Registry):
    instances = OrderedDict()

    def __init__(self, slug, description, deadline, full_description='', name=None, path=None,
                 email_post_con=False, external_form_url='', export_path='', **kwargs):
        assert re.match('^[a-z0-9_]+$', slug), \
            'Dept Head checklist item sections must have separated_by_underscore names'

        self.slug, self.description = slug, description
        self.full_description, self.external_form_url = full_description, external_form_url
        self.name = name or slug.replace('_', ' ').title()
        self._path = path or '/dept_checklist/form?slug={slug}&department_id={department_id}'
        self.export_path = export_path or ''
        self.email_post_con = bool(email_post_con)
        self.deadline = c.EVENT_TIMEZONE.localize(datetime.strptime(deadline, '%Y-%m-%d')).replace(hour=23, minute=59)

    def path(self, department_id):
        from uber.models.department import Department
        department_id = Department.to_id(department_id)
        for arg in ('department_id', 'department', 'location'):
            try:
                return self._path.format(slug=self.slug, **{arg: department_id})
            except KeyError:
                pass
        raise KeyError('department_id')

deadline_sorted_checklist_items = sorted(c.DEPT_HEAD_CHECKLIST.items(), key=lambda tup: tup[1]['deadline'])
for _slug, _conf in sorted(deadline_sorted_checklist_items, key=lambda tup: tup[1]['order']):
    DeptChecklistConf.register(_slug, _conf)


def report_critical_exception(msg, subject="Critical Error"):
    """
    Log an exception with as much context as possible and send an email.

    Call this function when you really want to make some noise about
    something going really badly wrong.

    Args:
        msg (str): Message to prepend to output.
        subject (str): Subject for alert emails. Defaults
            to "Critical Error".

    """
    from uber.models import Session
    from uber.email import EmailService

    # Log with lots of cherrypy context in here
    uber.server.log_exception_with_verbose_context(msg=msg)

    # Also attempt to email the admins
    if c.SEND_EMAILS and not c.DEV_BOX:
        with Session(independent=True) as session:
            EmailService.queue_email(session, 'critical_exception_admin', to=c.ADMIN_EMAIL, sender=c.ADMIN_EMAIL,
                                     subject=subject, body=msg + f'\n{traceback.format_exc()}')


def get_page(page, queryset):
    return queryset[(int(page) - 1) * 100: int(page) * 100]


def static_overrides(dirname):
    """
    We want plugins to be able to specify their own static files to override the
    ones which we provide by default.  The main files we expect to be overridden
    are the theme image files, but theoretically a plugin can override anything
    it wants by calling this method and passing its static directory.
    """
    appconf = cherrypy.tree.apps[c.CHERRYPY_MOUNT_PATH].config
    basedir = os.path.abspath(dirname).rstrip('/')
    for dpath, dirs, files in os.walk(basedir):
        relpath = dpath[len(basedir):]
        for fname in files:
            appconf['/static' + relpath + '/' + fname] = {
                'tools.staticfile.on': True,
                'tools.sessions.on': False,
                'tools.staticfile.filename': os.path.join(dpath, fname)
            }


def mount_site_sections(module_root):
    from uber.server import Root

    python_files = glob(os.path.join(module_root, 'site_sections', '*.py'))
    site_sections = [path.split('/')[-1][:-3] for path in python_files if not path.endswith('__init__.py')]
    for site_section in site_sections:
        module = importlib.import_module(basename(module_root) + '.site_sections.' + site_section)
        if hasattr(Root, site_section) and hasattr(module, 'Root'):
            replacements = [method for method in dir(module.Root) if method.startswith('__') is False]
            for func_or_property in replacements:
                setattr(getattr(Root, site_section), func_or_property, getattr(module.Root(), func_or_property))
        else:
            setattr(Root, site_section, module.Root())


def get_static_file_path(filename):
    for item in cherrypy.tree.apps[c.CHERRYPY_MOUNT_PATH].config:
        if filename in item:
            return cherrypy.tree.apps[c.CHERRYPY_MOUNT_PATH].config[item]['tools.staticfile.filename']


def add_opt(opts, other):
    """
    Add an option to an integer or list of integers, converting it to a comma-separated string.
    This is for use with our MultiChoice columns.

    Args:
        opts: An integer or list of integers, such as when using attendee.ribbon_ints
        other: An integer to add, such as c.VOLUNTEER_RIBBON

    Returns: A comma-separated string representing all options in the list, with the new
    option added.

    """
    other = listify(other) if other else []
    opts.extend(other)
    return ','.join(set(map(str, opts)))


def remove_opt(opts, other):
    """
    Remove an option from an _ints property, converting it to a comma-separated string.
    This is for use with our MultiChoice columns.

    Args:
        opts: An integer or list of integers, such as when using attendee.ribbon_ints
        other: An integer to remove, such as c.VOLUNTEER_RIBBON

    Returns: A comma-separated string representing all options in the list, with the option
    removed.

    """
    other = listify(other) if other else []

    return ','.join(map(str, set(opts).difference(other)))


def _server_to_url(server):
    if not server:
        return ''
    protocol = 'https' if 'https' in server or 'http' not in server else 'http'
    host, _, path = urllib.parse.unquote(server
                                         ).replace('http://', '').replace('https://', '').rstrip('/').partition('/')
    if path.startswith('reggie'):
        return f'{protocol}://{host}/reggie'
    elif path.startswith('uber'):
        return f'{protocol}://{host}/uber'
    elif path in ['uber', 'rams']:
        return f'{protocol}://{host}/{path}'
    return f'{protocol}://{host}'


def _server_to_host(server):
    if not server:
        return ''
    return urllib.parse.unquote(server).replace('http://', '').replace('https://', '').split('/')[0]


def _format_import_params(target_server, api_token):
    target_url = _server_to_url(target_server)
    target_host = _server_to_host(target_server)
    remote_api_token = api_token.strip()
    if not remote_api_token:
        remote_api_tokens = _config.get('secret', {}).get('remote_api_tokens', {})
        remote_api_token = remote_api_tokens.get(target_host, remote_api_tokens.get('default', ''))
    return target_url, target_host, remote_api_token.strip()


def get_api_service_from_server(target_server, api_token):
    """
    Helper method that gets a service that can be used for API calls between servers.
    Returns the service or None, an error message or '', and a JSON-RPC URI
    """
    import ssl

    target_url, target_host, remote_api_token = _format_import_params(target_server, api_token)
    uri = '{}/jsonrpc/'.format(target_url)

    message, service = '', None
    if target_server or api_token:
        if not remote_api_token:
            message = 'No API token given and could not find a token for: {}'.format(target_host)
        elif not target_url:
            message = 'Unrecognized hostname: {}'.format(target_server)

        if not message:
            service = ServerProxy(uri=uri, extra_headers={'X-Auth-Token': remote_api_token},
                                  ssl_opts={'ssl_version': ssl.PROTOCOL_SSLv23})

    return service, message, target_url


def prepare_saml_request(request):
    saml_request = {
        'http_host': request.headers.get('Host', ''),
        'script_name': request.script_name + request.path_info,
        'get_data': request.params.copy() if request.method == 'GET' else {},
        'post_data': request.params.copy() if request.method == 'POST' else {},
    }

    if c.FORCE_SAML_HTTPS:
        saml_request['https'] = 'on'
    return saml_request


class request_cached_context:
    """
    We cache certain variables (like c.BADGES_SOLD) on a per-cherrypy.request basis.
    There are situation situations, like unit tests or non-HTTP request contexts (like daemons) where we want to
    carefully control this behavior, or where the cache will never be reset.

    When this class is finished it will clear the per-request cache.

    example of how to use:
    with request_cached_context():
        # do things that use the cached values, and after this block is done, the values won't be cached anymore.
    """

    def __init__(self, clear_cache_on_start=False):
        self.clear_cache_on_start = clear_cache_on_start

    def __enter__(self):
        if self.clear_cache_on_start:
            request_cached_context._clear_cache()

    def __exit__(self, type, value, traceback):
        request_cached_context._clear_cache()

    @staticmethod
    def _clear_cache():
        threadlocal.clear()


class ExcelWorksheetStreamWriter:
    """
    Wrapper for xlsxwriter which treats it more like a stream where we append rows to it

    xlswriter only supports addressing rows/columns using absolute indices, but sometimes we
    only care about appending a new row of data to the end of the excel file.

    This track internally keeps track of the indices and increments appropriately

    NOTE: This class doesn't allow formulas in cells.
    Any cell starting with an '=' will be treated as a string, NOT a formula
    """

    def __init__(self, workbook, worksheet):
        self.workbook = workbook
        self.worksheet = worksheet
        self.next_row = 0
        self.next_col = 0

    def calculate_column_widths(self, rows):
        column_widths = defaultdict(int)
        for row in rows:
            for index, col in enumerate(row):
                length = len(max(col.split('\n'), key=len))
                column_widths[index] = max(column_widths[index], length)
        return [column_widths[i] + 2 for i in sorted(column_widths.keys())]

    def set_column_widths(self, rows):
        column_widths = self.calculate_column_widths(rows)
        for i, width in enumerate(column_widths):
            self.worksheet.set_column(i, i, width)

    def writerows(self, header_row, rows, header_format={'bold': True}):
        rows = [list(map(str, row)) for row in rows]

        if header_row:
            self.set_column_widths([header_row] + rows)
            if header_format:
                header_format = self.workbook.add_format(header_format)
            self.writerow(header_row, header_format)
        else:
            self.set_column_widths(rows)
        for row in rows:
            self.writerow(row)

    def writerow(self, row_items, row_format=None):
        assert self.worksheet

        col = 0
        for item in row_items:
            # work around our excel library thinking anything starting with an equal sign is a formula.
            # pick the right function to call to avoid this special case.
            if item and isinstance(item, str) and len(item) > 0 and item[0] == '=':
                write_row = getattr(self.worksheet.__class__, 'write_string')
            else:
                write_row = getattr(self.worksheet.__class__, 'write')

            write_row(self.worksheet, self.next_row, col, item, *[row_format])

            col += 1

        self.next_row += 1

    def writecell(self, data, url=None, format={}, last_cell=False):
        if url:
            self.worksheet.write_url(self.next_row, self.next_col, url, self.workbook.add_format(format), data)
        else:
            self.worksheet.write(self.next_row, self.next_col, data, self.workbook.add_format(format))

        if last_cell:
            self.next_col = 0
            self.next_row += 1
        else:
            self.next_col += 1


class SignNowRequest:
    def __init__(self, session, model=None, ident='terms_and_conditions', create_if_none=False):
        self.model = model
        self.first_name, self.last_name = '', ''
        self.document = None
        self.access_token = None
        self.error_message = ''

        self.set_access_token()
        if self.error_message:
            log.error(self.error_message)
            return

        from uber.models import Attendee, Group, SignedDocument

        if model:
            model_class = model.__class__.__name__
            self.document = session.query(SignedDocument).filter_by(model=model_class, fk_id=model.id).first()

            if not self.document and create_if_none:
                self.document = SignedDocument(fk_id=model.id, model=model_class, ident=ident)
                if isinstance(model, Group):
                    self.first_name = model.leader.first_name if model.leader else ''
                    self.last_name = model.leader.last_name if model.leader else ''
                elif isinstance(model, Attendee):
                    self.first_name = model.first_name
                    self.last_name = model.last_name
                else:
                    self.first_name = model.attendee.first_name if model.attendee else ''
                    self.last_name = model.attendee.last_name if model.attendee else ''

            if self.document and not self.document.document_id:
                self.document.document_id = self.create_document(
                    template_id=model.signnow_config['template_id'],
                    doc_title=model.signnow_config['doc_title'],
                    folder_id=model.signnow_config['folder_id'],
                    uneditable_texts_list=model.signnow_texts_list,
                    fields={} if c.SIGNNOW_ENV == 'eval' else {'printed_name': f"{self.first_name} {self.last_name}"})

    @property
    def api_call_headers(self):
        """
        SignNow's Python SDK is very limited, so we often have to make our own calls instead.
        """
        return {
                "Authorization": "Bearer " + self.access_token,
                "Content-Type": "application/json",
                "Accept": "application/json"
            }

    def set_access_token(self):
        from uber.tasks.redis import set_signnow_key

        set_signnow_key.delay()
        self.access_token = c.REDIS_STORE.get(c.REDIS_PREFIX + 'signnow_access_token')

        if self.access_token:
            return

        if c.DEV_BOX and c.SIGNNOW_USERNAME and c.SIGNNOW_PASSWORD:
            access_request = signnow_sdk.OAuth2.request_token(c.SIGNNOW_USERNAME, c.SIGNNOW_PASSWORD, '*')
            if 'error' in access_request:
                self.error_message = ("Error getting access token from SignNow using username and passsword: " +
                                      access_request['error'])
            else:
                self.access_token = access_request['access_token']
                return
        elif not c.AWS_SIGNNOW_SECRET_NAME:
            self.error_message = ("Couldn't get a SignNow access token because the secret name is not set. "
                                  "If you're on a development box, you can instead use a username and password.")
        self.error_message = "Couldn't set the SignNow key. Check the redis task for errors."

        if self.error_message:
            log.error(self.error_message)

    def invalid_request(self, msg, check_model=False):
        if check_model:
            if not self.model:
                self.error_message = f"{msg} without a model attached to the request!"
        elif not self.document:
            self.error_message = f"{msg} without a document attached to the request!"
        else:
            self.check_access_token(msg)
        return bool(self.error_message)

    def check_access_token(self, msg):
        if not self.access_token:
            self.set_access_token()
            if not self.access_token:
                self.error_message = f"{msg} but access token is not set!"        

    def create_document(self, template_id, doc_title, folder_id='', uneditable_texts_list=None, fields={}):
        from requests import put
        from json import dumps, loads
        if self.invalid_request("Tried to create a document"):
            log.error(self.error_message)
            return

        document_request = signnow_sdk.Template.copy(self.access_token, template_id, doc_title)

        if 'error' in document_request:
            self.error_message = (f"Error creating document from template with token {self.access_token}: " +
                                    document_request['error'])

        if self.error_message:
            log.error(self.error_message)
            return

        if uneditable_texts_list:
            response = put(signnow_sdk.Config().get_base_url() + '/document/' +
                           document_request.get('id'), headers=self.api_call_headers,
                           data=dumps({
                               "texts": uneditable_texts_list,
                               }))
            edit_request = loads(response.content)

            if 'errors' in edit_request:
                self.error_message = "Error setting up uneditable text fields: " + '; '.join(
                    [e['message'] for e in edit_request['errors']])
                log.error(self.error_message)
                return None

        if fields:
            response = put(signnow_sdk.Config().get_base_url() + '/v2/documents/' +
                           document_request.get('id') + '/prefill-texts', headers=self.api_call_headers,
                           data=dumps({
                               "fields": [{"field_name": field, "prefilled_text": name}
                                          for field, name in fields.items()],
                                          }))
            if response.status_code != 204:
                fields_request = response.json()

                if 'errors' in fields_request:
                    self.error_message = "Error setting up fields: " + '; '.join(
                        [e['message'] for e in fields_request['errors']])
                    log.error(self.error_message)
                    return None

        if folder_id:
            result = signnow_sdk.Document.move(self.access_token,
                                               document_request.get('id', ''),
                                               folder_id)
            if 'error' in result:
                self.error_message = "Error moving document into folder: " + result['error']
                log.error(self.error_message)
                # Give the document request back anyway

        return document_request.get('id')

    def get_doc_signed_timestamp(self):
        if self.invalid_request("Tried to get a signed timestamp"):
            log.error(self.error_message)
            return

        details = self.get_document_details()
        if details and details.get('signatures'):
            return details['signatures'][0].get('created')

    def create_signing_link(self):
        if self.invalid_request("Tried to generate a SignNow signing link", check_model=True):
            log.error(self.error_message)
            return

        if self.document.document_id and not self.document.signed:
            link = self.get_signing_link(self.first_name,
                                         self.last_name,
                                         (c.REDIRECT_URL_BASE or c.URL_BASE) + self.model.signnow_config['redirect_link'])
            return link

    def get_signing_link(self, first_name="", last_name="", redirect_uri=""):
        from requests import post
        from json import dumps, loads

        """Creates shortened signing link urls that can be clicked be opened in a browser to sign the document
        Based on SignNow's Python SDK, which is horribly out of date.
        Args:
            access_token (str): The access token of an account that has access to the document.
            document_id (str): The unique id of the document you want to create the links for.
            redirect_uri (str): The URL to redirect the user when they are done signing the document.
        Returns:
            dict: A dictionary representing the JSON response containing the signing links for the document.
        """

        if self.invalid_request("Tried to send a signing link"):
            log.error(self.error_message)
            return

        response = post(signnow_sdk.Config().get_base_url() + '/link', headers=self.api_call_headers,
                        data=dumps({
                            "document_id": self.document.document_id,
                            "firstname": first_name,
                            "lastname": last_name,
                            "redirect_uri": redirect_uri
                            }))
        signing_request = loads(response.content)
        if 'errors' in signing_request:
            self.error_message = "Error getting signing link: " + '; '.join(
                [e['message'] for e in signing_request['errors']])
            log.error(self.error_message)
        else:
            return signing_request.get('url_no_signup')

    def send_signing_invite_email(self, role=''):
        from uber.custom_tags import email_only

        if self.invalid_request("Tried to send a dealer signing invite", check_model=True):
            log.error(self.error_message)
            return

        invite_request = signnow_sdk.Document.invite(self.access_token, self.document.document_id,
                                                     self.model.signnow_email_invite)

        if 'error' in invite_request:
            self.error_message = "Error sending invite to sign: " + invite_request['error']
            log.error(self.error_message)
        else:
            return invite_request

    def get_download_link(self):
        if self.invalid_request("Tried to get a download link"):
            log.error(self.error_message)
            return

        download_request = signnow_sdk.Document.download_link(self.access_token, self.document.document_id)

        if 'error' in download_request:
            self.error_message = "Error getting download link: " + download_request['error']
            log.error(self.error_message)
        else:
            return download_request.get('link')

    def get_document_details(self):
        if self.invalid_request("Tried to get document details from a request"):
            log.error(self.error_message)
            return

        document_request = signnow_sdk.Document.get(self.access_token, self.document.document_id)

        if 'error' in document_request:
            self.error_message = "Error getting document: " + document_request['error']
            log.error(self.error_message)
        else:
            return document_request


class TaskUtils:
    """
    Utility functions for use in celery tasks.
    """
    @staticmethod
    def _guess_dept(session, id_name):
        from uber.models import Department

        id, name = id_name
        dept = session.query(Department).filter(or_(
            Department.id == id,
            Department.normalized_name == Department.normalize_name(name))).first()

        if dept:
            return (id, dept)
        return None
    
    @staticmethod
    def _guess_dept_role(session, dept, id_name):
        from uber.models import DeptRole

        id, name = id_name
        role = session.query(DeptRole).filter(DeptRole.department_id == dept.id, or_(
            DeptRole.id == id,
            DeptRole.normalized_name == DeptRole.normalize_name(name))).first()

        if role:
            return role
        return None

    @staticmethod
    def attendee_import(import_job):
        from uber.badge_funcs import needs_badge_num
        from uber.models import Attendee, AttendeeAccount, DeptMembership, DeptRole
        from functools import partial

        with uber.models.Session(independent=True) as session:
            service, message, target_url = get_api_service_from_server(import_job.target_server,
                                                                       import_job.api_token)

            import_job.queued = datetime.now()
            session.commit()

            errors = []
            badge_type = int(import_job.json_data.get('badge_type', c.ATTENDEE_BADGE))
            badge_status = int(import_job.json_data.get('badge_status', c.NEW_STATUS))
            paid_status = int(import_job.json_data.get('paid', c.NOT_PAID))
            extra_admin_notes = import_job.json_data.get('admin_notes', '')

            if badge_type not in c.BADGES:
                errors.append("ERROR: Attendee badge type not recognized: " + str(badge_type))

            try:
                results = service.attendee.export(import_job.query, True)
            except Exception as ex:
                errors.append(str(ex))
            else:
                num_attendees = len(results.get('attendees', []))
                if num_attendees != 1:
                    errors.append("ERROR: We expected one attendee for this query, "
                                  f"but got {str(num_attendees)} instead.")

            if errors:
                import_job.errors += "; {}".format("; ".join(errors)) if import_job.errors else "; ".join(errors)
                session.commit()
                return

            attendee = results.get('attendees', [])[0]
            badge_label = c.BADGES[badge_type].lower()
            old_badge_num = attendee['badge_num']

            import_from_url = '{}/registration/form?id={}\n\n'.format(import_job.target_server, attendee['id'])
            new_admin_notes = '{}\n\n'.format(extra_admin_notes) if extra_admin_notes else ''
            old_admin_notes = ('Old Admin Notes:\n{}\n'.format(attendee['admin_notes'])
                               if attendee['admin_notes'] else '')

            attendee.update({
                'badge_type': badge_type,
                'badge_status': badge_status,
                'paid': c.NEED_NOT_PAY if badge_type in [c.STAFF_BADGE, c.GUEST_BADGE] else paid_status,
                'placeholder': True,
                'admin_notes': 'Imported {} from {}{}{}'.format(
                    badge_label, import_from_url, new_admin_notes, old_admin_notes),
                'past_years': attendee['all_years'],
            })
            if attendee['shirt'] not in c.SHIRT_OPTS:
                del attendee['shirt']

            del attendee['id']
            del attendee['all_years']
            del attendee['badge_num']

            account_ids = attendee.get('attendee_account_ids', [])

            if badge_type != c.STAFF_BADGE:
                attendee = Attendee().apply(attendee, restricted=False)
            else:
                assigned_depts = {attendee[0]:
                                  attendee[1] for attendee in map(partial(TaskUtils._guess_dept, session),
                                  attendee.pop('assigned_depts', {}).items()) if attendee}
                checklist_admin_depts = attendee.pop('checklist_admin_depts', {})
                dept_head_depts = attendee.pop('dept_head_depts', {})
                poc_depts = attendee.pop('poc_depts', {})
                roles_depts = attendee.pop('roles_depts', {})

                attendee.update({
                    'staffing': True,
                    'imported_staff': True,
                    'badge_num': old_badge_num,
                    'ribbon': str(c.DEPT_HEAD_RIBBON) if dept_head_depts else '',
                })

                attendee = Attendee().apply(attendee, restricted=False)

                for id, dept in assigned_depts.items():
                    dept_membership = DeptMembership(
                        department=dept,
                        attendee=attendee,
                        is_checklist_admin=bool(id in checklist_admin_depts),
                        is_dept_head=bool(id in dept_head_depts),
                        is_poc=bool(id in poc_depts),
                    )
                    for role_tuple in roles_depts.get(id, []):
                        role = TaskUtils._guess_dept_role(session, dept, role_tuple)
                        if role:
                            dept_membership.dept_roles.append(role)
                    attendee.dept_memberships.append(dept_membership)

            if needs_badge_num(attendee) and not attendee.badge_num:
                session.update_badge(attendee)

            session.add(attendee)

            for id in account_ids:
                try:
                    account_to_import = TaskUtils.get_attendee_account_by_id(id, service)
                except Exception as ex:
                    import_job.errors += "; {}".format("; ".join(str(ex))) if import_job.errors else "; ".join(str(ex))

                account = session.query(AttendeeAccount).filter(
                    AttendeeAccount.normalized_email == normalize_email_legacy(account_to_import['email'])).first()
                if not account:
                    del account_to_import['id']
                    account = AttendeeAccount().apply(account_to_import, restricted=False)
                    account.email = normalize_email(account.email)
                    account.imported = True
                    session.add(account)
                account.unused_years = 0
                attendee.managers.append(account)

            from psycopg2.errors import UniqueViolation

            try:
                session.commit()
            except IntegrityError as e:
                session.rollback()
                if isinstance(e.orig, UniqueViolation):
                    attendee.badge_num = None
                    session.add(attendee)
                    try:
                        session.commit()
                    except Exception as e:
                        session.rollback()
                        import_job.errors += "; {}".format(str(e)) if import_job.errors else str(e)
                else:
                    session.rollback()
                    import_job.errors += "; {}".format(str(e)) if import_job.errors else str(e)
            except Exception as e:
                session.rollback()
                import_job.errors += "; {}".format(str(e)) if import_job.errors else str(e)
            else:
                import_job.completed = datetime.now()
            session.commit()

    @staticmethod
    def get_attendee_account_by_id(account_id, service):
        try:
            results = service.attendee_account.export(account_id, False)
        except Exception as ex:
            raise ex
        else:
            num_accounts = len(results.get('accounts', []))
            if num_accounts != 1:
                raise Exception(f"ERROR: We expected one account for this query, but got {str(num_accounts)} instead.")

        return results.get('accounts', [])[0]

    @staticmethod
    def basic_attendee_import(attendee):
        from uber.models import Attendee
        attendee.update({
            'badge_status': c.IMPORTED_STATUS,
            'badge_num': None,
            'past_years': attendee['all_years'],
        })
        if attendee.get('shirt', '') and attendee['shirt'] not in c.SHIRT_OPTS:
            del attendee['shirt']

        del attendee['id']
        del attendee['all_years']

        return Attendee().apply(attendee, restricted=False)

    @staticmethod
    def attendee_account_import(import_job):
        from uber.models import Attendee, AttendeeAccount, BadgeInfo

        with uber.models.Session(independent=True) as session:
            service, message, target_url = get_api_service_from_server(import_job.target_server,
                                                                       import_job.api_token)

            import_job.queued = datetime.now()
            session.commit()

            try:
                account_to_import = TaskUtils.get_attendee_account_by_id(import_job.query, service)
            except Exception as ex:
                import_job.errors += "; {}".format(str(ex)) if import_job.errors else str(ex)
                session.commit()
                return

            if c.SSO_EMAIL_DOMAINS:
                local, domain = normalize_email(account_to_import['email'], split_address=True)
                if domain in c.SSO_EMAIL_DOMAINS:
                    log.debug(f"Skipping account import for {account_to_import['email']} "
                              "as it matches the SSO email domain.")
                    import_job.completed = datetime.now()
                    return

            account = session.query(AttendeeAccount).filter(
                AttendeeAccount.normalized_email == normalize_email_legacy(account_to_import['email'])).first()
            if not account:
                del account_to_import['id']
                account = AttendeeAccount().apply(account_to_import, restricted=False)
                account.email = normalize_email(account.email)
                account.imported = True
                session.add(account)

            try:
                session.commit()
            except Exception as ex:
                session.rollback()
                import_job.errors += "; {}".format(str(ex)) if import_job.errors else str(ex)
                return
            else:
                import_job.completed = datetime.now()

            account_attendees = {}

            try:
                account_attendees = service.attendee_account.export_attendees(import_job.query, True)['attendees']
            except Exception:
                pass

            account_owner = None

            for attendee in account_attendees:
                if attendee.get('badge_num', 0) in range(c.BADGE_RANGES[c.STAFF_BADGE][0],
                                                         c.BADGE_RANGES[c.STAFF_BADGE][1]) \
                        or int(attendee.get('badge_type', 0)) in [c.STAFF_BADGE, c.CONTRACTOR_BADGE]:
                    if c.IMPORT_STAFF_ACCOUNTS:
                        old_badge_num = attendee['badge_num']

                        new_staff = TaskUtils.basic_attendee_import(attendee)
                        new_staff.badge_status = c.NEW_STATUS
                        new_staff.badge_num = old_badge_num
                        new_staff.managers.append(account)
                        new_staff.imported_staff = True
                        session.add(new_staff)
                        account_owner = new_staff
                else:
                    new_attendee = TaskUtils.basic_attendee_import(attendee)
                    new_attendee.paid = c.NOT_PAID

                    new_attendee.managers.append(account)
                    session.add(new_attendee)

                try:
                    session.commit()
                except Exception as ex:
                    import_job.errors += "; {}".format(str(ex)) if import_job.errors else str(ex)
                    session.rollback()
                session.commit()

            # This is the only import that may import 'empty' accounts
            # We sunset accounts that have been empty for 3 years in another task
            if not account.attendees:
                account.unused_years += 1
            else:
                account.unused_years = 0
            account.set_account_owner(account_owner)
            session.add(account)
            session.commit()

    @staticmethod
    def group_import(import_job):
        # Import groups, then their attendees, then those attendee's accounts

        from uber.models import AttendeeAccount, Group

        with uber.models.Session(independent=True) as session:
            service, message, target_url = get_api_service_from_server(import_job.target_server,
                                                                       import_job.api_token)

            import_job.queued = datetime.now()
            session.commit()

            errors = []

            try:
                results = service.group.export(import_job.query, import_job.json_data.get('all', True))
            except Exception as ex:
                errors.append(str(ex))
            else:
                num_groups = len(results.get('groups', []))
                if num_groups != 1:
                    errors.append(f"ERROR: We expected one group for this query, but got {str(num_groups)} instead.")

            if errors:
                import_job.errors += "; {}".format("; ".join(errors)) if import_job.errors else "; ".join(errors)
                session.commit()
                return

            group_to_import = results.get('groups', [])[0]
            group_attendees = {}

            try:
                group_results = service.group.export_attendees(group_to_import['id'], True)
                group_attendees = group_results['attendees']
            except Exception as ex:
                attendee_warning = "Could not import attendees: {}".format(str(ex))
                import_job.errors += "; {}".format(attendee_warning) if import_job.errors else attendee_warning
                return

            # Remove categories that don't exist this year
            current_categories = group_to_import.get('categories', '')
            if current_categories:
                current_categories = current_categories.split(',')
                for category in current_categories:
                    if int(category) not in c.DEALER_WARES.keys():
                        current_categories.remove(category)
                group_to_import['categories'] = ','.join(current_categories)

            group_to_import['status'] = c.IMPORTED

            new_group = Group().apply(group_to_import, restricted=False)
            session.add(new_group)
            try:
                session.commit()
            except Exception as ex:
                session.rollback()
                import_job.errors += "; {}".format(str(ex)) if import_job.errors else str(ex)
                return
            else:
                import_job.completed = datetime.now()

            for attendee in group_attendees:
                is_leader = attendee['id'] == group_results['group_leader_id']
                new_attendee = TaskUtils.basic_attendee_import(attendee)
                if not new_attendee.paid == c.PAID_BY_GROUP:
                    new_attendee.paid = c.NOT_PAID
                new_attendee.group = new_group
                if is_leader:
                    new_group.leader = new_attendee

                for id in attendee.get('attendee_account_ids', ''):
                    try:
                        account_to_import = TaskUtils.get_attendee_account_by_id(id, service)
                    except Exception as ex:
                        import_job.errors += "; {}".format(str(ex)) if import_job.errors else str(ex)

                    account = session.query(AttendeeAccount).filter(
                        AttendeeAccount.normalized_email == normalize_email_legacy(account_to_import['email'])).first()
                    if not account:
                        del account_to_import['id']
                        account = AttendeeAccount().apply(account_to_import, restricted=False)
                        account.email = normalize_email(account.email)
                        account.imported = True
                        session.add(account)
                    account.unused_years = 0
                    new_attendee.managers.append(account)

                session.add(new_attendee)

                try:
                    session.commit()
                except Exception as ex:
                    import_job.errors += "; {}".format(str(ex)) if import_job.errors else str(ex)
                    session.rollback()

            session.assign_badges(new_group, group_to_import['badges'], group_results['unassigned_badge_type'],
                                  group_results['unassigned_ribbon'])
            session.commit()
