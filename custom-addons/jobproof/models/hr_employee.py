import logging
import secrets
from datetime import timedelta

import requests

from passlib.context import CryptContext

from odoo import api, fields, models, _
from odoo.exceptions import AccessDenied, AccessError, ValidationError

_logger = logging.getLogger(__name__)

EXPO_PUSH_URL = 'https://exp.host/--/api/v2/push/send'

# The same scheme Odoo uses for res.users, so hashing strength is consistent.
CRYPT_CONTEXT = CryptContext(schemes=['pbkdf2_sha512'], deprecated='auto')
TOKEN_LIFETIME_DAYS = 30
# Fields that exist only on hr.employee must carry groups, or Odoo prefetches
# them for users who can only see public employee profiles and the read fails
# (see the note on hr.employee in the hr module). Coordinators maintain the
# inspectors, so they are let in alongside HR officers.
EMPLOYEE_GROUPS = 'hr.group_hr_user,jobproof.group_jobproof_coordinator'
# What the Mobile Users screen sets when a coordinator creates an inspector.
MOBILE_USER_FIELDS = {
    'name', 'job_title', 'jobproof_is_inspector', 'jobproof_code',
    'jobproof_login', 'jobproof_password', 'jobproof_signature',
    'mobile_phone', 'work_email', 'active',
}


