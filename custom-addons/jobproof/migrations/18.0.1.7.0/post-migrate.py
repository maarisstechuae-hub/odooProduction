from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """18.0.1.7.0:

    * Jobs are numbered CL-0000001, CL-0000002 ... and their inspections
      CL-0000001/001; existing jobs take the new numbers in the order they
      were opened.
    * The checklist's customer signature is now Not Needed / Optional /
      Required; what was required stays required.
    * One inspector, at most 5 inspections a day (system parameter
      jobproof.daily_task_limit).
    """
    env = api.Environment(cr, SUPERUSER_ID, {})
    sequence = env.ref('jobproof.seq_jobproof_job')
    sequence.write({'prefix': 'CL-', 'padding': 7, 'number_next': 1})
    for job in env['jobproof.job'].with_context(active_test=False).search([], order='id'):
        job._renumber(sequence.next_by_id())

    cr.execute("""
        SELECT 1 FROM information_schema.columns
         WHERE table_name = 'jobproof_checklist_template'
           AND column_name = 'requires_customer_signature'
    """)
    if cr.fetchone():
        cr.execute("""
            UPDATE jobproof_checklist_template
               SET customer_signature = CASE WHEN requires_customer_signature
                                             THEN 'required' ELSE 'optional' END
        """)

    params = env['ir.config_parameter'].sudo()
    if not params.get_param('jobproof.daily_task_limit'):
        params.set_param('jobproof.daily_task_limit', '5')
