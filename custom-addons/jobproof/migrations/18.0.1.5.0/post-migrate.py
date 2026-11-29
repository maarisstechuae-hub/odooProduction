from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """JobProof numbers jobs from its own sequence (JO-87244, JO-87245, ...)
    instead of building them from the old system's number, and app usernames
    are no longer case-sensitive."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    sequence = env.ref('jobproof.seq_jobproof_job')
    sequence.write({'prefix': 'JO-', 'padding': 5})
    if sequence.number_next_actual < 87244:
        sequence.number_next = 87244
    # Existing jobs take the new numbers in the order they were opened, their
    # inspections following (JO-87244/001, /002 ...).
    for job in env['jobproof.job'].with_context(active_test=False).search([], order='id'):
        job._renumber(sequence.next_by_id())
    cr.execute("""
        UPDATE hr_employee SET jobproof_login = lower(trim(jobproof_login))
         WHERE jobproof_login IS NOT NULL AND jobproof_login != lower(trim(jobproof_login))
    """)
