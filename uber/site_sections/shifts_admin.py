from collections import defaultdict
from datetime import datetime, timedelta, time
from dateutil import parser as dateparser

import cherrypy
import logging
from sqlalchemy import select, func, literal, or_, and_
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.orm import selectinload, joinedload, defaultload

from uber.config import c
from uber.decorators import ajax, all_renderable, csrf_protected, csv_file, \
    check_can_edit_dept, requires_shifts_admin, site_mappable
from uber.errors import HTTPRedirect
from uber.forms import load_forms
from uber.models import Attendee, BadgeInfo, Department, DeptRole, Job, JobTemplate, Shift
from uber.utils import check, localized_now, redirect_to_allowed_dept, validate_model, date_trunc_day

log = logging.getLogger(__name__)


def job_dict(job, shifts=None):
    return {
        'id': job.id,
        'name': job.name,
        'slots': job.slots,
        'weight': job.weight,
        'restricted': job.restricted,
        'visibility': job.visibility,
        'is_public': job.is_public,
        'required_roles_ids': job.required_roles_ids,
        'timespan': job.timespan(),
        'timespan_with_date': job.timespan(show_date=True),
        'department_id': job.department_id,
        'department_name': job.department_name,
        'start_time': job.start_time,
        'end_time': job.end_time,
        'shifts': [{
            'id': shift.id,
            'rating': shift.rating,
            'worked': shift.worked,
            'comment': shift.comment,
            'worked_label': shift.worked_label,
            'attendee_id': shift.attendee.id,
            'attendee_name': shift.attendee.full_name,
            'attendee_badge': shift.attendee.badge_num,
            'checked_in': shift.checked_in,
            'checked_out': shift.checked_out,
            'checked_in_str': shift.checked_in_local.strftime('%A %-I:%M %p') if shift.checked_in else '',
            'checked_out_str': shift.checked_out_local.strftime('%A %-I:%M %p') if shift.checked_out else '',
        } for shift in job.shifts]
    }

# Return only an updated shift for smaller API traffic payload
def shift_dict(shift):
    return {
        'shift': {
            'id': shift.id,
            'rating': shift.rating,
            'comment': shift.comment,
            'worked': shift.worked,
            'worked_label': shift.worked_label,
            'attendee_id': shift.attendee.id,
            'attendee_name': shift.attendee.full_name,
            'attendee_badge': shift.attendee.badge_num
        }
    }

def update_counts(job, counts):
    counts['all_total'] += job.total_hours
    counts['all_signups'] += job.weighted_hours * len(job.shifts)
    if job.restricted:
        counts['restricted_total'] += job.total_hours
        counts['restricted_signups'] += job.weighted_hours * len(job.shifts)
    else:
        counts['regular_total'] += job.total_hours
        counts['regular_signups'] += job.weighted_hours * len(job.shifts)


