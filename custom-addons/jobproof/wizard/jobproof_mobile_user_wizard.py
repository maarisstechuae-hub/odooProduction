from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError


class JobproofMobileUserWizard(models.TransientModel):
    """Give an existing employee access to the SiteProof app.

    Inspectors are picked from the employee master rather than typed in
    again, so one person is one record and nobody ends up twice.
    """

    _name = 'jobproof.mobile.user.wizard'
    _description = 'Add Mobile User'

    employee_id = fields.Many2one(
        'hr.employee', string='Employee', required=True,
        domain="[('active', '=', True), ('jobproof_is_inspector', '=', False)]")
    login = fields.Char(string='App Username', required=True,
                        help='What the inspector types in the app. Not case-sensitive.')
    password = fields.Char(string='App Password',
                           help='At least 6 characters. Leave empty if the employee '
                                'has an Odoo user: they can then sign in with that '
                                'login and password.')
    code = fields.Char(string='Inspector Code')
    mobile_phone = fields.Char(string='Work Mobile')
    has_user = fields.Boolean(compute='_compute_has_user')

    @api.depends('employee_id')
    def _compute_has_user(self):
        for wizard in self:
            wizard.has_user = bool(wizard.employee_id.sudo().user_id)

    @api.onchange('employee_id')
    def _onchange_employee(self):
        employee = self.employee_id.sudo()
        if employee:
            self.login = employee.user_id.login or employee.work_email or self.login
            self.mobile_phone = employee.mobile_phone or self.mobile_phone

    def action_confirm(self):
        self.ensure_one()
        employee = self.employee_id.sudo()
        login = (self.login or '').strip().lower()
        if self.env['hr.employee'].sudo().with_context(active_test=False).search_count(
                [('jobproof_login', '=ilike', login), ('id', '!=', employee.id)]):
            raise ValidationError(_('The app username "%s" is already used.', login))
        if not self.password and not employee.user_id:
            raise UserError(_(
                '%s has no Odoo user, so set an app password.', employee.name))
        vals = {
            'jobproof_is_inspector': True,
            'jobproof_login': login,
            'jobproof_code': self.code or employee.jobproof_code,
            'mobile_phone': self.mobile_phone or employee.mobile_phone,
        }
        if self.password:
            vals['jobproof_password'] = self.password
        employee.write(vals)
        employee.message_post(body=_('Given access to the SiteProof app as "%s".', login))
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'hr.employee',
            'res_id': employee.id,
            'view_mode': 'form',
            'views': [(self.env.ref('jobproof.view_mobile_user_form').id, 'form')],
            'target': 'current',
        }
