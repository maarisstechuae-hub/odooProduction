import base64
import logging
import time
import re
from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError
from odoo.tools import misc

from .jobproof_checklist_template import (ATTACHMENT_TYPES, BOOLEAN_TYPES,
                                          IMAGE_TYPES, sequence_key)
from .jobproof_document_render import (DocxImage, SignatureBlock, docx_to_pdf,
                                       fill_docx)

_logger = logging.getLogger(__name__)

# Inspections an inspector can be given on one day, unless the
# jobproof.daily_task_limit system parameter says otherwise (0 = no limit).
DEFAULT_DAILY_LIMIT = 5
# Work that has not been finished: what can still be postponed or cancelled.
OPEN_STATES = ('draft', 'assigned', 'in_progress', 'rejected')
# Before anyone has started on it, an inspection can change hands.
REASSIGNABLE_STATES = ('draft', 'assigned')
SPLIT_PATTERN = re.compile(r'^(?P<base>.+)_split_(?P<cols>\d+)$')
BOX_PATTERN = re.compile(r'^(?P<base>.+)_box$')
STATES = [
    ('draft', 'Draft'),
    ('assigned', 'Assigned'),
    ('in_progress', 'In Progress'),
    ('submitted', 'Submitted For Approval'),
    ('approved', 'Approved'),
    ('rejected', 'Returned For Correction'),
    ('cancelled', 'Cancelled'),
]

# Which numbered stage each state sits at, for the tracker the office reads.
STATE_STEP = {
    'draft': 1, 'assigned': 2, 'in_progress': 3,
    'submitted': 4, 'rejected': 3, 'approved': 5, 'cancelled': 1,
}


