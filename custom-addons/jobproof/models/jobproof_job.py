import re

from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError

# The old system's job numbers look like JO40773. Accepting anything would let
# a typo through that nobody can match back; accepting only this shape would
# break the day they change it. Letters then digits, length-checked, is the
# middle ground.
LEGACY_PATTERN = re.compile(r'^[A-Za-z]{1,6}[0-9]{3,10}$')

STATES = [
    ('draft', 'Draft'),
    ('assigned', 'Assigned'),
    ('in_progress', 'In Progress'),
    ('to_approve', 'Awaiting Approval'),
    ('done', 'Completed'),
    ('cancelled', 'Cancelled'),
]


class JobproofJob(models.Model):
    """A job card carried over from the old system.

    The work does not originate here - it originates as a job number somebody
    types in - so this model starts from that number rather than from a sale.
    Everything underneath hangs off it: one task per piece of equipment, each
    numbered under the job so the two systems can always be reconciled.
    """

    _name = 'jobproof.job'
    _description = 'Inspection Job'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'id desc'
    _rec_names_search = ['name', 'legacy_number']

    name = fields.Char(string='JobProof Reference', required=True, copy=False,
                       readonly=True, default=lambda self: _('New'), index=True)
    legacy_number = fields.Char(
        string='Old System Job No.', required=True, copy=False, index=True,
        tracking=True,
        help='The job number from the previous system, e.g. JO40773. Typed by '
             'hand, because that is where this work comes from.',
    )

    partner_id = fields.Many2one('res.partner', string='Customer',domain="[('jobproof_is_customer', '=', True)]",
                                 required=True, tracking=True, index=True)
    location = fields.Char(string='Site / Location', tracking=True)
    contact_name = fields.Char(string='Site Contact')
    contact_phone = fields.Char()

    coordinator_id = fields.Many2one(
        'res.users', string='Coordinator', tracking=True,
        default=lambda self: self.env.user,
        help='Who assembled this job card and assigned its inspectors.')
    # The job carries no date of its own: each inspection is scheduled on its
    # Date of Inspection, which is what the inspector's app plans by. This is
    # just the earliest of them, to sort and filter job cards.
    first_inspection_date = fields.Date(
        string='First Inspection', compute='_compute_first_inspection_date',
        store=True)

    state = fields.Selection(STATES, default='draft', required=True,
                             tracking=True, copy=False, index=True)
    notes = fields.Text()

    task_ids = fields.One2many('jobproof.task', 'job_id', string='Inspections',
                               copy=True)
    task_count = fields.Integer(compute='_compute_progress', store=True)
    task_done_count = fields.Integer(compute='_compute_progress', store=True)
    task_pending_count = fields.Integer(compute='_compute_progress', store=True)
    progress = fields.Float(compute='_compute_progress', store=True,
                            string='Progress (%)')
    inspector_ids = fields.Many2many('hr.employee', compute='_compute_progress',
                                     store=True, string='Inspectors')

    company_id = fields.Many2one('res.company', required=True,
                                 default=lambda self: self.env.company)

    _sql_constraints = [
        ('legacy_unique', 'unique(legacy_number, company_id)',
         'That old-system job number has already been brought across.'),
    ]

    @api.constrains('legacy_number')
    def _check_legacy_number(self):
        for job in self:
            value = (job.legacy_number or '').strip()
            if not LEGACY_PATTERN.match(value):
                raise ValidationError(_(
                    '"%s" does not look like an old-system job number. Expected '
                    'letters followed by digits, for example JO40773.', value))

    @api.depends('task_ids.inspection_date', 'task_ids.state')
    def _compute_first_inspection_date(self):
        for job in self:
            dates = job.task_ids.filtered(
                lambda t: t.state != 'cancelled' and t.inspection_date
            ).mapped('inspection_date')
            job.first_inspection_date = min(dates) if dates else False

    @api.depends('task_ids.state', 'task_ids.inspector_id')
    def _compute_progress(self):
        for job in self:
            live = job.task_ids.filtered(lambda t: t.state != 'cancelled')
            done = live.filtered(lambda t: t.state == 'approved')
            job.task_count = len(live)
            job.task_done_count = len(done)
            job.task_pending_count = len(live) - len(done)
            job.progress = (100.0 * len(done) / len(live)) if live else 0.0
            job.inspector_ids = [(6, 0, live.mapped('inspector_id').ids)]

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('legacy_number'):
                vals['legacy_number'] = vals['legacy_number'].strip().upper()
            if vals.get('name', _('New')) == _('New'):
                # JobProof keeps its own running sequence (CL-0000001,
                # CL-0000002, ...); the old system's number is only a reference.
                vals['name'] = self.env['ir.sequence'].next_by_code('jobproof.job') or _('New')
        return super().create(vals_list)

    def write(self, vals):
        if vals.get('legacy_number'):
            vals['legacy_number'] = vals['legacy_number'].strip().upper()
        return super().write(vals)

    def _renumber(self, new_name):
        """Give the job a new number and carry its inspections with it."""
        self.ensure_one()
        old_prefix = '%s/' % self.name
        for task in self.task_ids:
            if task.name and task.name.startswith(old_prefix):
                old_task = task.name
                task.name = '%s/%s' % (new_name, task.name[len(old_prefix):])
                # The checklist copy issued to it carries its number too.
                issued = self.env['jobproof.checklist.template'].sudo().with_context(
                    active_test=False).search([('task_id', '=', task.id)])
                for checklist in issued:
                    if checklist.name and checklist.name.startswith(old_task):
                        self.env.cr.execute(
                            'UPDATE jobproof_checklist_template SET name = %s WHERE id = %s',
                            (task.name + checklist.name[len(old_task):], checklist.id))
                        checklist.invalidate_recordset(['name'])
        self.name = new_name
        return True

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def action_confirm(self):
        """Release the job card to its inspectors."""
        for job in self:
            if job.state != 'draft':
                raise UserError(_('%s has already been released.', job.name))
            live = job.task_ids.filtered(lambda t: t.state != 'cancelled')
            if not live:
                raise UserError(_(
                    'Add at least one inspection to %s before releasing it.',
                    job.name))
            missing = live.filtered(lambda t: not t.inspector_id)
            if missing:
                raise UserError(_(
                    'These inspections have nobody assigned: %s',
                    ', '.join(missing.mapped('name'))))
            no_checklist = live.filtered(lambda t: not t.template_id)
            if no_checklist:
                raise UserError(_(
                    'These inspections have no checklist: %s',
                    ', '.join(no_checklist.mapped('name'))))
            undated = live.filtered(lambda t: not t.inspection_date)
            if undated:
                raise UserError(_(
                    'Set the date of inspection on: %s. It is the day the '
                    'inspection appears on the inspector\'s app.',
                    ', '.join(undated.mapped('name'))))
            no_operator = live.filtered(
                lambda t: t.checklist_type == 'operator'
                and not (t.operator_name or '').strip())
            if no_operator:
                raise UserError(_(
                    'Name the operator on these operator checklists: %s',
                    ', '.join(no_operator.mapped('name'))))

            # --- NEW: Soft-warning check for daily limit ---
            if not self.env.context.get('skip_daily_limit_warning'):
                Task = self.env['jobproof.task']
                limit = Task._daily_limit()
                if limit:
                    seen = set()
                    warnings = []
                    for task in live:
                        key = (task.inspector_id.id, task.inspection_date)
                        if key in seen:
                            continue
                        seen.add(key)
                        count = Task.sudo().search_count([
                            ('inspector_id', '=', task.inspector_id.id),
                            ('inspection_date', '=', task.inspection_date),
                            ('state', '!=', 'cancelled'),
                        ])
                        if count > limit:
                            warnings.append(_(
                                '- %(inspector)s has %(count)s inspections on %(date)s (limit: %(limit)s).',
                                inspector=task.inspector_id.sudo().name,
                                count=count,
                                date=task.inspection_date.strftime('%d/%m/%Y'),
                                limit=limit,
                            ))
                    if warnings:
                        wizard = self.env['jobproof.release.confirm.wizard'].create({
                            'job_id': job.id,
                            'message': '\n'.join(warnings),
                        })
                        return {
                            'type': 'ir.actions.act_window',
                            'name': _('Daily Limit Warning'),
                            'res_model': 'jobproof.release.confirm.wizard',
                            'view_mode': 'form',
                            'res_id': wizard.id,
                            'target': 'new',
                        }
            # -----------------------------------------------

            live._issue_checklist()
            live.write({'state': 'assigned'})
            job.write({'state': 'assigned'})
            job.message_post(body=_(
                'Job released with %s inspection(s) to %s inspector(s).',
                len(live), len(live.mapped('inspector_id'))))
            live._notify_assignment()
        return True

    def action_cancel(self):
        for job in self:
            job.task_ids.filtered(
                lambda t: t.state not in ('approved',)).write({'state': 'cancelled'})
            job.write({'state': 'cancelled'})
            job.message_post(body=_('Job cancelled.'))
        return True

    def action_open_postpone(self):
        """Postpone the lines of this job that are not finished yet."""
        return self._open_line_wizard('postpone')

    def action_open_cancel_lines(self):
        """Cancel some lines of this job; the others carry on."""
        return self._open_line_wizard('cancel')

    def _open_line_wizard(self, action):
        self.ensure_one()
        open_tasks = self.task_ids.filtered(
            lambda t: t.state in ('draft', 'assigned', 'in_progress', 'rejected'))
        if not open_tasks:
            raise UserError(_('Every inspection on %s is finished or cancelled already.', self.name))
        return open_tasks.with_context(jobproof_all_open=True)._open_line_wizard(
            'jobproof.task.reschedule.wizard',
            _('Postpone Inspections') if action == 'postpone' else _('Cancel Inspections'),
            action=action)

    def action_reset_draft(self):
        self.write({'state': 'draft'})

    def refresh_state(self):
        """Roll the job's state up from its tasks.

        The job has no state of its own worth setting by hand: it is wherever
        its slowest task is.
        """
        for job in self:
            if job.state in ('draft', 'cancelled'):
                continue
            live = job.task_ids.filtered(lambda t: t.state != 'cancelled')
            if not live:
                # Every line was cancelled: so is the job.
                if job.task_ids:
                    job.state = 'cancelled'
                continue
            states = set(live.mapped('state'))
            if states == {'approved'}:
                new_state = 'done'
            elif states & {'submitted'}:
                new_state = 'to_approve'
            elif states & {'in_progress', 'approved'}:
                new_state = 'in_progress'
            else:
                new_state = 'assigned'
            if job.state != new_state:
                job.state = new_state
        return True

    def action_view_tasks(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Inspections of %s', self.name),
            'res_model': 'jobproof.task',
            'view_mode': 'list,form',
            'views': [(False, 'list'), (False, 'form')],
            'domain': [('job_id', '=', self.id)],
            'context': {'default_job_id': self.id},
        }

    def action_add_equipment(self):
        """Open the bulk picker rather than making them add rows one by one."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Add Equipment To %s', self.name),
            'res_model': 'jobproof.add.equipment.wizard',
            'view_mode': 'form',
            'views': [(False, 'form')],
            'target': 'new',
            'context': {'default_job_id': self.id},
        }

    def _next_task_reference(self, also_used=()):
        """Number the next task under this job: CL-0000001/001.

        Counted off the job rather than a global sequence, because the whole
        point of the numbering is that a task reads as belonging to its job.
        Existing tasks are scanned rather than a counter stored, so deleting a
        draft row does not leave a hole that later confuses an auditor.
        """
        self.ensure_one()
        used = []
        prefix = '%s/' % self.name
        for name in list(self.task_ids.mapped('name')) + list(also_used):
            if name and name.startswith(prefix):
                tail = name[len(prefix):]
                if tail.isdigit():
                    used.append(int(tail))
        return '%s%03d' % (prefix, (max(used) + 1) if used else 1)

class JobproofReleaseConfirmWizard(models.TransientModel):
    _name = 'jobproof.release.confirm.wizard'
    _description = 'Confirm Release Over Daily Limit'

    job_id = fields.Many2one('jobproof.job', readonly=True)
    task_id = fields.Many2one('jobproof.task', readonly=True)
    message = fields.Text(string='Warning', readonly=True)

    def action_confirm_yes(self):
        """User clicked Yes -> proceed with releasing the job or task."""
        self.ensure_one()
        if self.task_id:
            return self.task_id.with_context(skip_daily_limit_warning=True).action_release_to_inspector()
        return self.job_id.with_context(skip_daily_limit_warning=True).action_confirm()