def migrate(cr, version):
    """Jobs no longer carry a "Requested For" date: each inspection is
    scheduled on its own Date of Inspection. Where an inspection had none,
    it takes the date its job was requested for, so nothing drops off the
    inspectors' calendars. The old column is left in place, unused."""
    cr.execute("""
        SELECT 1 FROM information_schema.columns
         WHERE table_name = 'jobproof_job' AND column_name = 'requested_date'
    """)
    if not cr.fetchone():
        return
    cr.execute("""
        UPDATE jobproof_task t
           SET inspection_date = j.requested_date
          FROM jobproof_job j
         WHERE t.job_id = j.id
           AND t.inspection_date IS NULL
           AND j.requested_date IS NOT NULL
    """)
    cr.execute("""
        UPDATE jobproof_job j
           SET first_inspection_date = sub.d
          FROM (SELECT job_id, MIN(inspection_date) AS d
                  FROM jobproof_task
                 WHERE state != 'cancelled' AND inspection_date IS NOT NULL
                 GROUP BY job_id) sub
         WHERE sub.job_id = j.id
    """)