@all_renderable()
class Root:
    @requires_shifts_admin
    def index(self, session, department_id=None, message='', time=None):
        redirect_to_allowed_dept(session, department_id, 'index')

        if department_id == 'None':
            department_id = ''
        elif department_id == 'All':
            department_id = None

        jobs = []
        dept_shifts_days = []

        initial_date = max(datetime.now(c.EVENT_TIMEZONE), c.SHIFTS_EPOCH)
        if time:
            initial_date = max(initial_date, datetime.strptime(time, "%Y-%m-%dT%H:%M:%S%z"))

        if department_id:
            department = session.get(Department, department_id, options=[
                selectinload(Department.dept_checklist_items), selectinload(Department.job_templates)]
            )
        else:
            department = None
        by_start = defaultdict(list)
        times = [c.EPOCH + timedelta(hours=i) for i in range(c.CON_LENGTH)]

        if department_id != '' and department_id is not None:
            jobs = session.jobs(department_id).all()
            for job in jobs:
                by_start[job.start_time_local].append(job)
            dept_shifts_days = session.query(date_trunc_day(Job.start_time)).filter(
                Job.department_id == department.id
                ).group_by(date_trunc_day(Job.start_time)).order_by(date_trunc_day(Job.start_time)).all()

        try:
            checklist = session.checklist_status('creating_shifts', department_id)
        except ValueError:
            checklist = {'conf': None, 'relevant': False, 'completed': None}

        return {
            'department_id': 'All' if department_id is None else department_id,
            'department': department,
            'normal': [j for j in jobs],
            'checklist': department_id and checklist,
            'times': [(t, t + timedelta(hours=1), by_start[t]) for i, t in enumerate(times)],
            'jobs': jobs,
            'message': message,
            'initial_date': initial_date,
            'dept_shifts_days': dept_shifts_days,
        }

    @requires_shifts_admin
    def signups(self, session, department_id=None, message='', toggle_filter=''):
        if not toggle_filter:
            redirect_to_allowed_dept(session, department_id, 'signups')

        if department_id == 'None':
            department_id = ''
        elif department_id == 'All':
            department_id = None

        cherrypy.session['prev_department_id'] = department_id

        for filter in ['signups_show_past_shifts', 'signups_show_restricted',
                       'signups_show_nonpublic', 'signups_show_filled_shifts']:
            cherrypy.session.setdefault(filter, True)

        if toggle_filter:
            cherrypy.session[toggle_filter] = not cherrypy.session.get(toggle_filter)

        show_past_shifts = cherrypy.session.get('signups_show_past_shifts')
        show_restricted = cherrypy.session.get('signups_show_restricted')
        show_nonpublic = cherrypy.session.get('signups_show_nonpublic')

        jobs = []

        if department_id != '':
            job_filters = [Job.department_id == department_id] if department_id else []
            if not show_past_shifts:
                job_filters.append(Job.start_time > localized_now() - timedelta(hours=2))
            if not show_restricted:
                job_filters.append(Job.restricted == False)  # noqa: E712
            if not show_nonpublic:
                job_filters.append(Job.department_id.in_(
                    select(Department.id).where(
                        Department.solicits_volunteers == True)))  # noqa: E712

            jobs = session.jobs().filter(*job_filters)

        try:
            checklist = session.checklist_status('postcon_hours', department_id)
        except ValueError:
            checklist = {'conf': None, 'relevant': False, 'completed': None}

        return {
            'message': message,
            'department_id': 'All' if department_id is None else department_id,
            'show_past_shifts': show_past_shifts,
            'show_filled_shifts': cherrypy.session.get('signups_show_filled_shifts'),
            'show_restricted': show_restricted,
            'show_nonpublic': show_nonpublic,
            'attendees': session.staffers_for_dropdown(department_id),
            'jobs': [job_dict(job) for job in jobs],
            'checklist': department_id and checklist
        }

    @requires_shifts_admin
    def unfilled_shifts(self, session, department_id=None, message='', toggle_filter=''):
        """
        This page is very similar to the signups view, but this is for STOPS to assign on-call
        volunteers to shifts onsite, so all the default values need to be the exact opposite.

        We also don't want the filters to interfere with the signups view so we store them separately.
        """
        if not toggle_filter:
            redirect_to_allowed_dept(session, department_id, 'unfilled_shifts')

        if department_id == 'None':
            department_id = ''
        elif department_id == 'All':
            department_id = None

        for filter in ['unfilled_show_past_shifts', 'unfilled_show_restricted', 'unfilled_show_nonpublic']:
            cherrypy.session.setdefault(filter, False)

        if toggle_filter:
            cherrypy.session[toggle_filter] = not cherrypy.session.get(toggle_filter)

        show_past_shifts = cherrypy.session.get('unfilled_show_past_shifts')
        show_restricted = cherrypy.session.get('unfilled_show_restricted')
        show_nonpublic = cherrypy.session.get('unfilled_show_nonpublic')

        jobs = []

        if department_id != '':
            job_filters = [Job.department_id == department_id] if department_id else []
            if not show_past_shifts:
                job_filters.append(Job.start_time > localized_now() - timedelta(hours=2))
            if not show_restricted:
                job_filters.append(Job.restricted == False)  # noqa: E712
            if not show_nonpublic:
                job_filters.append(Job.department_id.in_(
                    select(Department.id).where(
                        Department.solicits_volunteers == True)))  # noqa: E712

            jobs = session.jobs().filter(*job_filters)

        return {
            'message': message,
            'department_id': 'All' if department_id is None else department_id,
            'show_past_shifts': show_past_shifts,
            'show_restricted': show_restricted,
            'show_nonpublic': show_nonpublic,
            'attendees': session.staffers_for_dropdown(),
            'jobs': [job_dict(job) for job in jobs],
        }

    @requires_shifts_admin
    def staffers(self, session, department_id=None, message=''):
        redirect_to_allowed_dept(session, department_id, 'staffers')

        if department_id == 'None':
            department_id = ''
        elif department_id == 'All':
            department_id = None

        attendees = []
        counts = defaultdict(int)
        requested_count = 0

        if department_id:
            department = session.get(Department, department_id,
                                     options=[selectinload(Department.unassigned_explicitly_requesting_attendees)])
            if not department:
                department_id = ''

        if department_id != '':
            dept_filter = [] if department_id == None else [  # noqa: E711
                Attendee.dept_memberships.any(department_id=department_id)]
            attendees = session.staffers(pending=True).filter(*dept_filter).options(
                selectinload(Attendee.dept_memberships_with_role)
            ).all()
            requested_count = None if not department_id else len(
                [a for a in department.unassigned_explicitly_requesting_attendees if a.is_valid])
            for attendee in attendees:
                if session.admin_has_staffer_access(attendee) or department_id:
                    attendee.is_dept_head_here = attendee.is_dept_head_of(department_id) if department_id \
                        else attendee.is_dept_head
                    attendee.trusted_here = attendee.has_role_in(department_id) if department_id \
                        else attendee.has_role_somewhere
                    attendee.hours_here = attendee.weighted_hours_in(department_id)
                else:
                    attendees.remove(attendee)

            for job in session.jobs(department_id):
                update_counts(job, counts)

        try:
            checklist = session.checklist_status('assigned_volunteers', department_id)
        except ValueError:
            checklist = {'conf': None, 'relevant': False, 'completed': None}

        return {
            'counts': counts,
            'department_id': 'All' if department_id is None else department_id,
            'attendees': attendees,
            'emails': ','.join(a.email for a in attendees),
            'emails_with_shifts': ','.join([a.email for a in attendees if department_id and a.hours_here]),
            'requested_count': requested_count,
            'checklist': checklist,
            'message': message,
        }

    @requires_shifts_admin
    def current(self, session, department_id=None, view_day=None, view_time=None, message=''):
        redirect_to_allowed_dept(session, department_id, 'current')

        if department_id == 'None':
            department_id = ''
        elif department_id == 'All':
            department_id = None

        cherrypy.session['prev_department_id'] = department_id

        jobs = []
        job_dicts = []
        on_shift = set()
        jobs_by_name = defaultdict(list)
        now = localized_now()
        view_dt = None

        if view_day or view_time:
            day = datetime.strptime(view_day, '%Y%m%d').date() if view_day else now.date()
            time = datetime.strptime(view_time, '%H').time() if view_time else now.time()
            ref_dt = c.EVENT_TIMEZONE.localize(datetime.combine(day, time))
            view_dt = ref_dt
        else:
            if now < c.SHIFTS_EPOCH:
                ref_dt = c.SHIFTS_EPOCH
                view_dt = c.SHIFTS_EPOCH
            else:
                ref_dt = now

        if department_id != '':
            job_filters = [Job.department_id == department_id] if department_id else []

            # Currently active jobs and jobs starting in the next hour
            job_filters.append(or_(and_(Job.start_time <= ref_dt, Job.end_time > ref_dt),
                                   and_(Job.start_time > ref_dt, Job.start_time < ref_dt + timedelta(hours=1))))

            jobs = session.jobs().filter(*job_filters)

        for job in jobs:
            # TODO: Optimize by using the job dict for building the other views
            job_dicts.append(job_dict(job))
            on_shift.update([(shift.attendee, shift, shift.job) for shift in job.shifts])
            jobs_by_name[job.name].extend([shift for shift in job.shifts])

        return {
            'message': message,
            'department_id': 'All' if department_id is None else department_id,
            'view_dt': view_dt,
            'attendees': session.staffers_for_dropdown(department_id),
            'jobs': job_dicts,
            'on_shift': on_shift,
            'jobs_by_name': jobs_by_name,
        }

    @ajax
    def get_current_shift(self, session, badge_num):
        if not badge_num.isdigit():
            return {'success': False, 'message': "Invalid badge number."}

        attendee = session.query(Attendee).join(Attendee.active_badge).filter(BadgeInfo.ident == badge_num).first()
        if not attendee:
            return {'success': False, 'message': f'No attendee has badge number {badge_num}.'}
        if not attendee.has_badge:
            return {'success': False, 'message': f'{attendee.full_name}\'s badge is currently \
                    {attendee.badge_status_label} and cannot sign up for shifts.'}
        if not attendee.shifts:
            return {'success': False, 'message': f'{attendee.full_name} does not have any shifts.'}

        current_shift = session.query(Shift).filter(Shift.attendee_id == attendee.id).join(
            Shift.job).filter(Job.start_time < localized_now() + timedelta(minutes=30), Job.end_time > localized_now()).options(
                joinedload(Shift.job)).first()
        if not current_shift:
            # Fallback to any 'open' shifts so we can check people out, even if it's late
            current_shift = session.query(Shift).filter(Shift.checked_in != None, Shift.checked_out == None).first()

        if not current_shift:
            return {'success': False, 'message': f'{attendee.full_name} does not have any shifts currently active or starting in the next 30 minutes.'}

        return {'success': True, 'result': {
            'shift_id': current_shift.id,
            'department': current_shift.job.department_name,
            'attendee_name': attendee.full_name,
            'badge_num': badge_num,
            'shift_name': current_shift.job.name,
            'shift_timespan': current_shift.job.timespan(),
            'checked_in': current_shift.checked_in_local.strftime('%A %-I:%M %p'),
        }}

    @ajax
    def check_in_shift(self, session, id):
        shift = session.get(Shift, id, options=[joinedload(Shift.attendee), joinedload(Shift.job)])
        if not shift:
            return {'success': False, 'message': f"Shift {id} not found."}

        if not c.DEV_BOX:
            # Check that it makes sense to check this shift in now
            # Late check-ins are allowed as long as the shift is or was recently active, on the assumption that
            # the staffer arrived on time and the check-in process is just being done late
            if shift.job.start_time > localized_now() + timedelta(hours=1):
                return {'success': False, 'message': "This shift does not start for at least another hour."}
            if shift.job.end_time < localized_now() + timedelta(minutes=15):
                return {'success': False, 'message': "This shift ended over 15 minutes ago."}

        if shift.checked_in:
            return {'success': False, 'message': f"{shift.attendee.full_name} has already been checked in for this shift."}

        shift.checked_in = localized_now()
        session.add(shift)
        session.commit()
        return {'success': True, 'message': f"{shift.attendee.full_name} is now checked in for their {shift.job.name} \
                shift at {shift.job.start_time_local.strftime('%-I:%M %p')}.",
                'new_status': f"Checked In {shift.checked_in_local.strftime("%-I:%M %p")}"}

    @ajax
    def check_out_shift(self, session, id):
        shift = session.get(Shift, id, options=[joinedload(Shift.attendee), joinedload(Shift.job)])
        if not shift:
            return {'success': False, 'message': f"Shift {id} not found."}

        if not shift.checked_in:
            return {'success': False, 'message': f"{attendee.full_name} is not checked in for this shift."}

        if shift.checked_out:
            return {'success': False, 'message': f"{shift.attendee.full_name} has already been checked out for this shift."}

        shift.checked_out = localized_now()
        session.add(shift)
        session.commit()
        return {'success': True, 'message': f"{shift.attendee.full_name} is now checked out of their \
                {shift.job.start_time_local.strftime('%-I:%M %p')} {shift.job.name} shift.",
                'new_status': f"Checked Out {shift.checked_out_local.strftime("%-I:%M %p")}"}

    @ajax
    def undo_check_in_out(self, session, id, undo_action='check_in'):
        shift = session.get(Shift, id, options=[joinedload(Shift.attendee)])
        if not shift:
            return {'success': False, 'message': f"Shift {id} not found."}

        if undo_action == 'check_in':
            if shift.checked_out:
                return {'success': False, 'message': f'{shift.attendee.full_name} is already checked out. Please undo their check-out first.'}
            shift.checked_in = None
            session.add(shift)
            session.commit()
            return {'success': True, 'message': f'{shift.attendee.full_name} successfully un-checked-in.',
                    'new_status': f"Not Checked In"}

        if undo_action == 'check_out':
            shift.checked_out = None
            session.add(shift)
            session.commit()
            return {'success': True, 'message': f'{shift.attendee.full_name} successfully un-checked-out.',
                    'new_status': f"Checked In {shift.checked_in_local.strftime("%A %-I:%M %p")}"}

        return {'success': False, 'message': f"Undo action not specified or invalid."}

    def check_in_badge_num(self, session, message=''):
        return {
            'message': message
        }

    def goto_volunteer_checklist(self, id):
        raise HTTPRedirect('../staffing/index?id={}', id)

    @ajax
    def update_shifts_info(self, session, id, nonshift_hours, admin_notes, for_review=None):
        attendee = session.attendee(id, allow_invalid=True)
        attendee.nonshift_minutes = int(float(nonshift_hours or 0) * 60)
        attendee.admin_notes = admin_notes
        if for_review is not None:
            attendee.for_review = for_review
        session.commit()
        return {'success': True, 'message': 'Non-shift hours and admin notes updated'}

    @ajax
    def assign_shift(self, session, staffer_id, job_id, badge_num=None):
        if not staffer_id and badge_num:
            if not badge_num.isdigit():
                return {'success': False, 'message': "Invalid badge number."}
    
            attendee = session.query(Attendee).join(Attendee.active_badge).filter(BadgeInfo.ident == badge_num).first()
            if not attendee:
                return {'success': False, 'message': f'No attendee has badge number {badge_num}.'}
            staffer_id = attendee.id

        message = session.assign(staffer_id, job_id)
        if message:
            return {'success': False, 'message': message}
        else:
            session.commit()
            shift = session.query(Shift).filter(Shift.attendee_id == staffer_id, Shift.job_id == job_id).options(
                joinedload(Shift.job), joinedload(Shift.attendee).joinedload(Attendee.active_badge)
            ).first()
            log.error(shift.job.slots_taken)
            return {
                'success': True,
                'message': f'{shift.attendee.full_name} is now signed up for the \
                    {shift.job.timespan()} {shift.job.name} shift.',
                'shift_info': {
                    'shift_id': shift.id,
                    'job_id': shift.job.id,
                    'department_name': shift.job.department_name,
                    'attendee_full_name': shift.attendee.full_name,
                    'attendee_badge_printed_name': shift.attendee.badge_printed_name,
                    'attendee_badge_num': shift.attendee.badge_num,
                    'job_name': shift.job.name,
                    'job_start_time': shift.job.start_time_local.strftime('%A %-I:%M %p'),
                    'job_end_time': shift.job.end_time_local.strftime('%A %-I:%M %p'),
                    'job_timespan': shift.job.timespan(),
                    'slots_taken': shift.job.slots_taken,
                    'slots_left': 1 if not shift.job.slots else shift.job.slots_untaken,
                    'has_slots': shift.job.slots != 0,
                }}

    @ajax
    def unassign_shift(self, session, id):
        shift = session.get(Shift, id, options=[joinedload(Shift.attendee), joinedload(Shift.job)])
        attendee = shift.attendee
        job = shift.job
        session.delete(shift)
        session.commit()
        return {
            'success': True,
            'message': f'{attendee.full_name} successfully unassigned from the {job.timespan()} {job.name} shift.',
            'job_info': {
                'has_slots': job.slots != 0,
                'slots_taken': job.slots_taken,
                'slots_left': job.slots_untaken,
                'job_id': job.id,
                'department_name': job.department_name,
                'job_name': job.name,
                'job_start_time': job.start_time_local.strftime('%A %-I:%M %p'),
                'job_end_time': job.end_time_local.strftime('%A %-I:%M %p'),
                'job_timespan': job.timespan(),
            }}

    @requires_shifts_admin
    def form(self, session, message='', **params):
        defaults = {}
        if params.get('id') == 'None' and cherrypy.request.method != 'POST':
            defaults = cherrypy.session.get('job_defaults', defaultdict(dict))[params['department_id']]
            params.update(defaults)

        default_depts = session.admin_attendee().depts_where_can_admin
        department = default_depts[0] if default_depts else None

        if params.get('id') in [None, '', 'None']:
            job = Job()
        else:
            job = session.get(Job, params.get('id'), options=[
                defaultload(Job.department).selectinload(Department.dept_roles),
                defaultload(Job.department).selectinload(Department.job_templates)
            ])
            department = job.department
        
        if params.get('department_id'):
            department = session.get(Department, params['department_id'], options=[
                selectinload(Department.dept_roles), selectinload(Department.job_templates)
            ])

        if not department:
            raise HTTPRedirect('index?message={}', "Please select a department.")

        forms = load_forms(params, job, ['JobInfo'])

        if cherrypy.request.method == 'POST':
            for form in forms.values():
                form.populate_obj(job, is_admin=True)
            job.department = department
            session.add(job)

            if not job.is_new:
                job.fill_gaps(session)

            if params.get('id') == 'None':
                defaults = cherrypy.session.get('job_defaults', defaultdict(dict))
                defaults[params['department_id']] = {field: getattr(job, field) for field in c.JOB_DEFAULTS if getattr(job, field) is not None}
                cherrypy.session['job_defaults'] = defaults
            tgt_start_time = job.start_time_local.strftime("%Y-%m-%dT%H:%M:%S%z")
            raise HTTPRedirect('index?department_id={}&time={}', job.department.id, tgt_start_time)

        return {
            'job': job,
            'department': department,
            'forms': forms,
            'message': message,
            'defaults': 'defaults' in locals() and defaults
        }
    
    @ajax
    def validate_job(self, session, form_list=[], **params):
        if params.get('id') in [None, '', 'None']:
            job = Job()
        else:
            job = session.job(params.get('id'))

        if not form_list:
            form_list = ['JobInfo']
        elif isinstance(form_list, str):
            form_list = [form_list]

        forms = load_forms(params, job, form_list)
        all_errors = validate_model(session, forms, job, is_admin=True)

        if all_errors:
            return {"error": all_errors}

        return {"success": True}
    
    @requires_shifts_admin
    def template(self, session, message='', **params):
        default_depts = session.admin_attendee().depts_where_can_admin
        department = default_depts[0] if default_depts else None
        num_jobs = 0

        if params.get('id') in [None, '', 'None']:
            job_template = JobTemplate()
        else:
            job_template = session.get(JobTemplate, params.get('id'), options=[
                defaultload(JobTemplate.department).selectinload(Department.dept_roles)
            ])
            num_jobs = session.query(Job).filter(Job.job_template_id == params.get('id')).count()
            department = job_template.department

        if params.get('department_id'):
            department = session.get(Department, params['department_id'], options=[selectinload(Department.dept_roles)])

        if not department:
            raise HTTPRedirect('index?message={}', "Please select a department.")

        forms = load_forms(params, job_template, ['JobTemplateInfo'])

        if cherrypy.request.method == 'POST':
            for form in forms.values():
                form.populate_obj(job_template, is_admin=True)
            job_template.department_id = department.id
            session.add(job_template)

            if job_template.is_new or job_template.needs_refresh:
                job_template.create_jobs(session)
            else:
                job_template.update_jobs(session)

            raise HTTPRedirect('index?department_id={}&message={}', job_template.department_id,
                               f"Job template saved.")

        return {
            'job_template': job_template,
            'num_jobs': num_jobs,
            'department': department,
            'forms': forms,
            'message': message,
        }
    
    @ajax
    def validate_job_template(self, session, form_list=[], **params):
        if params.get('id') in [None, '', 'None']:
            job_template = JobTemplate()
        else:
            job_template = session.job_template(params.get('id'))

        if not form_list:
            form_list = ['JobTemplateInfo']
        elif isinstance(form_list, str):
            form_list = [form_list]

        forms = load_forms(params, job_template, form_list)
        all_errors = validate_model(session, forms, job_template, is_admin=True)

        if all_errors:
            return {"error": all_errors}

        return {"success": True}

    def staffers_by_job(self, session, id, message=''):
        job = session.job(id)
        return {
            'job':       job,
            'message':   message,
            'attendees': job.capable_volunteers_opts
        }

    @csrf_protected
    def delete(self, session, id):
        job = session.job(id)

        message = check_can_edit_dept(session, job.department, override_access='full_shifts_admin')
        if message:
            raise HTTPRedirect('index?department_id={}&time={}&message={}',
                               job.department_id, job.start_time_local.strftime("%Y-%m-%dT%H:%M:%S%z"),
                               message)

        for shift in job.shifts:
            session.delete(shift)
        session.delete(job)
        raise HTTPRedirect('index?department_id={}&time={}',
                           job.department_id,
                           job.start_time_local.strftime("%Y-%m-%dT%H:%M:%S%z"))

    @csrf_protected
    def delete_template(self, session, id):
        template = session.job_template(id)

        message = check_can_edit_dept(session, template.department, override_access='full_shifts_admin')
        if message:
            raise HTTPRedirect('index?department_id={}&message={}',
                               template.department_id, message)

        session.delete(template)
        raise HTTPRedirect('index?department_id={}&message={}',
                           template.department_id,
                           "Job template deleted.")
    
    @csrf_protected
    def delete_template_cascade(self, session, id):
        template = session.job_template(id)

        message = check_can_edit_dept(session, template.department, override_access='full_shifts_admin')
        if message:
            raise HTTPRedirect('index?department_id={}&message={}',
                               template.department_id, message)
        
        job_count = len(template.jobs)
        for job in template.jobs:
            session.delete(job)

        session.delete(template)
        raise HTTPRedirect('index?department_id={}&message={}',
                           template.department_id,
                           f"Job template and {job_count} job(s) deleted.")

    @csrf_protected
    def assign_from_job(self, session, job_id, staffer_id):
        message = session.assign(staffer_id, job_id) or 'Staffer assigned to shift'
        raise HTTPRedirect('staffers_by_job?id={}&message={}', job_id, message)

    @csrf_protected
    def unassign_from_job(self, session, id):
        shift = session.shift(id)
        session.delete(shift)
        raise HTTPRedirect('staffers_by_job?id={}&message={}', shift.job_id, 'Staffer unassigned')

    @ajax
    def assign(self, session, job_id, staffer_id):
        message = session.assign(staffer_id, job_id)
        if message:
            return {'error': message}
        else:
            return job_dict(session.job(job_id))

    @ajax
    def unassign(self, session, id):
        try:
            shift = session.shift(id)
            session.delete(shift)
            session.commit()
        except Exception:
            return {'error': 'Shift was already deleted'}
        else:
            return job_dict(session.job(shift.job_id))

    @ajax
    def set_worked(self, session, id, status):
        try:
            shift = session.shift(id)
            shift.worked = int(status)
            if shift.worked == c.SHIFT_UNMARKED:
                shift.rating = c.UNRATED
                shift.comment = ''
            session.commit()
        except Exception:
            return {'error': 'Unexpected error setting status'}
        else:
            return job_dict(session.job(shift.job_id))

    @ajax
    def rate(self, session, shift_id, rating, comment=''):
        try:
            shift = session.shift(shift_id)
            shift.rating, shift.comment = int(rating), comment
            session.commit()
        except Exception:
            return {'error': 'Unexpected error setting shift rating'}
        else:
            return shift_dict(shift)

    def summary(self, session):
        departments = defaultdict(lambda: defaultdict(int))
        for job in session.jobs():
            update_counts(job, departments[job.department_name])
            update_counts(job, departments['All Departments Combined'])

        return {
            'departments': sorted(departments.items(), key=lambda d: d[1]['regular_signups'] - d[1]['regular_total'])}

    def all_shifts(self, session):
        departments = session.query(Department).options(
            selectinload(Department.jobs)).order_by(Department.name)
        return {
            'depts': [(d.name, d.jobs) for d in departments]
        }

    @csv_file
    def shift_schedule_csv(self, out, session, department_id=None, day='all', **params):
        filters = []

        if day != 'all':
            date = datetime.combine(datetime.strptime(day, '%Y-%m-%d'), datetime.min.time()).replace(tzinfo=c.EVENT_TIMEZONE)
            filters.extend([Job.start_time >= date, Job.start_time < date + timedelta(days=1)])
        if department_id:
            filters.append(Job.department_id == department_id)
        
        jobs = session.query(Job).filter(*filters).order_by(Job.start_time).order_by(Job.name)

        header_row = ["Name", "Description", "Start Time", "Duration", "Extra 15?", "Slots"]
        if c.SHIFT_WEIGHTING_ENABLED:
            header_row.append("Weight")
        header_row.extend(["Roles", "All or Any Roles"])

        out.writerow(header_row)
        
        for job in jobs:
            duration_str = f"{job.duration // 60} hours"
            if job.duration % 60:
                duration_str += f" {job.duration % 60} minutes"
            row = [job.name, job.description, job.start_time_local.strftime('%Y-%m-%d %-I:%M %p'),
                   duration_str, job.extra15, job.slots]
            if c.SHIFT_WEIGHTING_ENABLED:
                row.append(job.weight)
            row.extend([job.required_roles_labels, "All" if job.all_roles_required else "Any"])
            out.writerow(row)

    @site_mappable
    @csv_file
    def unique_jobs_csv(self, out, session, department_id='All', **params):
        unique_jobs_query = session.query(Job.department_name, Job.name, Job.description,
                                          func.string_agg(DeptRole.name, aggregate_order_by(' / ', DeptRole.name)).label('required_roles')
                                          ).outerjoin(Job.required_roles).group_by(Job.id).distinct()
        out.writerow(['Department', 'Job Name', 'Description', 'Required Roles'])

        if department_id and department_id != 'All':
            unique_jobs_query = unique_jobs_query.filter(Job.department_id == department_id)
        
        for dept_name, job_name, desc, roles in unique_jobs_query.all():
            out.writerow([dept_name, job_name, desc, roles])


