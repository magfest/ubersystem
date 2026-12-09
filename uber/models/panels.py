import re
from datetime import datetime, timedelta

from pytz import UTC
from sqlalchemy.schema import ForeignKey, Table, UniqueConstraint, Index
from sqlalchemy.types import Boolean, Integer, Uuid, String, DateTime
from sqlalchemy.ext.hybrid import hybrid_property
from typing import ClassVar

from uber.config import c
from uber.decorators import presave_adjustment
from uber.models import MagModel
from uber.models.types import (utcnow, Choice, DefaultColumn as Column, MultiChoice, UniqueList,
                               DefaultField as Field, DefaultRelationship as Relationship)


__all__ = ['AssignedPanelist', 'Event', 'EventLocation', 'EventFeedback', 'PanelApplicant', 'PanelApplication']


# Many to many association table to tie Panel Applicants with Panel Applications
panel_applicant_application = Table(
    'panel_applicant_application',
    MagModel.metadata,
    Column('panel_applicant_id', Uuid(as_uuid=False), ForeignKey('panel_applicant.id')),
    Column('panel_application_id', Uuid(as_uuid=False), ForeignKey('panel_application.id')),
    UniqueConstraint('panel_applicant_id', 'panel_application_id'),
    Index('ix_admin_panel_application_panel_applicant_id', 'panel_applicant_id'),
    Index('ix_admin_panel_application_panel_application_id', 'panel_application_id'),
)


class EventLocation(MagModel, table=True):
    department_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='department.id', nullable=True)
    department: 'Department' = Relationship(back_populates="locations")

    name: str = ''
    room: str = ''
    tracks: str = Field(sa_column=Column(MultiChoice(c.EVENT_TRACK_OPTS)), default='')

    events: list['Event'] = Relationship(
        back_populates="location")
    attractions: list['AttractionEvent'] = Relationship(
        back_populates="location")

    @property
    def schedule_name(self):
        if self.room:
            return f"{self.name} ({self.room})"
        return self.name
    
    def update_events(self, session):
        orig_dept_id = self.orig_value_of('department_id')
        orig_tracks = set([int(i) for i in str(self.orig_value_of('tracks')).split(',') if i])
        new_tracks = set(self.tracks_ints)
        
        if self.department_id == orig_dept_id and new_tracks == orig_tracks:
            return
        
        remove_tracks = orig_tracks - new_tracks
        add_tracks = new_tracks - orig_tracks

        for event in self.events:
            event_updated = False

            if event.department_id == orig_dept_id:
                event.department_id = self.department_id
                event_updated = True
            
            event_old_tracks = set(event.tracks_ints)
            if remove_tracks:
                event.tracks = ','.join(map(str, list(set(event.tracks_ints) - remove_tracks)))
            if add_tracks:
                event.tracks = ','.join(map(str, event.tracks_ints + list(add_tracks)))

            if set(event.tracks_ints) != event_old_tracks:
                event_updated = True

            if event_updated:
                event.last_updated = datetime.now(UTC)
                session.add(event)


class Event(MagModel, table=True):
    event_location_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='event_location.id', nullable=True)
    location: 'EventLocation' = Relationship(back_populates="events", sa_relationship_kwargs={'lazy': 'joined'})

    department_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='department.id', nullable=True)
    department: 'Department' = Relationship(back_populates="events")

    attraction_event_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attraction_event.id', nullable=True, unique=True)
    attraction: 'AttractionEvent' = Relationship(back_populates="schedule_item", sa_relationship_kwargs={'lazy': 'joined', 'single_parent': True})

    start_time: datetime = Field(sa_type=DateTime(timezone=True))
    duration: int = 60
    name: str = ''
    description: str = ''
    public_description: str = ''
    tracks: str = Field(sa_column=Column(MultiChoice(c.EVENT_TRACK_OPTS)), default='')

    assigned_panelists: list['AssignedPanelist'] = Relationship(
        back_populates="event", sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})
    applications: list['PanelApplication'] = Relationship(
        back_populates="event")
    panel_feedback: list['EventFeedback'] = Relationship(
        back_populates="event", sa_relationship_kwargs={'cascade': 'all,delete-orphan', 'passive_deletes': True})
    guest: 'GuestGroup' = Relationship(back_populates="event")

    @property
    def minutes(self):
        minutes = set()
        for i in range(int(self.duration)):
            minutes.add(self.start_time + timedelta(minutes=i))
        return minutes

    @property
    def end_time(self):
        return self.start_time + timedelta(minutes=self.duration)
    
    @property
    def location_name(self):
        if self.location:
            return self.location.schedule_name
        return "No Location"

    @property
    def guidebook_data(self):
        # This is for a Guidebook Sessions export, so it's not the same as a custom list
        from uber.utils import normalize_newlines

        description = self.public_description or self.description
        tracks = self.tracks_labels
        panel_tracks = set()
        for app in self.applications:
            potential_tracks = app.granular_rating_ints + [app.noise_level] + [app.presentation]
            for track in potential_tracks:
                label = c.EVENT_TRACKS.get(track, None)
                if label:
                    panel_tracks.add(label)
        
        # Sorted: set order varies by process, and sync checks compare this dict as a whole.
        tracks = sorted(set(tracks) | panel_tracks)

        return {
            'name': self.name,
            'start_date': self.start_time_local.strftime('%m/%d/%Y'),
            'start_time': self.start_time_local.strftime('%I:%M %p'),
            'end_date': self.end_time_local.strftime('%m/%d/%Y'),
            'end_time': self.end_time_local.strftime('%I:%M %p'),
            'location': self.location_name,
            'track': '; '.join(tracks),
            'description': normalize_newlines(description),
            }

    @property
    def guidebook_name(self):
        return self.name

    @property
    def guidebook_desc(self):
        return self.public_description or self.description


