from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Bring existing work onto the 18.0.1.2.0 rules.

    Jobs and tasks are renumbered from their old-system job number (JP/2026/00001
    becomes JP-JO40773), and every inspection already released gets its own
    frozen copy of its checklist, as new releases now do.
    """
    env = api.Environment(cr, SUPERUSER_ID, {})
    # (Renumbering from the old job number was dropped in 18.0.1.5.0.)
    released = env['jobproof.task'].search([('state', 'not in', ('draft', 'cancelled'))])
    released._issue_checklist()
