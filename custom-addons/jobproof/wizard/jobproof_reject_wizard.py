from odoo import fields, models


class JobproofRejectWizard(models.TransientModel):
    """Asks why before an inspection goes back to its inspector.

    A rejection without a reason is a rejection the inspector will repeat.
    """

    _name = 'jobproof.reject.wizard'
    _description = 'Return Inspection For Correction'

    task_id = fields.Many2one('jobproof.task', required=True, ondelete='cascade')
    reason = fields.Text(required=True,
                         help='Shown to the inspector in the app and on the web.')

    def action_confirm(self):
        self.ensure_one()
        self.task_id.do_reject(self.reason)
        return {'type': 'ir.actions.act_window_close'}
