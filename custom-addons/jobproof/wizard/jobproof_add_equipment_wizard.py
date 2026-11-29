from odoo import api, fields, models, _
from odoo.exceptions import UserError


class JobproofAddEquipmentWizard(models.TransientModel):
    """Add several pieces of equipment to a job card in one pass.

    A job card for a site with eleven cranes is eleven tasks. Adding them one
    row at a time, each needing its checklist picked by hand, is where a
    coordinator's attention runs out and a checklist gets missed.
    """

    _name = 'jobproof.add.equipment.wizard'
    _description = 'Add Equipment To Job'

    job_id = fields.Many2one('jobproof.job', required=True, ondelete='cascade')
    partner_id = fields.Many2one(related='job_id.partner_id', readonly=True)

    equipment_ids = fields.Many2many(
        'jobproof.equipment', string='Equipment', required=True,
        help='Each becomes one inspection, numbered under this job.')
    inspector_id = fields.Many2one(
        'hr.employee', string='Assign All To',
        domain="[('jobproof_is_inspector', '=', True)]",
        help='Optional. Leave empty to assign each inspection individually '
             'afterwards; a job is often split across several people.')
    inspection_date = fields.Date(
        string='Date of Inspection',
        help='The day these inspections appear on the inspector\'s app. Each '
             'line can still be moved to its own day afterwards.')
    template_id = fields.Many2one(
        'jobproof.checklist.template', string='Override Checklist',
        domain="[('state', '=', 'published'), ('task_id', '=', False), "
               "('checklist_type', '=', 'equipment')]",
        help='Leave empty to use the checklist each piece of equipment already '
             'points at, which is almost always right.')
    only_customer_equipment = fields.Boolean(
        string="Only this customer's equipment", default=True)

    missing_checklist_names = fields.Char(compute='_compute_missing_checklist')

    @api.depends('equipment_ids', 'template_id')
    def _compute_missing_checklist(self):
        """Warn before the save, not after: equipment with no checklist at all
        would otherwise create a task nobody can start."""
        for wizard in self:
            if wizard.template_id:
                wizard.missing_checklist_names = False
                continue
            orphans = wizard.equipment_ids.filtered(
                lambda e: not e.resolve_checklist())
            wizard.missing_checklist_names = ', '.join(
                orphans.mapped('display_name')[:6]) or False

    def action_add(self):
        self.ensure_one()
        job = self.job_id
        if job.state not in ('draft', 'assigned', 'in_progress'):
            raise UserError(_(
                'Equipment cannot be added to %s in its current state.', job.name))

        Task = self.env['jobproof.task']
        created = Task
        already = job.task_ids.filtered(
            lambda t: t.state != 'cancelled').mapped('equipment_id')
        for equipment in self.equipment_ids:
            if equipment in already:
                continue
            template = self.template_id or equipment.resolve_checklist()
            created |= Task.create({
                'job_id': job.id,
                'equipment_id': equipment.id,
                'template_id': template.id or False,
                'inspector_id': self.inspector_id.id or False,
                'inspection_date': self.inspection_date or False,
                'location': equipment.location or job.location,
            })
        if job.state != 'draft':
            # Added to a job already released: hand them out the same way a
            # release does, frozen checklist and notification included.
            ready = created.filtered(lambda t: t.template_id and t.inspector_id
                                     and t.inspection_date)
            ready._issue_checklist()
            ready.write({'state': 'assigned'})
            ready._notify_assignment()
            job.refresh_state()

        skipped = len(self.equipment_ids) - len(created)
        job.message_post(body=_(
            '%s inspection(s) added.%s', len(created),
            _(' %s were already on this job.', skipped) if skipped else ''))
        return {'type': 'ir.actions.act_window_close'}
