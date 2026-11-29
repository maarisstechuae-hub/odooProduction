from odoo import models


class IrActionsReport(models.Model):
    _inherit = 'ir.actions.report'

    def _build_wkhtmltopdf_args(self, *args, **kwargs):
        # The wkhtmltopdf on this server reads the page as Latin-1 when the
        # charset meta comes late in the head, turning "–" into "â€“" and
        # breaking accented or Arabic names. Telling it the encoding fixes
        # every report, the certificates included.
        return super()._build_wkhtmltopdf_args(*args, **kwargs) + ['--encoding', 'utf-8']
