from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Read existing Word templates again, so brace typos in them are flagged."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    env['jobproof.document.template'].with_context(active_test=False).search([])._sync_placeholders()