class AssignedPanelist(MagModel, table=True):
    attendee_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee.id', ondelete='CASCADE')
    attendee: 'Attendee' = Relationship(back_populates="assigned_panelists", sa_relationship_kwargs={'lazy': 'joined'})

    event_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='event.id', ondelete='CASCADE')
    event: 'Event' = Relationship(back_populates="assigned_panelists", sa_relationship_kwargs={'lazy': 'joined'})

    def __repr__(self):
        if self.attendee:
            return '<{} panelisting {}>'.format(
                self.attendee.full_name, self.event.name)
        else:
            return super(AssignedPanelist, self).__repr__()


class PanelApplication(MagModel, table=True):
    event_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='event.id', nullable=True)
    event: 'Event' = Relationship(back_populates="applications", sa_relationship_kwargs={'lazy': 'joined'})
    
    poc_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee.id', nullable=True)
    poc: 'Attendee' = Relationship(back_populates="panel_applications")

    submitter_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='panel_applicant.id', nullable=True)

    attendee_account_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee_account.id', nullable=True)
    attendee_account: 'AttendeeAccount' = Relationship(back_populates="panel_applications")

    name: str = ''
    length: int = Field(sa_column=Column(Choice(c.PANEL_LENGTH_OPTS)), default=c.SIXTY_MIN)
    length_text: str = ''
    length_reason: str = ''
    description: str = ''
    public_description: str = ''
    unavailable: str = ''
    available: str = ''
    affiliations: str = ''
    past_attendance: str = ''
    department: str = Field(sa_type=UniqueList, default='')
    department_name: str = ''
    rating: int = Field(sa_column=Column(Choice(c.PANEL_RATING_OPTS)), default=c.UNRATED)
    granular_rating: str = Field(sa_column=Column(MultiChoice(c.PANEL_CONTENT_OPTS)), default='')
    presentation: int = Field(sa_column=Column(Choice(c.PRESENTATION_OPTS)))
    other_presentation: str = ''
    noise_level: int = Field(sa_column=Column(Choice(c.NOISE_LEVEL_OPTS)))
    tech_needs: str = Field(sa_column=Column(MultiChoice(c.TECH_NEED_OPTS)), default='')
    other_tech_needs: str = ''
    need_tables: bool = False
    tables_desc: str = ''
    has_cost: bool = False
    is_loud: bool = False
    tabletop: bool = False
    cost_desc: str = ''
    livestream: int = Field(sa_column=Column(Choice(c.LIVESTREAM_OPTS)), default=c.OPT_IN)
    record: int = Field(sa_column=Column(Choice(c.LIVESTREAM_OPTS)), default=c.OPT_IN)
    panelist_bringing: str = ''
    extra_info: str = ''
    applied: datetime = Field(sa_type=DateTime(timezone=True), default_factory=lambda: datetime.now(UTC))
    accepted: datetime | None = Field(sa_type=DateTime(timezone=True), nullable=True)
    confirmed: datetime | None = Field(sa_type=DateTime(timezone=True), nullable=True)
    status: int = Field(sa_column=Column(Choice(c.PANEL_APP_STATUS_OPTS)), default=c.PENDING, admin_only=True)
    comments: str = ''
    tags: str = Field(sa_type=UniqueList, default='')

    applicants: list['PanelApplicant'] = Relationship(
        back_populates="applications",
        sa_relationship_kwargs={'lazy': 'selectin', 'secondary': 'panel_applicant_application'})

    email_model_name: ClassVar = 'app'

    @presave_adjustment
    def update_event_info(self):
        updated = False
        if self.event:
            for key in ['name', 'description', 'public_description']:
                if getattr(self.event, key, '') != getattr(self, key, ''):
                    updated = True
                    setattr(self.event, key, getattr(self, key, ''))
        if updated:
            self.event.last_updated = datetime.now(UTC)
    
    @presave_adjustment
    def set_default_dept(self):
        if len(c.PANELS_DEPT_OPTS) <= 1 and not self.department:
            self.department = c.get_panels_id

    @presave_adjustment
    def set_record(self):
        if len(c.LIVESTREAM_OPTS) > 2 and not self.record:
            self.record = c.OPT_OUT
    
    def add_credentials_to_desc(self):
        description = self.public_description or self.description
        panelist_creds = []

        existing_panelist_creds = re.search('\\nPanelists: .*$', description)
        if existing_panelist_creds:
            return

        def generate_creds(p):
            text = p.display_name
            if p.occupation or p.website:
                text += " ["
                if p.occupation:
                    text += p.occupation + (', ' if p.website else '')
                if p.website:
                    text += p.website
                text += "]"
            return text

        if self.submitter.display_name:
            panelist_creds.append(generate_creds(self.submitter))
        for panelist in [a for a in self.other_panelists if a.display_name]:
            panelist_creds.append(generate_creds(panelist))
        
        if panelist_creds:
            description += f"\n\nPanelists: {' | '.join(panelist_creds)}"
            self.public_description = description
    
    @presave_adjustment
    def set_dept_name(self):
        from uber.models import Session

        if not self.department:
            dept_name = 'N/A'
        elif self.department in [str(c.PANELS), c.PANELS]:
            dept_name = 'Panels'
        else:
            with Session() as session:
                dept_name = session.department(self.department).name

        self.department_name = dept_name

    @property
    def managing_accounts(self):
        return [self.attendee_account] if self.attendee_account else []

    @property
    def email(self):
        return self.submitter.email if self.submitter else ''

    @property
    def submitter(self):
        for a in self.applicants:
            if a.id == self.submitter_id:
                return a
        return None

    @property
    def group(self):
        if self.submitter and self.submitter.attendee:
            return self.submitter.attendee.group

    @property
    def other_panelists(self):
        return [a for a in self.applicants if a.id != self.submitter_id]

    @property
    def matched_attendees(self):
        return [a.attendee for a in self.applicants if a.attendee_id]

    @property
    def unmatched_applicants(self):
        return [a for a in self.applicants if not a.attendee_id]

    @property
    def confirm_deadline(self):
        if c.PANELS_CONFIRM_DEADLINE and self.has_been_accepted and not self.confirmed and not (self.group and self.group.guest):
            confirm_deadline = timedelta(days=c.PANELS_CONFIRM_DEADLINE)
            return self.accepted + confirm_deadline

    @property
    def after_confirm_deadline(self):
        return self.confirm_deadline and self.confirm_deadline < datetime.now(UTC)

    @hybrid_property
    def has_been_accepted(self):
        return self.status == c.ACCEPTED


