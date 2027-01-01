
import logging
log = logging.getLogger(__name__)

from urllib.parse import urlparse

from uber.utils import listify

from uber.config import c


class MenuItem:
    href = None     # link to render
    submenu = None  # submenu to show
    name = None     # name of Menu item to show
    separator = False # Render an hr instead of a link

    def __init__(self, href=None, submenu=None, name=None,
                 access_override=None, visibility_check=None, separator=False):
        assert submenu or href or separator, "Menu items must contain ONE nonempty: href, submenu, or separator flag"
        assert not submenu or not href or not separator, "Menu items cannot use an href, submenu or separator flag together"

        if submenu:
            self.submenu = listify(submenu)
        else:
            self.href = href
            self.separator = separator

        self.name = name
        self.access_override = access_override
        # Optional callable returning a bool. When set it replaces the
        # default site-section access check, so menu items can be shown
        # based on dynamic / cross-section permissions (e.g. partition
        # owners who hold a row but no site-section flag).
        self.visibility_check = visibility_check

    def append_menu_item(self, m, position=None):
        """
        If we're appending a new menu item, and we aren't a submenu, convert us to one now.
        Create a new submenu and append a new item to it with the same name and href as us.

        Example:
            Original menu:
                (name='Rectangles', href="rectangle.html')

            Append to it a new menu item:
                [name='Squares', href='square.html']

            New result is:
                (name='Rectangles', submenu=
                    [
                        (Name='Rectangles', href="rectangle.html"),
                        (Name='Squares', href="square.html")
                    ]
                )
        """
        if not self.submenu and self.href:
            self.submenu = [MenuItem(name=self.name, href=self.href)]
            self.href = None

        if position:
            self.submenu.insert(position, m)
        else:
            self.submenu.append(m)

    def render_items_filtered_by_current_access(self):
        """
        Returns: dict of menu items which are allowed to be seen by the logged in user's access levels
        """
        out = {}

        # An href can be a callable so the URL can depend on which kind
        # of access the user has (e.g. lottery admin vs partition owner
        # land on different controllers). Resolve once here.
        resolved_href = self.href() if callable(self.href) else self.href

        # A custom visibility callable bypasses the default
        # page-path-based access check. Used for cross-section items
        # like the Hotel lottery link, which is visible to partition
        # owners even though they don't have site-section access to
        # `hotel_lottery_admin`.
        if self.visibility_check is not None:
            if resolved_href and not self.visibility_check():
                return None
        elif self.separator:
            out['separator'] = True
            return out
        else:
            page_path = self.access_override or resolved_href
            if resolved_href and not c.has_section_or_page_access(
                    page_path=page_path.strip('.'), include_read_only=True):
                return None

        out['name'] = self.name
        if self.submenu:
            out['submenu'] = []
            for menu_item in self.submenu:
                filtered_menu_items = menu_item.render_items_filtered_by_current_access()
                if filtered_menu_items:
                    out['submenu'].append(filtered_menu_items)
        else:
            out['href'] = resolved_href

        return out

    def __getitem__(self, key):
        for sm in self.submenu:
            if sm.name == key:
                return sm


def get_external_schedule_menu_name():
    if getattr(c, 'ALT_SCHEDULE_URL', ''):
        try:
            url = urlparse(c.ALT_SCHEDULE_URL)
            return 'View External Public Schedule on {}'.format(url.netloc)
        except Exception:
            log.warning('Menu: Unable to parse ALT_SCHEDULE_URL: "%s"', c.ALT_SCHEDULE_URL)
            return 'View External Public Schedule'

    return 'View Public Schedule'


