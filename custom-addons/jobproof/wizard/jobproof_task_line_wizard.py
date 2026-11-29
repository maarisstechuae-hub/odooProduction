from odoo import _, api, fields, models
from odoo.exceptions import UserError

OPEN_STATES = ('draft', 'assigned', 'in_progress', 'rejected')


class JobproofTaskReassignWizard(models.TransientModel):
    """Hand inspections that have not been started to someone else."""

    _name = 'jobproof.task.reassign.wizard'
    _description = 'Reassign Inspection'

    task_ids = fields.Many2many('jobproof.task', string='Inspections', required=True)
    job_id = fields.Many2one('jobproof.job')
    inspector_id = fields.Many2one(
        'hr.employee', string='New Inspector', required=True,
        domain="[('jobproof_is_inspector', '=', True)]")
    inspection_date = fields.Date(
        string='Date of Inspection',
        help='Leave as it is to keep the planned day, or move it to a later one.')
    load_info = fields.Char(compute='_compute_load_info')
    note = fields.Char(string='Note')

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        ids = []
        for command in self.env.context.get('default_task_ids') or []:
            if isinstance(command, (list, tuple)) and command and command[0] == 6:
                ids += list(command[2])
            elif isinstance(command, int):
                ids.append(command)
        tasks = self.env['jobproof.task'].browse(ids)
        if tasks and 'inspection_date' in fields_list:
            # Overdue work handed over is planned again from today.
            today = fields.Date.context_today(self)
            planned = tasks[0].inspection_date
            values['inspection_date'] = max(planned, today) if planned else today
        return values

    @api.depends('inspector_id', 'inspection_date', 'task_ids')
    def _compute_load_info(self):
        Task = self.env['jobproof.task']
        for wizard in self:
            day = wizard.inspection_date
            if not (wizard.inspector_id and day):
                wizard.load_info = False
                continue
            # _origin: inside the dialog these are still new records.
            load = Task.browse(wizard.task_ids._origin.ids)._inspector_load(wizard.inspector_id, day)
            wizard.load_info = _('%(name)s has %(n)s of %(limit)s inspections on %(date)s.',
                                 name=wizard.inspector_id.name, n=load,
                                 limit=Task._daily_limit() or '-',
                                 date=day.strftime('%d/%m/%Y'))

    def action_confirm(self):
        self.ensure_one()
        tasks = self.task_ids
        tasks._assert_office()
        if self.inspection_date and self.inspection_date < fields.Date.context_today(self):
            raise UserError(_('Pick today or a later date.'))
        vals = {'inspector_id': self.inspector_id.id}
        if self.inspection_date:
            vals['inspection_date'] = self.inspection_date
        tasks.write(vals)
        if self.note:
            for task in tasks:
                task.message_post(body=_('Reassignment note: %s', self.note))
        return {'type': 'ir.actions.act_window_close'}


class JobproofTaskRescheduleWizard(models.TransientModel):
    """Postpone or cancel some lines of a job, leaving the rest as they are.

    Ten inspections assigned, five done, five that cannot go ahead: those five
    are picked here and moved to a later day, or cancelled, while the job
    completes on the ones that were carried out.
    """

    _name = 'jobproof.task.reschedule.wizard'
    _description = 'Postpone Or Cancel Inspections'

    action = fields.Selection([('postpone', 'Postpone To A Later Date'),
                               ('cancel', 'Cancel')],
                              required=True, default='postpone')
    job_id = fields.Many2one('jobproof.job', string='Job')
    task_ids = fields.Many2many(
        'jobproof.task', string='Inspections', required=True,
        domain="[('state', 'in', ('draft','assigned','in_progress','rejected')),"
               " ('job_id', '=?', job_id)]")
    new_date = fields.Date(string='New Date Of Inspection')
    reason = fields.Text(required=True)

    def action_confirm(self):
        self.ensure_one()
        tasks = self.task_ids
        done = tasks.filtered(lambda t: t.state not in OPEN_STATES)
        if done:
            raise UserError(_(
                'Only unfinished inspections can be postponed or cancelled. '
                'Take these off the list: %s', ', '.join(done.mapped('name'))))
        if self.action == 'postpone':
            if not self.new_date:
                raise UserError(_('Pick the new date of inspection.'))
            tasks.do_postpone(self.new_date, self.reason)
        else:
            tasks.do_cancel(self.reason)
        return {'type': 'ir.actions.act_window_close'}