class PanelApplicant(MagModel, table=True):
    attendee_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee.id', ondelete='SET NULL', nullable=True)
    attendee: 'Attendee' = Relationship(back_populates="panel_applicants", sa_relationship_kwargs={'lazy': 'joined'})

    submitter: bool = False
    first_name: str = ''
    last_name: str = ''
    email: str = ''
    cellphone: str = ''
    communication_pref: str = Field(sa_column=Column(MultiChoice(c.COMMUNICATION_PREF_OPTS)), default='')
    other_communication_pref: str = ''
    requested_accessibility_services: bool = False
    pronouns: str = Field(sa_column=Column(MultiChoice(c.PRONOUN_OPTS)), default='')
    other_pronouns: str = ''
    occupation: str = ''
    website: str = ''
    other_credentials: str = ''
    guidebook_bio: str = ''
    display_name: str = ''
    social_media_info: str = ''

    applications: list['PanelApplication'] = Relationship(
        back_populates="applicants",
        sa_relationship_kwargs={'lazy': 'selectin', 'secondary': 'panel_applicant_application'})

    @property
    def has_credentials(self):
        return any([self.occupation, self.website, self.other_credentials])

    @property
    def full_name(self):
        return self.first_name + ' ' + self.last_name

    @property
    def confirmed_application_names(self):
        return [app.name for app in self.applications if app.confirmed]
    
    @property
    def accepted_applications(self):
        return [app for app in self.applications if app.status == c.ACCEPTED]
    
    def check_if_still_submitter(self, app_id):
        for app in self.applications:
            if app_id != app.id and app.submitter_id == self.id:
                return
        self.submitter = False


class EventFeedback(MagModel, table=True):
    event_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='event.id', ondelete='CASCADE')
    event: 'Event' = Relationship(back_populates="panel_feedback")

    attendee_id: str | None = Field(sa_type=Uuid(as_uuid=False), foreign_key='attendee.id', ondelete='CASCADE')
    attendee: 'Attendee' = Relationship(back_populates="panel_feedback")

    headcount_starting: int = 0
    headcount_during: int = 0
    comments: str = ''
    rating: int = Field(sa_column=Column(Choice(c.PANEL_FEEDBACK_OPTS)), default=c.UNRATED)