c.MENU = MenuItem(name='Root', submenu=[
    MenuItem(name='Admin', submenu=[
        MenuItem(name='Admin Accounts', href='../accounts/'),
        MenuItem(name='Access Groups', href='../accounts/access_groups'),
        MenuItem(name='API Access', href='../api/'),
        MenuItem(name='Automated Emails', href='../email_admin/pending'),
        MenuItem(name='Email Queue', href='../email_admin/'),
        MenuItem(name='Feed of Database Changes', href='../registration/feed'),
        MenuItem(name='Watchlist', href='../security_admin/index'),
    ]),

    MenuItem(name='Staffing', submenu=[
        MenuItem(name='Staffers', href='../shifts_admin/staffers'),
        MenuItem(name='Pending Staffers', href='../staffing_admin/pending_badges'),
        MenuItem(name='Departments', href='../dept_admin/'),
        MenuItem(separator=True),
        MenuItem(name='View/Edit Shift Schedule', href='../shifts_admin/'),
        MenuItem(name='Unfilled Shifts', href='../shifts_admin/unfilled_shifts'),
        MenuItem(name='Shift Signups', href='../shifts_admin/signups'),
    ]),

    MenuItem(name='Registration', submenu=[
        MenuItem(name='Attendees', href='../registration/'),
    ]),

    MenuItem(name='Groups', submenu=[
        MenuItem(name='All Groups', href='../group_admin/'),
        MenuItem(name='Dealers', href='../group_admin/index?group_type=dealer', access_override='dealer_admin'),
        MenuItem(name='Checklist Groups', href='../group_admin/index?group_type=checklist',
                 visibility_check=lambda: c.HAS_GUEST_ADMIN_ACCESS or c.HAS_BAND_ADMIN_ACCESS or c.HAS_SHOWCASE_ADMIN_ACCESS),
        MenuItem(name='Staff + Contractors', href='../group_admin/index?group_type=staff', access_override='shifts_admin'),
    ]),

    MenuItem(name='Schedule', submenu=[
        MenuItem(name='Panels', href='../panels_admin/'),
        MenuItem(name=get_external_schedule_menu_name(), href='../schedule/'),
        MenuItem(name='Edit Schedule', href='../schedule/edit'),
        MenuItem(name='Schedule Changes', href='../schedule_reports/'),
    ]),

    MenuItem(name='Statistics', submenu=[
        MenuItem(name='Summary', href='../statistics/'),
        MenuItem(name='Badges Sold Graph', href='../statistics/badges_sold'),
    ]),
])

if c.SHIFT_CHECKIN_ENABLED:
    c.MENU['Staffing'].append_menu_item(MenuItem(name='Shift Check-In/Check-Out', href='../shifts_admin/current'))
    c.MENU['Staffing'].append_menu_item(MenuItem(name='Mobile Shift Check-In', href='../shifts_admin/check_in_badge_num'))


if c.DEPT_CHECKLIST_OPEN or (c.DEPT_CHECKLIST_START and c.DEV_BOX):
    c.MENU['Staffing'].append_menu_item(MenuItem(name='Department Checklists', href='../dept_checklist/overview'), position=3)


if c.GROUPS_ENABLED:
    c.MENU['Registration'].append_menu_item(MenuItem(name='Promo Code Groups',
                                                     href='../registration/promo_code_groups'), position=2)


if c.ATTENDEE_ACCOUNTS_ENABLED:
    c.MENU['Registration'].append_menu_item(MenuItem(name='Attendee Accounts',
                                                     href='../reg_admin/attendee_accounts'), position=1)


if c.BADGE_WAITLIST_ENABLED:
    c.MENU['Registration'].append_menu_item(MenuItem(name='Badge Waitlist Signups',
                                                     href='../reg_admin/waitlist_signups'))


if c.ADMIN_BADGES_NEED_APPROVAL:
    c.MENU['Registration'].append_menu_item(MenuItem(name='Pending Badges',
                                                     href='../registration/pending_badges'), position=1)


if c.ATTRACTIONS_ENABLED:
    c.MENU['Schedule'].append_menu_item(MenuItem(name='Attractions', href='../attractions_admin/'))


# People -> Hotel. Visible to anyone with any kind of hotel-lottery
# access (full lottery admin OR per-partition owner). The href picks
# the right landing controller per request: full admins land on the
# main `hotel_lottery_admin` interface; partition owners land on
# `partition_admin` (their scoped dashboard).
c.MENU['Registration'].append_menu_item(MenuItem(
    name='Hotel',
    href=lambda: ('../hotel_lottery_admin/index'
                  if c.HAS_HOTEL_LOTTERY_ADMIN_ACCESS
                  else '../partition_admin/index'),
    visibility_check=lambda: c.HAS_HOTEL_LOTTERY_ACCESS,
))


if c.BADGE_PRINTING_ENABLED:
    c.MENU.append_menu_item(MenuItem(name='Badge Printing', submenu=[
        MenuItem(name='Printed Badges', href='../badge_printing/'),
        MenuItem(name='Print Jobs', href='../badge_printing/print_jobs_list'),
    ]))

if c.BADGE_PRINTING_ENABLED or c.SPIN_TERMINAL_AUTH_KEY:
    c.MENU['Admin'].append_menu_item(MenuItem(name='Manage Workstations', href='../reg_admin/manage_workstations'))


if c.ART_SHOW_ENABLED:
    c.MENU.append_menu_item(MenuItem(name='Art Show', submenu=[
        MenuItem(name='Applications', href='../art_show_admin/'),
        MenuItem(name='Link to Apply', href='../art_show_applications/', access_override='art_show_admin'),
        MenuItem(name='Artist Ops', href='../art_show_admin/artist_ops'),
        MenuItem(name='Attendee Ops', href='../art_show_admin/attendee_ops'),
        MenuItem(name='Reports', href='../art_show_reports/index'),
        ]))
