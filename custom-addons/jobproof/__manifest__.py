{
    'name': 'JobProof Inspections',
    'version': '18.0.1.7.0',
    'category': 'Services/Inspections',
    'summary': 'Job-card driven equipment inspection: assign, inspect, sign, approve, issue.',
    'description': """
        JobProof
        ========
        Inspection work that starts from a job number, not from a sale.

        The flow
        --------
        1. A coordinator types the job number carried over from the old system
           (JO40773) for reference; JobProof numbers the job from its own sequence (CL-0000001), and the two
           can always be matched back to one another.
        2. The coordinator adds one task per piece of equipment, picks the
           checklist each needs and names the inspector. Tasks are numbered
           under the job - CL-0000001/001, /002 - because a job is the unit
           the customer talks about and a task is the unit an inspector does.
        3. Each inspector fills their own checklist on the phone, capturing the
           customer, location, date and timesheet number as they go. They can
           save a draft and finish it on a full keyboard in the browser.
        4. Before it goes anywhere, the customer signs on the device and the
           inspector's own signature is taken from their employee record.
        5. One manager approves. Only then can the certificate be previewed,
           printed, or downloaded to attach back to the old system.

        Roles
        -----
        * Coordinator ... creates jobs, assigns tasks, maintains checklists
        * Inspector ..... carries out assigned inspections, corrects in the browser
        * Management .... sees every job, task and inspector, changes nothing
    """,
    'author': 'KGRN',
    'depends': ['base', 'mail', 'hr', 'portal'],
    'data': [
        'security/jobproof_groups.xml',
        'security/ir.model.access.csv',
        'security/jobproof_rules.xml',
        'data/jobproof_sequences.xml',
        'data/jobproof_demo_masters.xml',
        'views/jobproof_equipment_views.xml',
        'views/jobproof_checklist_views.xml',
        'views/jobproof_job_views.xml',
        'views/jobproof_task_views.xml',
        'views/jobproof_dashboard_views.xml',
        'views/jobproof_mobile_user_views.xml',
        'views/jobproof_document_template_views.xml',
        'views/jobproof_portal_templates.xml',
        'wizard/jobproof_wizard_views.xml',
        'wizard/jobproof_task_line_wizard_views.xml',
        'report/jobproof_checklist_report.xml',
        'views/jobproof_menus.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'jobproof/static/src/dashboard/jobproof_dashboard.js',
            'jobproof/static/src/dashboard/jobproof_dashboard.xml',
            'jobproof/static/src/dashboard/jobproof_dashboard.scss',
        ],
        'web.assets_frontend': [
            'jobproof/static/src/css/jobproof_portal.css',
            'jobproof/static/src/js/jobproof_portal.js',
            'jobproof/static/src/js/portal_review.js',
        ],
    },
    'installable': True,
    'application': True,
    'license': 'LGPL-3',
}
