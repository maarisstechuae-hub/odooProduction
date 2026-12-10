import base64
import binascii
import functools
import json
import logging
import mimetypes

from odoo import http, fields, _
from odoo.exceptions import AccessDenied, UserError
from odoo.http import content_disposition, request

_logger = logging.getLogger(__name__)


def json_response(payload, status=200):
    return request.make_response(
        json.dumps(payload, default=str),
        headers=[('Content-Type', 'application/json'),
                 ('Cache-Control', 'no-store')],
        status=status)


def api_error(message, status=400, code='error'):
    return json_response({'success': False, 'error': message, 'code': code},
                         status=status)


def read_json_body():
    try:
        raw = request.httprequest.get_data(as_text=True) or '{}'
        return json.loads(raw)
    except ValueError:
        return None


def inspector_required(func):
    """Resolve the bearer token to an inspector, or refuse.

    Inspectors are hr.employee records rather than res.users: they sign into a
    phone, not into Odoo, and giving every field inspector a backend seat is
    both expensive and a wider door than the job needs.
    """

    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        header = request.httprequest.headers.get('Authorization', '')
        token = header[7:].strip() if header.lower().startswith('bearer ') else ''
        employee = request.env['hr.employee'].sudo()._resolve_token(token)
        if not employee:
            return api_error('Your session has expired. Sign in again.',
                             status=401, code='token_invalid')
        return func(self, employee, *args, **kwargs)

    return wrapper


