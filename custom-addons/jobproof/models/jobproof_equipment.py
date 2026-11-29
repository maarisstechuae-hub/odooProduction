from odoo import api, fields, models, _


class JobproofEquipmentCategory(models.Model):
    """What kind of thing this is: crane, forklift, pressure vessel."""

    _name = 'jobproof.equipment.category'
    _description = 'Equipment Category'
    _order = 'sequence, name'

    name = fields.Char(required=True)
    code = fields.Char()
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    checklist_template_id = fields.Many2one(
        'jobproof.checklist.template', string='Default Checklist',
        domain="[('task_id', '=', False)]",
        help='Proposed automatically when equipment of this category is added '
             'to a job, so a coordinator picks it only when it differs.',
    )
    equipment_count = fields.Integer(compute='_compute_equipment_count')

    _sql_constraints = [
        ('name_unique', 'unique(name)',
         'An equipment category with this name already exists.'),
    ]

    @api.depends('name')
    def _compute_equipment_count(self):
        counts = dict(self.env['jobproof.equipment']._read_group(
            [('category_id', 'in', self.ids)], ['category_id'],
            ['__count'])) if self.ids else {}
        for record in self:
            record.equipment_count = counts.get(record, 0)


class JobproofEquipment(models.Model):
    """One identifiable thing that gets inspected, over and over.

    Equipment is a master because the same crane is inspected every year: its
    serial, capacity and owner should be typed once, not re-entered on every
    job card by whoever happens to be on site.
    """

    _name = 'jobproof.equipment'
    _description = 'Equipment'
    _inherit = ['mail.thread']
    _order = 'name'
    _rec_names_search = ['name', 'code', 'serial_number']

    name = fields.Char(string='Description', required=True, tracking=True)
    code = fields.Char(string='Equipment Code', copy=False, index=True,
                       tracking=True)
    active = fields.Boolean(default=True)

    category_id = fields.Many2one('jobproof.equipment.category',
                                  string='Category', tracking=True)
    partner_id = fields.Many2one('res.partner', string='Owner / Customer',
                                 tracking=True, index=True)
    location = fields.Char(string='Usual Location')

    manufacturer = fields.Char(tracking=True)
    model_name = fields.Char(string='Model')
    serial_number = fields.Char(string='Serial Number', copy=False,
                                index=True, tracking=True)
    year_of_manufacture = fields.Char()
    capacity = fields.Char(help='SWL, tonnage, kVA - whatever this type is rated in.')

    checklist_template_id = fields.Many2one(
        'jobproof.checklist.template', string='Checklist',
        domain="[('task_id', '=', False)]",
        help='Overrides the category default for this one item.',
    )
    effective_checklist_id = fields.Many2one(
        'jobproof.checklist.template', string='Checklist Used',
        compute='_compute_effective_checklist',
        help='The checklist proposed when this equipment is added to a job: '
             'its own, or else its category default.')
    notes = fields.Text()

    task_ids = fields.One2many('jobproof.task', 'equipment_id', readonly=True)
    task_count = fields.Integer(compute='_compute_task_stats')
    last_inspected_on = fields.Date(compute='_compute_task_stats', store=True)

    _sql_constraints = [
        ('code_unique', 'unique(code)', 'That equipment code is already in use.'),
    ]

    @api.depends('checklist_template_id', 'category_id.checklist_template_id')
    def _compute_effective_checklist(self):
        for record in self:
            record.effective_checklist_id = record.resolve_checklist()

    @api.depends('task_ids.state', 'task_ids.inspection_date')
    def _compute_task_stats(self):
        for record in self:
            done = record.task_ids.filtered(lambda t: t.state == 'approved')
            record.task_count = len(record.task_ids)
            dates = done.mapped('inspection_date')
            record.last_inspected_on = max(dates) if dates else False

    @api.depends('name', 'code', 'serial_number')
    def _compute_display_name(self):
        for record in self:
            bits = [record.name or '']
            if record.code:
                bits.insert(0, '[%s]' % record.code)
            if record.serial_number:
                bits.append('(%s)' % record.serial_number)
            record.display_name = ' '.join(b for b in bits if b)

    def resolve_checklist(self):
        """The checklist this equipment should be inspected against."""
        self.ensure_one()
        return self.checklist_template_id or self.category_id.checklist_template_id

    def action_view_tasks(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Inspections of %s', self.display_name),
            'res_model': 'jobproof.task',
            'view_mode': 'list,form',
            'views': [(False, 'list'), (False, 'form')],
            'domain': [('equipment_id', '=', self.id)],
        }