class JobproofTask(models.Model):
    """One equipment inspection: the unit an inspector actually does.

    Numbered under its job (CL-0000001/001) because a job is what the
    customer rang about and a task is what one person carries out. Separating
    them is what lets three inspectors work one job card at once.
    """

    _name = 'jobproof.task'
    _description = 'Equipment Inspection'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'job_id desc, sequence, id'
    _rec_names_search = ['name', 'equipment_id', 'job_id']

    name = fields.Char(string='Inspection No.', required=True, copy=False,
                       readonly=True, default=lambda self: _('New'), index=True)
    sequence = fields.Integer(default=10)
    job_id = fields.Many2one('jobproof.job', string='Job', required=True,
                             ondelete='cascade', index=True, tracking=True)
    legacy_number = fields.Char(related='job_id.legacy_number', store=True,
                                string='Old System Job No.')

    equipment_id = fields.Many2one('jobproof.equipment', string='Equipment',
                                   required=True, tracking=True, index=True)
    checklist_type = fields.Selection(
        [('equipment', 'Equipment Checklist'), ('operator', 'Operator Checklist')],
        string='Checklist Type', default='equipment', required=True,
        tracking=True)
    operator_name = fields.Char(
        string='Operator', tracking=True,
        help='The person being assessed, on an operator checklist.')
    template_id = fields.Many2one('jobproof.checklist.template',
                                  string='Checklist', tracking=True,
                                  domain="[('state', '=', 'published'), ('task_id', '=', False), "
                                         "('checklist_type', '=', checklist_type)]")
    inspector_id = fields.Many2one('hr.employee', string='Inspector',
                                   tracking=True, index=True,
                                   domain="[('jobproof_is_inspector', '=', True)]")

    state = fields.Selection(STATES, default='draft', required=True,
                             tracking=True, copy=False, index=True)
    step = fields.Integer(compute='_compute_step', store=True, string='Step')
    step_progress = fields.Float(compute='_compute_step', store=True)

    # --- what the inspector records on site ---------------------------
    customer_name = fields.Char(
        string='Customer Name', tracking=True,
        help='As the inspector found it on site; defaults from the job but can '
             'differ, which is exactly why it is captured again.')
    location = fields.Char(string='Location', tracking=True)
    inspection_date = fields.Date(string='Date of Inspection', tracking=True)
    timesheet_number = fields.Char(string='Time Sheet No.', tracking=True)

    answer_ids = fields.One2many('jobproof.answer', 'task_id', string='Answers')
    answered_count = fields.Integer(compute='_compute_answer_stats')
    question_count = fields.Integer(related='template_id.question_count')
    failed_count = fields.Integer(compute='_compute_answer_stats')

    customer_signature = fields.Binary(string='Customer Signature',
                                       attachment=True, copy=False)
    customer_signatory = fields.Char(string='Signed By')
    inspector_signature = fields.Binary(string='Inspector Signature',
                                        attachment=True, copy=False)

    submitted_on = fields.Datetime(readonly=True, copy=False)
    approved_by_id = fields.Many2one('res.users', readonly=True, copy=False,
                                     string='Approved By')
    approved_on = fields.Datetime(readonly=True, copy=False)
    rejection_reason = fields.Text(readonly=True, copy=False)
    draft_saved_on = fields.Datetime(readonly=True, copy=False)

    # Step 7, closing the loop: the approved certificate is attached back to
    # the job in the old system by hand, so record that it was done.
    legacy_attached = fields.Boolean(
        string='Attached To Old System', readonly=True, copy=False,
        tracking=True, index=True,
        help='Set once the certificate has been attached to the job in the old '
             'system.')
    legacy_attached_by_id = fields.Many2one('res.users', readonly=True,
                                            copy=False, string='Attached By')
    legacy_attached_on = fields.Datetime(readonly=True, copy=False,
                                         string='Attached On')

    # Rescheduling and cancelling, line by line.
    postponed_count = fields.Integer(string='Times Postponed', readonly=True,
                                     copy=False)
    original_date = fields.Date(string='Originally Planned For', readonly=True,
                                copy=False)
    postpone_reason = fields.Text(string='Postponed Because', readonly=True,
                                  copy=False)
    cancel_reason = fields.Text(string='Cancelled Because', readonly=True,
                                copy=False)
    customer_signature_mode = fields.Selection(
        related='template_id.customer_signature', string='Customer Signature Mode')

    has_document_template = fields.Boolean(compute='_compute_has_document_template')
    result = fields.Selection(
        [('pass', 'Passed'), ('fail', 'Failed'), ('na', 'Not Determined')],
        compute='_compute_answer_stats', store=True, tracking=True)

    _sql_constraints = [
        ('name_unique', 'unique(name)', 'That inspection number already exists.'),
    ]

    # ------------------------------------------------------------------
    # Numbering: one series per job, not one global series
    # ------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        # Several lines can arrive in one save; none exists yet, so the
        # numbers handed out in this batch have to be counted too.
        issued = {}
        for vals in vals_list:
            if vals.get('name', _('New')) in (False, _('New')):
                job = self.env['jobproof.job'].browse(vals['job_id'])
                vals['name'] = job._next_task_reference(issued.get(job.id, ()))
                issued.setdefault(job.id, []).append(vals['name'])
        tasks = super().create(vals_list)
        tasks.job_id.refresh_state()
        return tasks

    # ------------------------------------------------------------------
    # Daily load
    # ------------------------------------------------------------------
    @api.model
    def _daily_limit(self):
        raw = self.env['ir.config_parameter'].sudo().get_param(
            'jobproof.daily_task_limit', DEFAULT_DAILY_LIMIT)
        try:
            return max(int(raw), 0)
        except (TypeError, ValueError):
            return DEFAULT_DAILY_LIMIT

    @api.constrains('inspector_id', 'inspection_date')
    def _check_daily_limit(self):
        """One inspector, at most five inspections on any one day.

        Checked on the model, not in a view, so a job's lines, the reassign
        and postpone wizards, an import and the API all hit the same wall.
        Cancelled work does not count: it will not be done.
        """
        limit = self._daily_limit()
        if not limit or self.env.context.get('jobproof_skip_daily_limit'):
            return
        seen = set()
        for task in self:
            if task.state == 'cancelled' or not task.inspector_id or not task.inspection_date:
                continue
            key = (task.inspector_id.id, task.inspection_date)
            if key in seen:
                continue
            seen.add(key)
            count = self.sudo().search_count([
                ('inspector_id', '=', task.inspector_id.id),
                ('inspection_date', '=', task.inspection_date),
                ('state', '!=', 'cancelled'),
            ])
            # if count > limit:
            #     raise ValidationError(_(
            #         'Assign someone else. %(inspector)s already has %(count)s '
            #         'inspections on %(date)s, and one inspector can be given '
            #         'at most %(limit)s a day.',
            #         inspector=task.inspector_id.sudo().name, count=count - 1,
            #         date=task.inspection_date.strftime('%d/%m/%Y'), limit=limit))

    def _inspector_load(self, inspector, day):
        """Inspections already planned for `inspector` on `day`, this one aside."""
        return self.sudo().search_count([
            ('inspector_id', '=', inspector.id),
            ('inspection_date', '=', day),
            ('state', '!=', 'cancelled'),
            ('id', 'not in', self.ids),
        ])

    @api.depends('state')
    def _compute_step(self):
        for task in self:
            task.step = STATE_STEP.get(task.state, 1)
            task.step_progress = (task.step / 5.0) * 100

    # 'state' belongs in here: the verdict is only meaningful once the
    # checklist has been submitted, so the result has to be recomputed when
    # the state moves, not only when an answer changes.
    @api.depends('answer_ids.value_text', 'answer_ids.value_bool',
                 'answer_ids.verdict', 'state')
    def _compute_answer_stats(self):
        for task in self:
            answered = task.answer_ids.filtered(lambda a: a.is_answered())
            failed = task.answer_ids.filtered(lambda a: a.verdict == 'fail')
            task.answered_count = len(answered)
            task.failed_count = len(failed)
            if task.state not in ('submitted', 'approved'):
                task.result = 'na'
            elif failed:
                task.result = 'fail'
            else:
                task.result = 'pass'

    @api.onchange('equipment_id')
    def _onchange_equipment(self):
        """Propose the checklist the equipment says it needs."""
        for task in self:
            if task.equipment_id and not task.template_id and task.checklist_type == 'equipment':
                task.template_id = task.equipment_id.resolve_checklist()
            if task.equipment_id and not task.location:
                task.location = task.equipment_id.location

    @api.onchange('checklist_type')
    def _onchange_checklist_type(self):
        """Picking the type first narrows the checklists to that kind."""
        for task in self:
            if task.template_id and task.template_id.checklist_type != task.checklist_type:
                task.template_id = False
            if task.checklist_type == 'equipment' and task.equipment_id and not task.template_id:
                task.template_id = task.equipment_id.resolve_checklist()

    # ------------------------------------------------------------------
    # Answer sheet
    # ------------------------------------------------------------------
    def write(self, vals):
        replaced = self.env['jobproof.checklist.template']
        if 'template_id' in vals:
            replaced = self.mapped('template_id').filtered(
                lambda t: t.task_id and t.task_id in self)
        handed_over = {}
        if 'inspector_id' in vals:
            moving = self.filtered(lambda t: t.inspector_id.id != (vals['inspector_id'] or False))
            moving._assert_reassignable()
            handed_over = {t.id: t.inspector_id for t in moving if t.state != 'draft'}
        res = super().write(vals)
        if handed_over:
            self.filtered(lambda t: t.id in handed_over)._after_reassign(handed_over)
        # A copy issued for this inspection means nothing once it points
        # elsewhere; drop it rather than leave an orphan in the masters.
        orphans = replaced.sudo().filtered(lambda t: not self.sudo().search_count(
            [('template_id', '=', t.id)]))
        orphans.unlink()
        return res

    def _issue_checklist(self):
        """Give each inspection its own frozen copy of its checklist.

        Done when the job is released: from then on the inspector answers that
        copy, so a later edit to the template cannot change what was asked.
        """
        for task in self:
            template = task.template_id
            if not template or template.task_id == task:
                continue
            source = template.source_template_id or template
            issued = source.copy_for_task(task)
            task.template_id = issued
            # Answers already given (an inspection that was under way before
            # copies existed) move to the same question on the copy.
            by_code = {q.code: q for q in issued.section_ids.question_ids}
            for answer in task.answer_ids:
                question = by_code.get(answer.question_id.code)
                if question:
                    answer.question_id = question
        self.build_answer_sheet()
        return True

    def build_answer_sheet(self):
        """Create one blank answer per question, once.

        Done up front rather than on submit so a part-filled checklist is a
        real record with real holes in it, which is what a draft is.
        """
        for task in self:
            if not task.template_id:
                continue
            have = set(task.answer_ids.mapped('question_id').ids)
            rows = []
            position = 0
            for section, question in task.template_id.iter_questions():
                position += 1
                if question.id in have:
                    continue
                rows.append({
                    'task_id': task.id,
                    'question_id': question.id,
                    'section_name': section.name,
                    'sequence': position,
                })
            if rows:
                self.env['jobproof.answer'].create(rows)
        return True

    def _seed_from_context(self):
        """Prefill what the system already knows, so the inspector types less."""
        for task in self:
            if not task.customer_name:
                task.customer_name = task.job_id.partner_id.name
            if not task.location:
                task.location = task.location or task.job_id.location \
                    or task.equipment_id.location
            if not task.inspection_date:
                task.inspection_date = fields.Date.context_today(task)
            # sudo: an inspector signed in to Odoo sees only the public
            # employee profile, which does not carry the signature.
            signature = task.inspector_id.sudo().jobproof_signature
            if not task.inspector_signature and signature:
                # The inspector's signature is a property of the person, held
                # once on the employee record, not redrawn on every job.
                task.inspector_signature = signature
        return True

    # ------------------------------------------------------------------
    # Transitions
    # ------------------------------------------------------------------
    def action_start(self):
        for task in self:
            if task.state not in ('assigned', 'rejected'):
                raise UserError(_('%s is not ready to be started.', task.name))
            task.build_answer_sheet()
            task._seed_from_context()
            task.write({'state': 'in_progress'})
            task.job_id.refresh_state()
        return True

    def action_save_draft(self):
        self.write({'draft_saved_on': fields.Datetime.now()})
        for task in self:
            if task.state == 'assigned':
                task.state = 'in_progress'
            task.job_id.refresh_state()
        return True

    def action_discard_draft(self):
        """Throw away what was entered so far and put the work back to start.

        Only a draft can be discarded: once submitted it belongs to the
        manager, and a returned inspection keeps its answers for correcting.
        """
        for task in self:
            if task.state != 'in_progress':
                raise UserError(_('Only an inspection in progress can be discarded.'))
            task.answer_ids.write({
                'value_text': False, 'value_bool': False, 'value_number': 0.0,
                'value_date': False, 'verdict': False, 'attachment': False,
                'attachment_name': False, 'remark': False,
            })
            task.write({
                'state': 'assigned',
                'customer_signature': False,
                'customer_signatory': False,
                'timesheet_number': False,
                'draft_saved_on': False,
            })
            task.message_post(body=_('Draft discarded by the inspector.'))
            task.job_id.refresh_state()
        return True

    def _previous_inspection(self):
        """The last approved inspection of the same equipment, if any."""
        self.ensure_one()
        return self.search([
            ('equipment_id', '=', self.equipment_id.id),
            ('state', '=', 'approved'),
            ('id', '!=', self.id),
        ], order='approved_on desc, id desc', limit=1)

    def previous_answers(self):
        """Answers of the previous inspection, keyed by question code.

        Photos and signatures are left out on purpose: they are evidence of
        that visit, not of this one.
        """
        self.ensure_one()
        previous = self._previous_inspection()
        if not previous:
            return {}
        codes = set(self.template_id.section_ids.question_ids.mapped('code'))
        return {
            'reference': previous.name,
            'date': fields.Date.to_string(previous.inspection_date)
                    if previous.inspection_date else '',
            'answers': {
                a.question_id.code: a.to_mobile_value()
                for a in previous.answer_ids
                if a.question_id.code in codes
                and a.question_type not in ATTACHMENT_TYPES
                and a.is_answered()
            },
        }

    def _validate_for_submission(self):
        """Everything that must be true before a manager is asked to approve."""
        self.ensure_one()
        problems = []
        if not self.inspection_date:
            problems.append(_('the date of inspection'))
        if not (self.customer_name or '').strip():
            problems.append(_('the customer name'))
        if not (self.location or '').strip():
            problems.append(_('the location'))
        if not (self.timesheet_number or '').strip():
            problems.append(_('the time sheet number'))
        if problems:
            raise UserError(_(
                'Fill in %s before submitting %s.',
                ', '.join(problems), self.name))

        self.build_answer_sheet()
        missing = self.answer_ids.filtered(
            lambda a: a.question_id.required and not a.is_answered())
        if missing:
            raise UserError(_(
                'These required answers are still blank on %s:\n\n%s',
                self.name,
                '\n'.join('- %s' % a.question_id.name for a in missing[:12])))

        if self.template_id.requires_customer_signature and not self.customer_signature:
            raise UserError(_(
                'The customer has not signed %s yet.', self.name))
        if not self.inspector_signature and self._inspector_signature():
            self.inspector_signature = self._inspector_signature()
        if not self.inspector_signature:
            raise UserError(_(
                'No inspector signature on %s. Set one on the employee record '
                'or sign on the device.', self.name))
        return True

    def action_submit(self):
        """Hand the finished checklist to a manager. One level, by design."""
        for task in self:
            if task.state not in ('in_progress', 'assigned', 'rejected'):
                raise UserError(_('%s cannot be submitted from %s.',
                                  task.name, task.state))
            task._validate_for_submission()
            task.write({
                'state': 'submitted',
                'submitted_on': fields.Datetime.now(),
                'rejection_reason': False,
            })
            task.message_post(body=_(
                'Submitted for approval by %s.',
                task.inspector_id.name or self.env.user.name))
            task.job_id.refresh_state()
            task._notify_approvers()
        return True

    def _assert_can_approve(self):
        """Approval is the manager's, and only the manager's.

        Hiding the button from coordinators is a UI courtesy, not a control:
        the same method is reachable over RPC and from the app, so the rule
        belongs here where every caller passes through it.
        """
        if self.env.su:
            return True
        if not self.env.user.has_group('jobproof.group_jobproof_manager'):
            raise UserError(_(
                'Only an inspection manager can approve or return an '
                'inspection. Coordinators assign work; they do not sign it off.'))
        return True

    def action_approve(self):
        self._assert_can_approve()
        for task in self:
            if task.state != 'submitted':
                raise UserError(_('%s is not awaiting approval.', task.name))
            task.write({
                'state': 'approved',
                'approved_by_id': self.env.user.id,
                'approved_on': fields.Datetime.now(),
            })
            task.message_post(body=_('Approved by %s.', self.env.user.name))
            task.job_id.refresh_state()
            task.inspector_id.sudo()._jobproof_push(
                _('Inspection approved'),
                _('%s is approved. The certificate is available.', task.name),
                {'task_id': task.id})
        return True

    def action_open_reject_wizard(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Return For Correction'),
            'res_model': 'jobproof.reject.wizard',
            'view_mode': 'form',
            'views': [(False, 'form')],
            'target': 'new',
            'context': {'default_task_id': self.id},
        }

    def do_reject(self, reason):
        self.ensure_one()
        self._assert_can_approve()
        if self.state != 'submitted':
            raise UserError(_('%s is not awaiting approval.', self.name))
        self.write({'state': 'rejected', 'rejection_reason': reason})
        self.message_post(body=_('Returned for correction: %s', reason))
        self.job_id.refresh_state()
        self._notify_assignment(returned=True)
        return True

    # ------------------------------------------------------------------
    # Reassign, postpone, cancel - one line at a time
    # ------------------------------------------------------------------
    def _assert_office(self):
        """Changing who does what, and when, is the office's call."""
        if self.env.su or self.env.user.has_group('jobproof.group_jobproof_coordinator'):
            return True
        raise UserError(_('Only a coordinator or manager can reassign, '
                          'postpone or cancel an inspection.'))

    def _assert_reassignable(self):
        """An inspection changes hands only before the work has started."""
        if self.env.context.get('jobproof_force_reassign'):
            return True
        for task in self:
            if task.state in REASSIGNABLE_STATES:
                continue
            if task.state == 'cancelled':
                raise UserError(_('%s is cancelled.', task.name))
            raise UserError(_(
                '%(task)s cannot be reassigned: %(inspector)s has already '
                'started it (%(state)s). An inspection can change hands only '
                'before the work starts.',
                task=task.name, inspector=task.inspector_id.sudo().name or _('the inspector'),
                state=dict(STATES).get(task.state)))
        if any(t.state != 'draft' for t in self):
            self._assert_office()
        return True

    def _after_reassign(self, previous):
        """Tell both inspectors, and move the to-do to the new one."""
        for task in self:
            old = previous.get(task.id)
            task.message_post(body=_(
                'Reassigned from %(old)s to %(new)s by %(user)s.',
                old=old.sudo().name if old else _('nobody'),
                new=task.inspector_id.sudo().name or _('nobody'),
                user=self.env.user.name))
            if old and old.user_id:
                task.sudo().activity_ids.filtered(
                    lambda a: a.user_id == old.user_id).unlink()
            if old:
                old.sudo()._jobproof_push(
                    _('Inspection reassigned'),
                    _('%s has been given to another inspector.', task.name),
                    {'task_id': task.id})
        self.filtered('inspector_id')._notify_assignment()
        return True

    def action_open_reassign(self):
        self._assert_office()
        return self._open_line_wizard('jobproof.task.reassign.wizard', _('Reassign Inspection'))

    def action_open_postpone(self):
        self._assert_office()
        return self._open_line_wizard('jobproof.task.reschedule.wizard',
                                      _('Postpone Inspection'), action='postpone')

    def action_open_cancel(self):
        self._assert_office()
        return self._open_line_wizard('jobproof.task.reschedule.wizard',
                                      _('Cancel Inspection'), action='cancel')

    def _open_line_wizard(self, model, title, action=None):
        context = {'default_task_ids': [(6, 0, self.ids)],
                   'default_job_id': self[:1].job_id.id}
        if action:
            context['default_action'] = action
        return {
            'type': 'ir.actions.act_window',
            'name': title,
            'res_model': model,
            'view_mode': 'form',
            'views': [(False, 'form')],
            'target': 'new',
            'context': context,
        }

    def do_postpone(self, new_date, reason):
        """Move unfinished inspections to a later day, keeping their answers."""
        self._assert_office()
        new_date = fields.Date.to_date(new_date)
        if not new_date or new_date <= fields.Date.context_today(self):
            raise UserError(_('Postpone to a future date.'))
        for task in self:
            if task.state not in OPEN_STATES:
                raise UserError(_(
                    '%s is already %s and cannot be postponed.',
                    task.name, dict(STATES).get(task.state)))
        for task in self:
            old_date = task.inspection_date
            task.write({
                'original_date': task.original_date or old_date,
                'inspection_date': new_date,
                'postponed_count': task.postponed_count + 1,
                'postpone_reason': reason,
            })
            task.message_post(body=_(
                'Postponed from %(old)s to %(new)s by %(user)s: %(reason)s',
                old=old_date.strftime('%d/%m/%Y') if old_date else '-',
                new=new_date.strftime('%d/%m/%Y'), user=self.env.user.name,
                reason=reason))
            if task.state != 'draft':
                task.inspector_id.sudo()._jobproof_push(
                    _('Inspection postponed'),
                    _('%(task)s moved to %(date)s.', task=task.name,
                      date=new_date.strftime('%d/%m/%Y')),
                    {'task_id': task.id})
        self.mapped('job_id').refresh_state()
        return True

    def do_cancel(self, reason):
        """Cancel unfinished inspections; the rest of the job carries on."""
        self._assert_office()
        for task in self:
            if task.state not in OPEN_STATES:
                raise UserError(_(
                    '%s is already %s and cannot be cancelled.',
                    task.name, dict(STATES).get(task.state)))
        for task in self:
            was_live = task.state != 'draft'
            task.write({'state': 'cancelled', 'cancel_reason': reason})
            task.sudo().activity_ids.unlink()
            task.message_post(body=_('Cancelled by %(user)s: %(reason)s',
                                     user=self.env.user.name, reason=reason))
            if was_live:
                task.inspector_id.sudo()._jobproof_push(
                    _('Inspection cancelled'),
                    _('%s has been cancelled.', task.name),
                    {'task_id': task.id})
        self.mapped('job_id').refresh_state()
        return True

    def action_cancel(self):
        self._assert_office()
        self.write({'state': 'cancelled'})
        self.mapped('job_id').refresh_state()

    # ------------------------------------------------------------------
    # Notifications
    # ------------------------------------------------------------------
    def _notify_assignment(self, returned=False):
        for task in self:
            inspector = task.inspector_id.sudo()
            if returned:
                inspector._jobproof_push(
                    _('Returned for correction'),
                    _('%(task)s: %(reason)s', task=task.name,
                      reason=task.rejection_reason or ''),
                    {'task_id': task.id})
            else:
                inspector._jobproof_push(
                    _('New inspection assigned'),
                    _('%(task)s - %(equipment)s', task=task.name,
                      equipment=task.equipment_id.display_name),
                    {'task_id': task.id})
            user = task.inspector_id.user_id
            if not user:
                continue
            task.activity_schedule(
                'mail.mail_activity_data_todo',
                user_id=user.id,
                summary=(_('Correct and resubmit %s', task.name) if returned
                         else _('Inspect %s', task.equipment_id.display_name)),
            )
        return True

    def _notify_approvers(self):
        group = self.env.ref('jobproof.group_jobproof_manager',
                             raise_if_not_found=False)
        if not group:
            return False
        approvers = self.env['res.users'].search([('groups_id', 'in', group.id)])
        for task in self:
            for approver in approvers[:5]:
                task.activity_schedule(
                    'mail.mail_activity_data_todo',
                    user_id=approver.id,
                    summary=_('Approve %s', task.name))
        return True

    # ------------------------------------------------------------------
    # Certificate
    # ------------------------------------------------------------------
    def _assert_issuable(self):
        self.ensure_one()
        if self.state != 'approved':
            raise UserError(_(
                '%s has not been approved yet, so no certificate can be issued.',
                self.name))
        return True

    def action_mark_legacy_attached(self):
        if not (self.env.su or self.env.user.has_group(
                'jobproof.group_jobproof_coordinator')):
            raise UserError(_(
                'Only a coordinator or manager can record that a certificate '
                'was attached to the old system.'))
        for task in self:
            task._assert_issuable()
            if task.legacy_attached:
                continue
            task.write({
                'legacy_attached': True,
                'legacy_attached_by_id': self.env.user.id,
                'legacy_attached_on': fields.Datetime.now(),
            })
            task.message_post(body=_(
                'Certificate attached to old system job %s.',
                task.legacy_number))
        return True

    def action_unmark_legacy_attached(self):
        if not (self.env.su or self.env.user.has_group(
                'jobproof.group_jobproof_manager')):
            raise UserError(_('Only an inspection manager can undo this.'))
        self.write({'legacy_attached': False,
                    'legacy_attached_by_id': False,
                    'legacy_attached_on': False})
        return True

    def _certificate_token(self, expires):
        """Signature for a certificate link that works without signing in."""
        self.ensure_one()
        return misc.hmac(self.env(su=True), 'jobproof-certificate', (self.id, int(expires)))

    def certificate_links(self, minutes=10):
        """Short-lived preview and download links, for a phone's browser.

        The phone's own browser opens PDFs reliably but cannot send the app's
        sign-in token, so the link carries a signature for this one
        certificate that expires after a few minutes.
        """
        self.ensure_one()
        self._assert_issuable()
        expires = int(time.time()) + minutes * 60
        base = '%s/jobproof/certificate/%s/view?exp=%s&token=%s' % (
            self.get_base_url(), self.id, expires, self._certificate_token(expires))
        return {'preview_url': base, 'download_url': base + '&download=1', 'expires': expires}

    def action_preview_certificate(self):
        """Open the certificate in a tab, the same PDF the download gives."""
        self.ensure_one()
        self._assert_issuable()
        return {
            'type': 'ir.actions.act_url',
            'url': '/jobproof/certificate/%s' % self.id,
            'target': 'new',
        }

    def action_download_word(self):
        self.ensure_one()
        self._assert_issuable()
        return {
            'type': 'ir.actions.act_url',
            'url': '/jobproof/certificate/%s?download=1&format=docx' % self.id,
            'target': 'self',
        }

    def action_download_certificate(self):
        self.ensure_one()
        self._assert_issuable()
        return {
            'type': 'ir.actions.act_url',
            'url': '/jobproof/certificate/%s?download=1' % self.id,
            'target': 'self',
        }

    def certificate_pdf(self):
        """One render, used by the preview and by the download alike.

        When the checklist has a Ready Word template, that document, filled
        with this inspection's values, is the certificate; otherwise the
        built-in layout is used.
        """
        self.ensure_one()
        self._assert_issuable()
        filename = '%s.pdf' % (self.name or 'checklist').replace('/', '-')
        if self._document_template():
            return docx_to_pdf(self.certificate_docx()[0]), filename
        pdf, _kind = self.env['ir.actions.report'].sudo()._render_qweb_pdf(
            'jobproof.action_report_checklist', self.ids)
        return pdf, filename

    def _compute_has_document_template(self):
        for task in self:
            task.has_document_template = bool(task._document_template())

    def _document_template(self):
        """The Ready Word template for this inspection's checklist, if any."""
        self.ensure_one()
        checklist = self.template_id.source_template_id or self.template_id
        if not checklist:
            return self.env['jobproof.document.template']
        templates = self.env['jobproof.document.template'].sudo().search([
            ('checklist_template_id', '=', checklist.id), ('state', '=', 'ready')])
        # A report layout wins over a checklist layout for the certificate.
        return (templates.filtered(lambda t: t.document_type == 'report')
                or templates)[:1]

    def certificate_docx(self):
        """The Word template filled with this inspection's values."""
        self.ensure_one()
        self._assert_issuable()
        template = self._document_template()
        if not template:
            raise UserError(_('No Word report template is set up for the checklist of %s.', self.name))

        remarks_by_code = {
        a.question_id.code: (a.remark or '') 
        for a in self.answer_ids if a.question_id.code
        }
       
        content = fill_docx(template._document_bytes(), self._document_values(template),
                            signatures=self._signature_blocks(template),remarks_by_code=remarks_by_code)
        return content, '%s.docx' % (self.name or 'checklist').replace('/', '-')

    def _inspector_signature(self):
        """The signature of whoever did this inspection.

        Taken on the inspection when they signed there, otherwise the one kept
        on their employee record - it is theirs on every certificate.
        """
        self.ensure_one()
        task = self.sudo()
        return task.inspector_signature or task.inspector_id.jobproof_signature or False

    def _signature_blocks(self, template):
        """Signatures that go into the document without a placeholder.

        A form usually has an "Inspector's signature" box but no
        {{inspector_signature}} in it; the inspector's signature is placed
        under that label (or at the end of the form when there is none), unless
        the template already puts it somewhere through a placeholder.
        """
        self.ensure_one()
        task = self.sudo()
        mapped = set(template.placeholder_ids.filtered(
            lambda l: l.mapping_type == 'system').mapped('system_field'))
        blocks = []
        signature = task._inspector_signature()
        if signature and 'inspector_signature' not in mapped:
            blocks.append(SignatureBlock(
                'inspector', DocxImage(base64.b64decode(signature)),
                name=task.inspector_id.name or '', fallback_title=_('Inspector Signature')))
        if (task.customer_signature and 'customer_signature' not in mapped
                and task.template_id.customer_signature != 'none'):
            blocks.append(SignatureBlock(
                'customer', DocxImage(base64.b64decode(task.customer_signature)),
                name=task.customer_signatory or ''))
        return blocks

    def _document_values(self, template):
        """What fills each {{placeholder}} of `template` for this inspection."""
        self.ensure_one()
        task = self.sudo()
        fmt = lambda d: d.strftime('%d/%m/%Y') if d else ''
        image = lambda b64: DocxImage(base64.b64decode(b64)) if b64 else ''
        equipment, job = task.equipment_id, task.job_id
        system = {
            'job_number': job.name or '',
            'legacy_number': task.legacy_number or '',
            'inspection_number': task.name or '',
            'customer': task.customer_name or job.partner_id.name or '',
            'location': task.location or job.location or '',
            'inspection_date': fmt(task.inspection_date),
            'timesheet_number': task.timesheet_number or '',
            'equipment': equipment.name or '',
            'equipment_code': equipment.code or '',
            'serial_number': equipment.serial_number or '',
            'manufacturer': equipment.manufacturer or '',
            'model': equipment.model_name or '',
            'capacity': equipment.capacity or '',
            'operator': task.operator_name or '',
            'inspector': task.inspector_id.name or '',
            'inspector_code': task.inspector_id.jobproof_code or '',
            'checklist_title': task.template_id.title or '',
            'result': dict(task._fields['result']._description_selection(self.env)).get(task.result, ''),
            'approved_by': task.approved_by_id.name or '',
            'approved_on': fmt(task.approved_on),
            'customer_signatory': task.customer_signatory or '',
            'customer_signature': image(task.customer_signature)
                                  if task.template_id.customer_signature != 'none' else '',
            'inspector_signature': image(task._inspector_signature()),
        }
        answers = {a.question_id.code: a for a in task.answer_ids}
        values = {}
        for line in template.placeholder_ids:
            if line.mapping_type == 'system' and line.system_field:
                values[line.key] = system.get(line.system_field, '')
            elif line.mapping_type == 'field' and line.question_id:
                answer = answers.get(line.question_id.code)
                key_clean = (line.key or '').strip().lower()
                split_match = SPLIT_PATTERN.match((line.key or '').strip().lower())
                box_match = BOX_PATTERN.match(key_clean)
                if split_match and answer:
                    values[line.key] = {
                        '__split_checkboxes__': True,
                        'cols': max(int(split_match.group('cols')), 1),
                        'items': self._checkbox_items_for_docx(answer),
                    }
                elif box_match and answer:
                    raw_text = (answer.as_text() or '').strip()
                    # Remove spaces if you want each digit/letter in its own box
                    chars = [ch for ch in raw_text if not ch.isspace()]
                    values[line.key] = {
                        '__char_boxes__': True,
                        'chars': chars,
                    }    
                elif not answer:
                    values[line.key] = ''
                elif answer.question_type in IMAGE_TYPES:
                    values[line.key] = image(answer.attachment)
                elif answer.question_type in ATTACHMENT_TYPES:
                    values[line.key] = answer.as_text()
                elif answer.question_type == 'date':
                    values[line.key] = fmt(answer.value_date)
                elif answer.question_type == 'checklist_item':
                    values[line.key] = self._format_checklist_item_for_docx(answer)    
                else:
                    values[line.key] = answer.as_text()
        return values

    def _format_checklist_item_for_docx(self, answer):
        """Format checklist items as checked (☑) and unchecked (☐) boxes for Word.
        
        Example output:
            ☑ Low   ☐ Medium   ☐ High
        """
        CHECKED_BOX = "\u2611 "    # Unicode checked ballot box (☑)
        UNCHECKED_BOX = "\u2610 "  # Unicode empty ballot box (☐)

        question = answer.question_id
        options = question.get_options()
        selected = [v.strip().lower() for v in (answer.value_text or '').split(',') if v.strip()]

        formatted = []
        for opt in options:
            box = CHECKED_BOX if opt.strip().lower() in selected else UNCHECKED_BOX
            formatted.append(f"{box}{opt}")

        return "   ".join(formatted) if formatted else (answer.value_text or '')

    def _checkbox_items_for_docx(self, answer):
        """Return [(label, is_checked), ...] for split checkbox rendering."""
        question = answer.question_id
        options = question.get_options() if hasattr(question, 'get_options') else []
        selected = {
            v.strip().lower()
            for v in (answer.value_text or '').split(',')
            if v.strip()
        }
        if options:
            return [(opt.strip(), opt.strip().lower() in selected) for opt in options]
        val = (answer.value_text or '').strip()
        return [(val, bool(val))] if val else []

    def answers_by_section(self):
        """Answers grouped as the checklist reads, for the certificate."""
        self.ensure_one()
        sections = []
        current = None
        for answer in self.answer_ids.sorted(lambda a: (a.sequence, a.id)):
            if current is None or current['title'] != answer.section_name:
                current = {'title': answer.section_name, 'answers': []}
                sections.append(current)
            current['answers'].append(answer)
        return sections

    def to_mobile_dict(self, include_checklist=False):
        self.ensure_one()
        payload = {
            'id': self.id,
            'name': self.name,
            'job': self.job_id.name,
            'legacy_number': self.legacy_number or '',
            'equipment': self.equipment_id.display_name,
            'equipment_serial': self.equipment_id.serial_number or '',
            'customer': self.job_id.partner_id.name or '',
            'customer_name': self.customer_name or self.job_id.partner_id.name or '',
            'location': self.location or self.job_id.location or '',
            'inspection_date': fields.Date.to_string(self.inspection_date)
                               if self.inspection_date else '',
            'timesheet_number': self.timesheet_number or '',
            'state': self.state,
            'state_label': dict(STATES).get(self.state),
            'step': self.step,
            'rejection_reason': self.rejection_reason or '',
            'answered_count': self.answered_count,
            'question_count': self.question_count,
            'has_customer_signature': bool(self.customer_signature),
            'has_inspector_signature': bool(self.inspector_signature),
            'requires_customer_signature':
                self.template_id.requires_customer_signature,
            'customer_signature_mode': self.template_id.customer_signature or 'optional',
            'postponed_count': self.postponed_count,
            'original_date': fields.Date.to_string(self.original_date)
                             if self.original_date else '',
            'checklist_title': self.template_id.title or '',
            'checklist_revision': self.template_id.revision,
            # The day it is planned for. Kept under its old key as well, for
            # app builds released before jobs lost their own date.
            'requested_date': fields.Date.to_string(self.inspection_date)
                              if self.inspection_date else '',
            'checklist_type': self.checklist_type,
            'operator_name': self.operator_name or '',
            'contact_name': self.job_id.contact_name or '',
            'contact_phone': self.job_id.contact_phone or '',
            'job_notes': self.job_id.notes or '',
            'draft_saved_on': fields.Datetime.to_string(self.draft_saved_on)
                              if self.draft_saved_on else '',
            'submitted_on': fields.Datetime.to_string(self.submitted_on)
                            if self.submitted_on else '',
            'approved_on': fields.Datetime.to_string(self.approved_on)
                           if self.approved_on else '',
            'result': self.result or '',
            'certificate_ready': self.state == 'approved',
            'has_previous': bool(self._previous_inspection()),
        }
        if include_checklist and self.template_id:
            self.build_answer_sheet()
            payload['checklist'] = self.template_id.to_mobile_dict()
            payload['answers'] = {
                a.question_id.code: a.to_mobile_value() for a in self.answer_ids}
        return payload

    # ------------------------------------------------------------------
    # Mobile intake
    # ------------------------------------------------------------------
    def _apply_mobile_payload(self, payload):
        """Write what a client sent, touching only what it actually sent.

        Refuses outright once the inspection has left the inspector's hands:
        the controllers check too, but the rule belongs on the model so no
        future caller can sidestep it.

        A merge rather than a replace: the phone posts the page the inspector
        is on, not the whole checklist, and a save that wiped the other forty
        answers would be worse than no save at all. The same reasoning covers
        signatures - an absent one means "unchanged", not "erase it".
        """
        self.ensure_one()
        if not isinstance(payload, dict):
            raise UserError(_('Malformed request body.'))
        if self.state in ('submitted', 'approved', 'cancelled'):
            raise UserError(_(
                '%s has already been submitted and cannot be changed. Ask your '
                'manager to return it if it needs a correction.', self.name))

        header = {}
        for key, field in (('customer_name', 'customer_name'),
                           ('location', 'location'),
                           ('timesheet_number', 'timesheet_number'),
                           ('customer_signatory', 'customer_signatory')):
            if key in payload and payload[key] is not None:
                header[field] = payload[key]
        if payload.get('inspection_date'):
            header['inspection_date'] = payload['inspection_date']

        for key, field in (('customer_signature', 'customer_signature'),
                           ('inspector_signature', 'inspector_signature')):
            raw = payload.get(key)
            if not raw:
                continue
            if key == 'customer_signature' and self.template_id.customer_signature == 'none':
                continue
            data = raw.split('base64,')[-1]
            try:
                base64.b64decode(data, validate=True)
            except Exception:  # noqa: BLE001 - drop a malformed signature
                _logger.warning('Discarded a malformed %s on %s', key, self.name)
                continue
            header[field] = data

        if header:
            self.write(header)
        # A signature drawn once becomes the inspector's own, so it is
        # applied by itself on every inspection that follows.
        employee = self.inspector_id.sudo()
        if header.get('inspector_signature') and employee and not employee.jobproof_signature:
            employee.jobproof_signature = header['inspector_signature']

        answers = payload.get('answers') or {}
        if not isinstance(answers, dict):
            raise UserError(_('"answers" must be an object of code -> value.'))
        if answers:
            self.build_answer_sheet()
            by_code = {a.question_id.code: a for a in self.answer_ids}
            unknown = [code for code in answers if code not in by_code]
            if unknown:
                # Ignored rather than refused: an app on a slightly older
                # revision of the checklist should still be able to save.
                _logger.info('Ignoring %s unknown answer code(s) on %s.',
                             len(unknown), self.name)
            for code, value in answers.items():
                if code in by_code:
                    by_code[code].apply_mobile_value(value)
        return True

    def action_release_to_inspector(self):
        """Release an individual draft inspection task to its assigned inspector."""
        for task in self:
            if task.state != 'draft':
                continue
            if not task.inspector_id:
                raise UserError(_("Please assign an Inspector before releasing this inspection."))
            if not task.inspection_date:
                raise UserError(_("Please set the Date of Inspection before releasing."))

            # --- NEW: Soft-warning check for daily limit ---
            if not self.env.context.get('skip_daily_limit_warning'):
                limit = self._daily_limit()
                if limit:
                    count = self.sudo().search_count([
                        ('inspector_id', '=', task.inspector_id.id),
                        ('inspection_date', '=', task.inspection_date),
                        ('state', '!=', 'cancelled'),
                    ])
                    if count > limit:
                        wizard = self.env['jobproof.release.confirm.wizard'].create({
                            'task_id': task.id,
                            'message': _(
                                '- %(inspector)s has %(count)s inspections on %(date)s (limit: %(limit)s).',
                                inspector=task.inspector_id.sudo().name,
                                count=count,
                                date=task.inspection_date.strftime('%d/%m/%Y'),
                                limit=limit,
                            ),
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

            task.write({'state': 'assigned'})

            # Keep parent job in sync if it was still in draft
            if task.job_id and task.job_id.state == 'draft':
                task.job_id.write({'state': 'assigned'})

            task.message_post(
                body=_("Inspection released to inspector: %s") % (task.inspector_id.name or '')
            )
        return True