class JobproofApi(http.Controller):
    """The REST surface the JobProof phone app talks to."""

    # ------------------------------------------------------------------
    # Session
    # ------------------------------------------------------------------
    @http.route('/api/v1/jp/login', type='http', auth='public',
                methods=['POST'], csrf=False, cors='*')
    def login(self, **kwargs):
        version_err = self._check_app_version()
        if version_err:
            return version_err
        payload = read_json_body()
        if payload is None:
            return api_error('Malformed JSON body.')
        try:
            employee = request.env['hr.employee'].sudo()._jobproof_authenticate(
                (payload.get('login') or '').strip(), payload.get('password') or '')
        except AccessDenied as exc:
            return api_error(str(exc), status=401, code='invalid_credentials')
        token = employee._issue_token()
        if payload.get('expo_push_token'):
            employee.sudo().jobproof_push_token = payload['expo_push_token']
        return json_response({'success': True, 'token': token,
                              'user': employee.to_mobile_dict()})

    @http.route('/api/v1/jp/me', type='http', auth='public', methods=['GET'],
                csrf=False, cors='*')
    @inspector_required
    def me(self, employee, **kwargs):
        return json_response({'success': True, 'user': employee.to_mobile_dict()})

    @http.route('/api/v1/jp/logout', type='http', auth='public',
                methods=['POST'], csrf=False, cors='*')
    @inspector_required
    def logout(self, employee, **kwargs):
        employee.action_revoke_token()
        return json_response({'success': True})

    # ------------------------------------------------------------------
    # Work
    # ------------------------------------------------------------------
    @http.route('/api/v1/jp/tasks', type='http', auth='public',
                methods=['GET'], csrf=False, cors='*')
    @inspector_required
    def list_tasks(self, employee, **kwargs):
        """Everything assigned to this inspector, newest job first."""
        version_err = self._check_app_version()
        if version_err:
            return version_err
        tasks = request.env['jobproof.task'].sudo().search([
            ('inspector_id', '=', employee.id),
            ('state', 'not in', ('cancelled',)),
        ])
        return json_response({
            'success': True,
            'tasks': [t.to_mobile_dict() for t in tasks],
        })

    def _task_for(self, employee, task_id):
        task = request.env['jobproof.task'].sudo().browse(task_id)
        if not task.exists() or task.inspector_id.id != employee.id:
            return None
        return task

    @http.route('/api/v1/jp/tasks/<int:task_id>', type='http', auth='public',
                methods=['GET'], csrf=False, cors='*')
    @inspector_required
    def get_task(self, employee, task_id, **kwargs):
        task = self._task_for(employee, task_id)
        if not task:
            return api_error('Inspection not found.', status=404,
                             code='task_not_found')
        if task.state in ('assigned',):
            # Opening it is starting it: the answer sheet and the defaults have
            # to exist before the first field is typed into.
            task.action_start()
        return json_response({'success': True,
                              'task': task.to_mobile_dict(include_checklist=True)})

    @http.route('/api/v1/jp/tasks/<int:task_id>/save', type='http',
                auth='public', methods=['POST'], csrf=False, cors='*')
    @inspector_required
    def save_task(self, employee, task_id, **kwargs):
        """Save progress without submitting. Merges, never replaces."""
        task = self._task_for(employee, task_id)
        if not task:
            return api_error('Inspection not found.', status=404,
                             code='task_not_found')
        if task.state in ('submitted', 'approved', 'cancelled'):
            # Once it is with the manager it is frozen. Editing underneath a
            # reviewer means they approve something other than what they read;
            # a correction has to come back through a rejection.
            return api_error(
                'This inspection has already been submitted and cannot be '
                'changed. Ask your manager to return it if it needs a '
                'correction.', status=409, code='locked')
        payload = read_json_body()
        if payload is None:
            return api_error('Malformed JSON body.')
        try:
            with request.env.cr.savepoint():
                task._apply_mobile_payload(payload)
                task.action_save_draft()
        except UserError as exc:
            return api_error(str(exc), status=422, code='validation_failed')
        except Exception as exc:  # noqa: BLE001 - never leak a traceback
            _logger.exception('Save failed for task %s', task_id)
            return api_error('Could not save: %s' % exc, status=500)
        return json_response({'success': True,
                              'task': task.to_mobile_dict()})

    @http.route('/api/v1/jp/tasks/<int:task_id>/submit', type='http',
                auth='public', methods=['POST'], csrf=False, cors='*')
    @inspector_required
    def submit_task(self, employee, task_id, **kwargs):
        task = self._task_for(employee, task_id)
        if not task:
            return api_error('Inspection not found.', status=404,
                             code='task_not_found')
        payload = read_json_body() or {}
        try:
            with request.env.cr.savepoint():
                task._apply_mobile_payload(payload)
                task.action_submit()
        except UserError as exc:
            return api_error(str(exc), status=422, code='validation_failed')
        except Exception as exc:  # noqa: BLE001
            _logger.exception('Submit failed for task %s', task_id)
            return api_error('Could not submit: %s' % exc, status=500)
        return json_response({'success': True, 'task': task.to_mobile_dict()})

    @http.route('/api/v1/jp/tasks/<int:task_id>/discard', type='http',
                auth='public', methods=['POST'], csrf=False, cors='*')
    @inspector_required
    def discard_task(self, employee, task_id, **kwargs):
        """Throw a draft away; the inspection goes back to To Do."""
        task = self._task_for(employee, task_id)
        if not task:
            return api_error('Inspection not found.', status=404,
                             code='task_not_found')
        try:
            with request.env.cr.savepoint():
                task.action_discard_draft()
        except UserError as exc:
            return api_error(str(exc), status=409, code='not_a_draft')
        return json_response({'success': True, 'task': task.to_mobile_dict()})

    @http.route('/api/v1/jp/tasks/<int:task_id>/previous', type='http',
                auth='public', methods=['GET'], csrf=False, cors='*')
    @inspector_required
    def previous_answers(self, employee, task_id, **kwargs):
        """The last approved answers for the same equipment, to start from."""
        task = self._task_for(employee, task_id)
        if not task:
            return api_error('Inspection not found.', status=404,
                             code='task_not_found')
        return json_response({'success': True, 'previous': task.previous_answers()})

    @http.route('/api/v1/jp/tasks/<int:task_id>/attachment/<string:code>',
                type='http', auth='public', methods=['GET'], csrf=False, cors='*')
    @inspector_required
    def answer_attachment(self, employee, task_id, code, **kwargs):
        """A photo or signature already saved on an answer."""
        task = self._task_for(employee, task_id)
        answer = task and task.answer_ids.filtered(
            lambda a: a.question_id.code == code)[:1]
        if not answer or not answer.attachment:
            return api_error('No attachment.', status=404, code='not_found')
        content = base64.b64decode(answer.attachment)
        if answer.question_type == 'attachment':
            filename = answer.attachment_name or '%s.bin' % code
            return request.make_response(content, headers=[
                ('Content-Type', mimetypes.guess_type(filename)[0] or 'application/octet-stream'),
                ('Content-Disposition', content_disposition(filename)),
                ('Cache-Control', 'no-store')])
        return request.make_response(content, headers=[
            ('Content-Type', 'image/jpeg' if content[:3] == b'\xff\xd8\xff'
             else 'image/png'),
            ('Cache-Control', 'no-store')])

    @http.route('/api/v1/jp/tasks/<int:task_id>/certificate-link', type='http',
                auth='public', methods=['GET'], csrf=False, cors='*')
    @inspector_required
    def certificate_link(self, employee, task_id, **kwargs):
        """Preview and download links for the phone's browser."""
        task = self._task_for(employee, task_id)
        if not task:
            return api_error('Inspection not found.', status=404, code='task_not_found')
        try:
            links = task.certificate_links()
        except UserError as exc:
            return api_error(str(exc), status=409, code='not_approved')
        return json_response({'success': True, **links})

    @http.route('/api/v1/jp/tasks/<int:task_id>/certificate', type='http',
                auth='public', methods=['GET'], csrf=False, cors='*')
    @inspector_required
    def certificate(self, employee, task_id, **kwargs):
        """The approved certificate as a PDF, for the inspector to keep or share."""
        task = self._task_for(employee, task_id)
        if not task:
            return api_error('Inspection not found.', status=404,
                             code='task_not_found')
        try:
            content, filename = task.certificate_pdf()
        except UserError as exc:
            return api_error(str(exc), status=409, code='not_approved')
        return request.make_response(content, headers=[
            ('Content-Type', 'application/pdf'),
            ('Content-Length', len(content)),
            ('Content-Disposition', 'attachment; filename="%s"' % filename),
            ('Cache-Control', 'no-store')])

    # ------------------------------------------------------------------
    # Profile
    # ------------------------------------------------------------------
    @http.route('/api/v1/jp/push-token', type='http', auth='public',
                methods=['POST'], csrf=False, cors='*')
    @inspector_required
    def register_push_token(self, employee, **kwargs):
        payload = read_json_body()
        token = (payload or {}).get('expo_push_token')
        if not token:
            return api_error('expo_push_token is required.')
        employee.sudo().jobproof_push_token = token
        return json_response({'success': True})

    @http.route('/api/v1/jp/me/signature', type='http', auth='public',
                methods=['GET'], csrf=False, cors='*')
    @inspector_required
    def my_signature(self, employee, **kwargs):
        signature = employee.sudo().jobproof_signature
        if not signature:
            return api_error('No signature on file.', status=404, code='not_found')
        return request.make_response(base64.b64decode(signature), headers=[
            ('Content-Type', 'image/png'), ('Cache-Control', 'no-store')])

    @http.route('/api/v1/jp/me/signature', type='http', auth='public',
                methods=['POST'], csrf=False, cors='*')
    @inspector_required
    def set_my_signature(self, employee, **kwargs):
        """Draw the signature once; every certificate after this uses it."""
        raw = ((read_json_body() or {}).get('signature') or '').split('base64,')[-1]
        try:
            base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError):
            return api_error('The signature image is not valid.')
        if not raw:
            return api_error('signature is required.')
        employee.sudo().jobproof_signature = raw
        return json_response({'success': True, 'user': employee.to_mobile_dict()})

    @http.route('/api/v1/jp/masters', type='http', auth='public',
                methods=['GET'], csrf=False, cors='*')
    @inspector_required
    def masters(self, employee, **kwargs):
        """The small lookups the app needs offline."""
        partners = request.env['res.partner'].sudo().search(
            [('jobproof_is_customer', '=', True)], limit=500)
        return json_response({
            'success': True,
            'customers': [{'id': p.id, 'name': p.display_name} for p in partners],
        })

    @http.route('/api/v1/jp/app-version', type='http', auth='public',
                methods=['GET'], csrf=False)
    def mobile_app_version(self, **kwargs):
        params = request.env['ir.config_parameter'].sudo()
        latest_version = params.get_param('jobproof.mobile_latest_version', '1.5.0')
        apk_url = params.get_param(
            'jobproof.mobile_apk_url',
            '%s/jobproof/static/app/siteproof.apk' % request.httprequest.host_url.rstrip('/')
        )
        force_update = params.get_param('jobproof.mobile_force_update', 'False').strip().lower() == 'true'
        payload = {
            'latest_version': latest_version.strip(),
            'apk_url': apk_url.strip(),
            'force_update': force_update,
        }
        return request.make_response(
            json.dumps(payload),
            headers=[('Content-Type', 'application/json'), ('Cache-Control', 'no-store')]
        )

    def _check_app_version(self):
        """Block old 1.5.0 builds that do not send X-App-Version."""
        app_ver = request.httprequest.headers.get('X-App-Version')
        if not app_ver:
            params = request.env['ir.config_parameter'].sudo()
            latest = params.get_param('jobproof.mobile_latest_version', '1.5.1')
            short_url = '%s/app' % request.httprequest.host
            return api_error(
            'Update required (v%s).\nOpen Chrome and type:\n%s'
            % (latest, short_url),
            status=400,
            code='update_required',
          )
        return None

    @http.route('/app', type='http', auth='public', methods=['GET'], csrf=False)
    def download_latest_apk(self, **kwargs):
        apk_url = request.env['ir.config_parameter'].sudo().get_param(
            'jobproof.mobile_apk_url', ''
        ).strip()
        if not apk_url:
            return request.not_found()
        return request.redirect(apk_url, code=302)

    @http.route('/app', type='http', auth='public', methods=['GET'], csrf=False)
    def app_download(self, **kwargs):
        params = request.env['ir.config_parameter'].sudo()
        apk_url = params.get_param('jobproof.mobile_apk_url', '').strip()
        if not apk_url:
         return request.not_found()
        return request.redirect(apk_url, code=302, local=False)
