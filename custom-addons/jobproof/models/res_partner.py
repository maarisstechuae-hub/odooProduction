from odoo import api, fields, models, _


class ResPartner(models.Model):
    """Customers, with the inspection side of the relationship attached."""

    _inherit = 'res.partner'

    jobproof_is_customer = fields.Boolean(
        string='Inspection Customer', default=False,
        help='Shows in the JobProof customer master and can be picked on a job.')
    jobproof_account_code = fields.Char(
        string='Customer Code', copy=False,
        help='The reference this customer carries in the old system.')

    jobproof_equipment_ids = fields.One2many('jobproof.equipment', 'partner_id',
                                             readonly=True)
    jobproof_equipment_count = fields.Integer(compute='_compute_jobproof_counts')
    jobproof_job_ids = fields.One2many('jobproof.job', 'partner_id', readonly=True)
    jobproof_job_count = fields.Integer(compute='_compute_jobproof_counts')

    @api.depends('jobproof_equipment_ids', 'jobproof_job_ids')
    def _compute_jobproof_counts(self):
        for partner in self:
            partner.jobproof_equipment_count = len(partner.jobproof_equipment_ids)
            partner.jobproof_job_count = len(partner.jobproof_job_ids)

    def action_view_jobproof_equipment(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Equipment of %s', self.display_name),
            'res_model': 'jobproof.equipment',
            'view_mode': 'list,form',
            'views': [(False, 'list'), (False, 'form')],
            'domain': [('partner_id', '=', self.id)],
            'context': {'default_partner_id': self.id},
        }
