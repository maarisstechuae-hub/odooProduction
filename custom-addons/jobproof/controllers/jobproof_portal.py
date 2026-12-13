import base64
import binascii
import functools
import logging
import mimetypes
import time
from datetime import date, datetime, timedelta
from urllib.parse import quote

import pytz

from odoo import http, fields, _
from odoo.exceptions import AccessDenied, UserError
from odoo.http import content_disposition, request
from odoo.tools import consteq

_logger = logging.getLogger(__name__)

SESSION_KEY = 'jobproof_inspector_id'
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
date_max = date.max


def portal_inspector_required(func):
    """Gate a page on the inspector session held in the Odoo cookie.

    Inspectors have no res.users account, so they cannot use Odoo's own login.
    Keeping their employee id in the session gives them a normal web session
    without opening the backend to them.
    """

    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        employee_id = request.session.get(SESSION_KEY)
        employee = request.env['hr.employee'].sudo().browse(employee_id).exists() \
            if employee_id else None
        if not employee or not employee.jobproof_is_inspector or not employee.active:
            request.session.pop(SESSION_KEY, None)
            return request.redirect('/jobproof/login')
        return func(self, employee, *args, **kwargs)

    return wrapper


class JobproofPortal(http.Controller):
    """The inspector's browser workspace.

    A phone is the wrong tool for correcting a forty-line checklist that came
    back from a manager. The same inspection the app created is editable here,
    on a keyboard, and submitted from the same button.
    """

    def _values(self, employee=None, **extra):
        values = {'inspector': employee, 'company': request.env.company}
        values.update(extra)
        return values

    # ------------------------------------------------------------------
    # Session
    # ------------------------------------------------------------------
    @http.route('/jobproof', type='http', auth='public', website=True,
                sitemap=False)
    def index(self, **kwargs):
        if request.session.get(SESSION_KEY):
            return request.redirect('/jobproof/tasks')
        return request.redirect('/jobproof/login')

    @http.route('/jobproof/login', type='http', auth='public', methods=['GET'],
                website=True, sitemap=False)
    def login_form(self, error=None, **kwargs):
        if request.session.get(SESSION_KEY):
            return request.redirect('/jobproof/tasks')
        return request.render('jobproof.portal_login', self._values(error=error))

    @http.route('/jobproof/login', type='http', auth='public',
                methods=['POST'], website=True, csrf=True)
    def login_submit(self, **post):
        login = (post.get('login') or '').strip()
        try:
            employee = request.env['hr.employee'].sudo()._jobproof_authenticate(
                login, post.get('password') or '')
        except AccessDenied:
            return request.render('jobproof.portal_login', self._values(
                error=_('Invalid username or password.'), login=login))
        request.session[SESSION_KEY] = employee.id
        employee.sudo().jobproof_last_login = fields.Datetime.now()
        return request.redirect('/jobproof/tasks')

    @http.route('/jobproof/logout', type='http', auth='public', website=True,
                sitemap=False)
    def logout(self, **kwargs):
        request.session.pop(SESSION_KEY, None)
        return request.redirect('/jobproof/login')

    # ------------------------------------------------------------------
    # Work: the same four lists as the phone app
    # ------------------------------------------------------------------
    def _my_tasks(self, employee):
        return request.env['jobproof.task'].sudo().search([
            ('inspector_id', '=', employee.id),
            ('state', 'not in', ('cancelled', 'draft')),
        ])

    def _counts(self, tasks):
        return {
            'todo': len(tasks.filtered(lambda t: t.state in ('assigned', 'rejected'))),
            'drafts': len(tasks.filtered(lambda t: t.state == 'in_progress')),
        }

    def _month_grid(self, live, selected, today, month=None):
        """The month calendar above the jobs, as in the phone app: Monday
        first, each day carrying how many inspections fall on it. `month`
        (YYYY-MM) browses away from the selected day's month."""
        try:
            shown = fields.Date.from_string('%s-01' % month) if month else selected
        except ValueError:
            shown = selected
        shown = shown.replace(day=1)
        start = shown - timedelta(days=shown.weekday())
        cells = [start + timedelta(days=i) for i in range(42)]
        # Drop a trailing week made only of next month's days.
        if all(c.month != shown.month for c in cells[35:]):
            cells = cells[:35]
        per_day = {}
        for task in live:
            if task.inspection_date:
                per_day[task.inspection_date] = per_day.get(task.inspection_date, 0) + 1
        weeks = [[{
            'date': c,
            'count': per_day.get(c, 0),
            'in_month': c.month == shown.month,
            'today': c == today,
        } for c in cells[w:w + 7]] for w in range(0, len(cells), 7)]
        return weeks, shown

    @http.route('/jobproof/tasks', type='http', auth='public', methods=['GET'],
                website=True, sitemap=False)
    @portal_inspector_required
    def tasks(self, employee, day=None, month=None, submitted=None, **kwargs):
        """Jobs: the inspector's board, one day at a time."""
        tasks = self._my_tasks(employee)
        today = fields.Date.context_today(request.env['jobproof.task'])
        try:
            selected = fields.Date.from_string(day) if day else today
        except ValueError:
            selected = today
        live = tasks.filtered(lambda t: t.state != 'approved' or (
            t.approved_on and (today - t.approved_on.date()).days <= 7))
        weeks, shown = self._month_grid(live, selected, today, month)
        on_day = live.filtered(lambda t: t.inspection_date == selected)
        overdue = tasks.filtered(lambda t: t.state in ('assigned', 'in_progress', 'rejected')
                                 and t.inspection_date
                                 and t.inspection_date < today)
        undated = live.filtered(lambda t: not t.inspection_date)
        hour = datetime.now(pytz.timezone(employee.tz or 'UTC')).hour
        greeting = (_('Good morning') if hour < 12 else
                    _('Good afternoon') if hour < 17 else _('Good evening'))
        return request.render('jobproof.portal_jobs', self._values(
            employee, tab='jobs', counts=self._counts(tasks),
            weeks=weeks, shown=shown,
            prev_month=(shown - timedelta(days=1)).replace(day=1),
            next_month=(shown + timedelta(days=31)).replace(day=1),
            greeting=greeting,
            selected=selected, today=today, on_day=on_day, overdue=overdue,
            undated=undated, waiting_on_me=len(tasks.filtered(
                lambda t: t.state in ('assigned', 'in_progress', 'rejected'))),
            submitted=submitted and request.env['jobproof.task'].sudo().browse(
                int(submitted)).exists()))

    @http.route('/jobproof/todo', type='http', auth='public', methods=['GET'],
                website=True, sitemap=False)
    @portal_inspector_required
    def todo(self, employee, **kwargs):
        tasks = self._my_tasks(employee)
        return request.render('jobproof.portal_list', self._values(
            employee, tab='todo', counts=self._counts(tasks),
            heading=_('To Do'),
            intro=_('Assigned to you and not started yet, or returned for correction.'),
            empty=_('Nothing waiting on you. Inspections appear as soon as they are assigned.'),
            items=tasks.filtered(lambda t: t.state in ('rejected', 'assigned'))
                       .sorted(lambda t: (t.state != 'rejected',
                                          t.inspection_date or date_max))))

    @http.route('/jobproof/drafts', type='http', auth='public', methods=['GET'],
                website=True, sitemap=False)
    @portal_inspector_required
    def drafts(self, employee, **kwargs):
        tasks = self._my_tasks(employee)
        return request.render('jobproof.portal_list', self._values(
            employee, tab='drafts', counts=self._counts(tasks),
            heading=_('Drafts'),
            intro=_('Started but not submitted. Pick up where you left off, here or in the app.'),
            empty=_('No unfinished drafts. Use "Save draft" on any checklist to stop part-way.'),
            items=tasks.filtered(lambda t: t.state == 'in_progress')
                       .sorted(lambda t: t.draft_saved_on or t.write_date, reverse=True)))

    @http.route('/jobproof/history', type='http', auth='public', methods=['GET'],
                website=True, sitemap=False)
    @portal_inspector_required
    def history(self, employee, **kwargs):
        tasks = self._my_tasks(employee)
        return request.render('jobproof.portal_list', self._values(
            employee, tab='history', counts=self._counts(tasks),
            heading=_('History'),
            intro=_('Submitted inspections. Certificates download once the manager approves.'),
            empty=_('Nothing submitted yet.'),
            items=tasks.filtered(lambda t: t.state in ('submitted', 'approved'))
                       .sorted(lambda t: t.submitted_on or t.write_date, reverse=True)[:100]))

    def _task_for(self, employee, task_id):
        task = request.env['jobproof.task'].sudo().browse(task_id)
        if not task.exists() or task.inspector_id.id != employee.id \
                or task.state in ('draft', 'cancelled'):
            return None
        return task

    @http.route('/jobproof/task/<int:task_id>', type='http', auth='public',
                methods=['GET'], website=True, sitemap=False)
    @portal_inspector_required
    def task_detail(self, employee, task_id, error=None, **kwargs):
        task = self._task_for(employee, task_id)
        if not task:
            return request.redirect('/jobproof/tasks')
        return request.render('jobproof.portal_task_detail', self._values(
            employee, tab=None, counts=self._counts(self._my_tasks(employee)),
            task=task, previous=task._previous_inspection(), error=error))

    @http.route('/jobproof/task/<int:task_id>/start', type='http', auth='public',
                methods=['POST'], website=True, csrf=True)
    @portal_inspector_required
    def task_start(self, employee, task_id, copy_previous=None, **kwargs):
        """Start (or continue) the checklist, optionally from last time's answers."""
        task = self._task_for(employee, task_id)
        if not task:
            return request.redirect('/jobproof/tasks')
        notice = None
        if task.state == 'assigned':
            task.action_start()
            if copy_previous:
                previous = task.previous_answers()
                if previous.get('answers'):
                    task._apply_mobile_payload({'answers': previous['answers']})
                    task.action_save_draft()
                    notice = 'copied'
        return request.redirect('/jobproof/task/%s/fill%s' % (
            task.id, '?copied=1' if notice else ''))

    @http.route('/jobproof/task/<int:task_id>/fill', type='http', auth='public',
                methods=['GET'], website=True, sitemap=False)
    @portal_inspector_required
    def task_form(self, employee, task_id, saved=None, copied=None, error=None,
                  review=None,**kwargs):
        task = self._task_for(employee, task_id)
        if not task:
            return request.redirect('/jobproof/tasks')
        if task.state == 'assigned':
            task.action_start()
        if task.state not in ('in_progress', 'rejected'):
            return request.redirect('/jobproof/task/%s' % task.id)
        return request.render('jobproof.portal_task_form', self._values(
            employee, tab=None, counts=self._counts(self._my_tasks(employee)),
            task=task, sections=task.answers_by_section(), saved=saved,
            review=bool(review),
            copied=copied and task._previous_inspection(), error=error))

    @http.route('/jobproof/task/<int:task_id>/save', type='http',
                auth='public', methods=['POST'], website=True, csrf=True)
    @portal_inspector_required
    def task_save(self, employee, task_id, **post):
        task = self._task_for(employee, task_id)
        if not task:
            return request.redirect('/jobproof/tasks')
        if task.state not in ('in_progress', 'rejected', 'assigned'):
            return request.redirect('/jobproof/task/%s' % task.id)

        submit = bool(post.get('submit_for_approval'))
        review = bool(post.get('review_document'))
        try:
            with request.env.cr.savepoint():
                payload = self._read_post(task, post)
                task._apply_mobile_payload(payload)
                if submit:
                    task.action_submit()
                else:
                    # Save draft and Review document both save the draft
                    task.action_save_draft()
        except UserError as exc:
            return request.render('jobproof.portal_task_form', self._values(
                employee, tab=None, counts=self._counts(self._my_tasks(employee)),
                task=task, sections=task.answers_by_section(), error=str(exc)))
        except Exception as exc:  # noqa: BLE001 - never show a 500 to a visitor
            _logger.exception('Portal save failed for task %s', task_id)
            return request.render('jobproof.portal_task_form', self._values(
                employee, tab=None, counts=self._counts(self._my_tasks(employee)),
                task=task, sections=task.answers_by_section(),
                error=_('Could not save: %s', exc)))

        if submit:
            return request.redirect('/jobproof/tasks?submitted=%s' % task.id)
        return request.redirect('/jobproof/task/%s/fill?saved=1%s' % (
            task.id, '&review=1' if review else ''))

    @http.route('/jobproof/task/<int:task_id>/discard', type='http',
                auth='public', methods=['POST'], website=True, csrf=True)
    @portal_inspector_required
    def task_discard(self, employee, task_id, **kwargs):
        task = self._task_for(employee, task_id)
        if not task:
            return request.redirect('/jobproof/drafts')
        try:
            task.action_discard_draft()
        except UserError as exc:
            return request.redirect('/jobproof/task/%s?error=%s' % (
                task.id, quote(str(exc))))
        return request.redirect('/jobproof/todo')

    @http.route('/jobproof/task/<int:task_id>/attachment/<string:code>',
                type='http', auth='public', methods=['GET'], sitemap=False)
    @portal_inspector_required
    def task_attachment(self, employee, task_id, code, **kwargs):
        task = self._task_for(employee, task_id)
        answer = task and task.answer_ids.filtered(
            lambda a: a.question_id.code == code)[:1]
        if not answer or not answer.attachment:
            return request.not_found()
        content = base64.b64decode(answer.attachment)
        if answer.question_type == 'attachment':
            filename = answer.attachment_name or '%s.bin' % code
            mimetype = mimetypes.guess_type(filename)[0] or 'application/octet-stream'
            return request.make_response(content, headers=[
                ('Content-Type', mimetype),
                ('Content-Disposition', content_disposition(filename)),
                ('Cache-Control', 'no-store')])
        return request.make_response(content, headers=[
            ('Content-Type', 'image/jpeg' if content[:3] == b'\xff\xd8\xff'
             else 'image/png'),
            ('Cache-Control', 'no-store')])

    # @http.route('/jobproof/task/<int:task_id>/certificate', type='http',
    #             auth='public', methods=['GET'], sitemap=False)
    # @portal_inspector_required
    # def task_certificate(self, employee, task_id, download=None, **kwargs):
    #     """The inspector's own copy of an approved certificate."""
    #     task = self._task_for(employee, task_id)
    #     if not task:
    #         return request.not_found()
    #     try:
    #         content, filename = task.certificate_pdf()
    #     except UserError:
    #         return request.redirect('/jobproof/task/%s' % task.id)
    #     disposition = 'attachment' if download else 'inline'
    #     return request.make_response(content, headers=[
    #         ('Content-Type', 'application/pdf'),
    #         ('Content-Length', len(content)),
    #         ('Content-Disposition', '%s; filename="%s"' % (disposition, filename)),
    #     ])

    @http.route('/jobproof/task/<int:task_id>/certificate', type='http',
            auth='public', methods=['GET'], sitemap=False)
    @portal_inspector_required
    def task_certificate(self, employee, task_id, download=None, preview=None, **kwargs):
        """The approved certificate, or a draft preview for the Review popup."""
        task = self._task_for(employee, task_id)
        if not task:
            return request.not_found()
        is_preview = bool(preview)
        try:
            content, filename = task.certificate_pdf(preview=is_preview)
        except UserError as exc:
            if not is_preview:
                return request.redirect('/jobproof/task/%s' % task.id)
            return request.make_response(
                str(exc), headers=[('Content-Type', 'text/plain; charset=utf-8')], status=400)
        except Exception:  # noqa: BLE001 - LibreOffice failure / timeout
            if not is_preview:
                raise
            _logger.exception('Draft preview failed for task %s', task_id)
            return request.make_response(
                    _('The document could not be prepared. Please try again.'),
                headers=[('Content-Type', 'text/plain; charset=utf-8')], status=500)
        disposition = 'attachment' if download else 'inline'
        return request.make_response(content, headers=[
        ('Content-Type', 'application/pdf'),
        ('Content-Length', len(content)),
        ('Content-Disposition', '%s; filename="%s"' % (disposition, filename)),
        ('Cache-Control', 'no-store'),
    ])

    # ------------------------------------------------------------------
    # Profile
    # ------------------------------------------------------------------
    @http.route('/jobproof/profile', type='http', auth='public', methods=['GET'],
                website=True, sitemap=False)
    @portal_inspector_required
    def profile(self, employee, saved=None, **kwargs):
        return request.render('jobproof.portal_profile', self._values(
            employee, tab='profile', counts=self._counts(self._my_tasks(employee)),
            saved=saved))

    @http.route('/jobproof/profile/signature', type='http', auth='public',
                methods=['POST'], website=True, csrf=True)
    @portal_inspector_required
    def profile_signature(self, employee, signature=None, **kwargs):
        raw = (signature or '').split('base64,')[-1]
        if raw:
            try:
                base64.b64decode(raw, validate=True)
            except (binascii.Error, ValueError):
                raw = ''
        if raw:
            employee.sudo().jobproof_signature = raw
            return request.redirect('/jobproof/profile?saved=1')
        return request.redirect('/jobproof/profile')

    @http.route('/jobproof/profile/signature.png', type='http', auth='public',
                methods=['GET'], sitemap=False)
    @portal_inspector_required
    def profile_signature_image(self, employee, **kwargs):
        signature = employee.sudo().jobproof_signature
        if not signature:
            return request.not_found()
        return request.make_response(base64.b64decode(signature), headers=[
            ('Content-Type', 'image/png'), ('Cache-Control', 'no-store')])

    def _read_post(self, task, post):
        """Shape an HTML form post like the payload the app sends.

        One intake path for both clients: whatever the browser posts has to go
        through the same validation the phone does, or the two drift and the
        browser becomes the way to submit an incomplete checklist.
        """
        answers = {}
        for answer in task.answer_ids:
            code = answer.question_id.code
            qtype = answer.question_type
            remark = post.get('r_%s' % code)
            if qtype == 'pass_fail':
                value = {'verdict': post.get('v_%s' % code) or ''}
            elif qtype == 'yesno':
                # Yes/No radios: nothing chosen posts nothing, which keeps an
                # untouched question unanswered rather than a silent "No".
                if ('v_%s' % code) not in post:
                    continue
                value = {'bool': post.get('v_%s' % code) == '1'}
            elif qtype == 'attachment':
                # A real file field: nothing chosen means "keep what is there".
                upload = post.get('f_%s' % code)
                data = upload.read() if hasattr(upload, 'read') else b''
                if not data:
                    if remark is not None and answer.attachment:
                        answer.remark = remark
                    continue
                if len(data) > MAX_ATTACHMENT_BYTES:
                    raise UserError(_('%s is larger than 20 MB.', upload.filename or code))
                value = {'value': base64.b64encode(data).decode(),
                         'name': upload.filename or '%s.bin' % code}
            elif qtype in ('photo', 'signature'):
                # The browser sends a resized image as a data URL; nothing
                # posted means "unchanged", never "remove".
                data = post.get('v_%s' % code)
                if not data:
                    if remark is not None and answer.attachment:
                        answer.remark = remark
                    continue
                value = {'value': data, 'name': '%s.%s' % (
                    code, 'png' if qtype == 'signature' else 'jpg')}
            elif qtype == 'checklist_item':
                # Grab all checked values sent with this name
                checked_items = request.httprequest.form.getlist('v_%s' % code)
                value = {'value': checked_items}    
            else:
                if ('v_%s' % code) not in post:
                    continue
                value = {'value': post.get('v_%s' % code)}
            if remark is not None:
                value['remark'] = remark
            answers[code] = value

        payload = {
            'customer_name': post.get('customer_name'),
            'location': post.get('location'),
            'inspection_date': post.get('inspection_date') or None,
            'timesheet_number': post.get('timesheet_number'),
            'customer_signatory': post.get('customer_signatory'),
            'answers': answers,
        }
        for key in ('customer_signature', 'inspector_signature'):
            if post.get(key):
                payload[key] = post[key]
        return payload

    # ------------------------------------------------------------------
    # Certificate
    # ------------------------------------------------------------------
    @http.route('/jobproof/certificate/<int:task_id>/view', type='http',
                auth='public', methods=['GET'], sitemap=False)
    def certificate_link(self, task_id, exp=None, token=None, download=None, **kwargs):
        """A signed, short-lived certificate link opened by the phone's browser."""
        task = request.env['jobproof.task'].sudo().browse(task_id).exists()
        try:
            expires = int(exp or 0)
        except ValueError:
            expires = 0
        if not task or not token or expires < time.time() \
                or not consteq(task._certificate_token(expires), token):
            return request.make_response(
                _('This certificate link has expired. Open it again from the app.'),
                headers=[('Content-Type', 'text/plain; charset=utf-8')], status=403)
        try:
            content, filename = task.certificate_pdf()
        except UserError:
            return request.not_found()
        disposition = 'attachment' if download else 'inline'
        return request.make_response(content, headers=[
            ('Content-Type', 'application/pdf'),
            ('Content-Length', len(content)),
            ('Content-Disposition', '%s; filename="%s"' % (disposition, filename)),
            ('Cache-Control', 'no-store'),
        ])

    @http.route('/jobproof/certificate/<int:task_id>', type='http',
                auth='user', methods=['GET'])
    def certificate(self, task_id, download=None, format=None, **kwargs):
        """Preview and download are the same bytes; only the header differs."""
        task = request.env['jobproof.task'].browse(task_id)
        if not task.exists():
            return request.not_found()
        try:
            task.check_access('read')
        except Exception:  # noqa: BLE001 - an access error is a not-found here
            return request.not_found()
        try:
            if format == 'docx':
                content, filename = task.sudo().certificate_docx()
            else:
                content, filename = task.sudo().certificate_pdf()
        except UserError as exc:
            return request.make_response(
                _('This certificate cannot be issued yet.\n\n%s') % exc,
                headers=[('Content-Type', 'text/plain; charset=utf-8')])
        disposition = (f'attachment; filename="{filename}"' if download
                       else f'inline; filename="{filename}"')
        mimetype = ('application/vnd.openxmlformats-officedocument.wordprocessingml.document'
                    if format == 'docx' else 'application/pdf')
        return request.make_response(content, headers=[
            ('Content-Type', mimetype),
            ('Content-Length', len(content)),
            ('Content-Disposition', disposition),
        ])