class HrEmployee(models.Model):
    """The inspector, and how they sign.

    The signature lives on the employee because it belongs to the person, not
    to a job: an inspector draws it once and every certificate they sign uses
    it. The phone login lives here too, so one person is one record rather than
    an employee plus a separate app account nobody keeps in step.
    """

    _inherit = 'hr.employee'

    jobproof_is_inspector = fields.Boolean(
        string='JobProof Inspector', default=False, groups=EMPLOYEE_GROUPS,
        help='Inspectors can be assigned inspections and sign certificates.')
    jobproof_code = fields.Char(string='Inspector Code', copy=False,
                                groups=EMPLOYEE_GROUPS,
                                help='Printed on certificates this inspector signs.')
    jobproof_signature = fields.Binary(
        string='Signature', attachment=True, copy=False, groups=EMPLOYEE_GROUPS,
        help='Applied to every certificate this inspector submits.')

    jobproof_login = fields.Char(string='App Username', copy=False,
                                 groups=EMPLOYEE_GROUPS,
                                 help='Username for the JobProof mobile app.')
    jobproof_password = fields.Char(
        string='App Password', compute='_compute_password',
        inverse='_inverse_password', store=False, copy=False,
        groups=EMPLOYEE_GROUPS,
        help='Type a new password to set or change it. Never shown back.')
    jobproof_password_hash = fields.Char(copy=False, groups='base.group_system')
    jobproof_password_set = fields.Boolean(
        string='App Password Set', compute='_compute_password_set',
        groups=EMPLOYEE_GROUPS)
    jobproof_password_changed = fields.Datetime(
        string='App Password Changed', readonly=True, copy=False,
        groups=EMPLOYEE_GROUPS)
    jobproof_token = fields.Char(copy=False, groups='base.group_system')
    jobproof_token_expiry = fields.Datetime(string='App Session Expires',
                                            readonly=True, copy=False,
                                            groups=EMPLOYEE_GROUPS)
    jobproof_last_login = fields.Datetime(string='Last App Login', readonly=True,
                                          groups=EMPLOYEE_GROUPS)
    jobproof_push_token = fields.Char(string='App Push Token', readonly=True,
                                      copy=False, groups=EMPLOYEE_GROUPS,
                                      help='Registered by the phone app so it '
                                           'can be told about new work.')

    task_ids = fields.One2many('jobproof.task', 'inspector_id', readonly=True,
                               groups=EMPLOYEE_GROUPS)
    task_open_count = fields.Integer(compute='_compute_task_counts',
                                     groups=EMPLOYEE_GROUPS)
    task_done_count = fields.Integer(compute='_compute_task_counts',
                                     groups=EMPLOYEE_GROUPS)

    _sql_constraints = [
        ('jobproof_login_unique', 'unique(jobproof_login)',
         'That app username is already taken.'),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('jobproof_login'):
                vals['jobproof_login'] = vals['jobproof_login'].strip().lower()
        if self.env.su or self.env.user.has_group('hr.group_hr_user') \
                or not self.env.user.has_group('jobproof.group_jobproof_coordinator'):
            return super().create(vals_list)
        # A coordinator maintains inspectors but is not an HR officer, and a new
        # employee drags in HR records (resource, resume) they cannot create.
        # Only an inspector, with only the Mobile Users fields, goes through.
        for vals in vals_list:
            extra = set(vals) - MOBILE_USER_FIELDS
            if extra or not vals.get('jobproof_is_inspector'):
                raise AccessError(_(
                    'Coordinators can only create inspectors from Mobile Users. '
                    'Ask HR to create other employees.'))
        return super(HrEmployee, self.sudo()).create(vals_list).with_env(self.env)

    def write(self, vals):
        if vals.get('jobproof_login'):
            vals['jobproof_login'] = vals['jobproof_login'].strip().lower()
        return super().write(vals)

    @api.depends('task_ids.state')
    def _compute_task_counts(self):
        for employee in self:
            tasks = employee.task_ids
            employee.task_open_count = len(tasks.filtered(
                lambda t: t.state in ('assigned', 'in_progress', 'rejected')))
            employee.task_done_count = len(tasks.filtered(
                lambda t: t.state == 'approved'))

    # ------------------------------------------------------------------
    # App credentials
    # ------------------------------------------------------------------
    def _compute_password(self):
        for employee in self:
            employee.jobproof_password = ''

    def _compute_password_set(self):
        for employee in self:
            employee.jobproof_password_set = bool(employee.sudo().jobproof_password_hash)

    def _inverse_password(self):
        for employee in self:
            if not employee.jobproof_password:
                continue
            if len(employee.jobproof_password) < 6:
                raise ValidationError(_(
                    'The app password must be at least 6 characters.'))
            # Stored as a one-way hash, like Odoo's own passwords: it can be
            # reset here but never read back.
            employee.sudo().write({
                'jobproof_password_hash': CRYPT_CONTEXT.hash(employee.jobproof_password),
                'jobproof_password_changed': fields.Datetime.now(),
            })

    def _verify_password(self, password):
        self.ensure_one()
        stored = self.sudo().jobproof_password_hash
        if not stored or not password:
            return False
        valid, replacement = CRYPT_CONTEXT.verify_and_update(password, stored)
        if valid and replacement:
            self.sudo().jobproof_password_hash = replacement
        return valid

    @api.model
    def _jobproof_authenticate(self, login, password):
        """The inspector behind an app username, or AccessDenied.

        Usernames match whatever the case (phones capitalise the first letter
        on their own). An inspector linked to an Odoo user may also sign in
        with that user's login and password, so one password works for both.
        """
        login = (login or '').strip().lower()
        if not login or not password:
            raise AccessDenied(_('Invalid username or password.'))
        base = [('jobproof_is_inspector', '=', True), ('active', '=', True)]
        employee = self.sudo().search(base + [('jobproof_login', '=ilike', login)], limit=1)
        if employee and employee._verify_password(password):
            return employee
        linked = employee if employee.user_id else self.sudo().search(
            base + [('user_id.login', '=ilike', login)], limit=1)
        if linked and linked.user_id and linked._verify_user_password(password):
            return linked
        # One message either way: never reveal whether the login exists.
        raise AccessDenied(_('Invalid username or password.'))

    def _verify_user_password(self, password):
        """Check a password against the inspector's own Odoo user."""
        self.ensure_one()
        user = self.sudo().user_id
        if not user.active:
            return False
        try:
            user.with_user(user)._check_credentials(
                {'type': 'password', 'login': user.login, 'password': password},
                {'interactive': False})
        except AccessDenied:
            return False
        return True

    def _issue_token(self):
        self.ensure_one()
        token = secrets.token_urlsafe(48)
        self.sudo().write({
            'jobproof_token': token,
            'jobproof_token_expiry': fields.Datetime.now() + timedelta(
                days=TOKEN_LIFETIME_DAYS),
            'jobproof_last_login': fields.Datetime.now(),
        })
        return token

    @api.model
    def _resolve_token(self, token):
        if not token:
            return False
        employee = self.sudo().search([
            ('jobproof_token', '=', token), ('active', '=', True)], limit=1)
        if not employee:
            return False
        if employee.jobproof_token_expiry \
                and employee.jobproof_token_expiry < fields.Datetime.now():
            return False
        return employee

    def action_view_jobproof_tasks(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('%s - Inspections', self.name),
            'res_model': 'jobproof.task',
            'view_mode': 'list,form',
            'views': [(False, 'list'), (False, 'form')],
            'domain': [('inspector_id', '=', self.id)],
        }

    def _jobproof_push(self, title, body, data=None):
        """Send a push notification to the inspector's phone, after commit.

        Sent once the transaction is committed, so a rolled-back assignment
        never reaches a phone; a failure is logged, never raised, because a
        notification is a courtesy, not part of the workflow.
        """
        messages = [{
            'to': employee.jobproof_push_token,
            'title': title,
            'body': body,
            'data': data or {},
            'sound': 'default',
        } for employee in self.sudo() if employee.jobproof_push_token]
        if not messages:
            return False

        def send():
            try:
                requests.post(EXPO_PUSH_URL, json=messages, timeout=10)
            except requests.RequestException:
                _logger.warning('JobProof push notification failed', exc_info=True)

        self.env.cr.postcommit.add(send)
        return True

    def action_revoke_token(self):
        self.sudo().write({'jobproof_token': False,
                           'jobproof_token_expiry': False,
                           'jobproof_push_token': False})

    def to_mobile_dict(self):
        self.ensure_one()
        return {
            'id': self.id,
            'name': self.name,
            'login': self.jobproof_login or '',
            'code': self.jobproof_code or '',
            'job_title': self.job_title or '',
            'has_signature': bool(self.jobproof_signature),
            'open_tasks': self.task_open_count,
            'done_tasks': self.task_done_count,
        }
