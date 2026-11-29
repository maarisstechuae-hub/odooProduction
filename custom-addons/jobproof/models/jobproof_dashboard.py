from datetime import datetime

from dateutil.relativedelta import relativedelta

from odoo import api, fields, models, tools, _


class JobproofInspectorStatus(models.Model):
    """What every inspector is carrying, as management asks about it.

    A SQL view, because this page compares a dozen people at once and a dozen
    records each running six searches is how a dashboard becomes the slowest
    screen in the system.
    """

    _name = 'jobproof.inspector.status'
    _description = 'Inspector Status'
    _auto = False
    _order = 'open_count desc, inspector_name'
    _rec_name = 'inspector_name'

    inspector_id = fields.Many2one('hr.employee', string='Inspector',
                                   readonly=True)
    inspector_name = fields.Char(readonly=True)
    inspector_code = fields.Char(readonly=True)

    total_count = fields.Integer(string='Total', readonly=True)
    open_count = fields.Integer(string='Open', readonly=True)
    assigned_count = fields.Integer(string='Not Started', readonly=True)
    in_progress_count = fields.Integer(string='In Progress', readonly=True)
    submitted_count = fields.Integer(string='Awaiting Approval', readonly=True)
    rejected_count = fields.Integer(string='Returned', readonly=True)
    approved_count = fields.Integer(string='Approved', readonly=True)
    failed_count = fields.Integer(string='Failed Results', readonly=True)
    today_count = fields.Integer(string='Due Today', readonly=True)
    overdue_count = fields.Integer(string='Overdue', readonly=True)
    completion_rate = fields.Float(string='Completion %', readonly=True,
                                   group_operator='avg')

    def init(self):
        tools.drop_view_if_exists(self.env.cr, self._table)
        self.env.cr.execute("""
            CREATE OR REPLACE VIEW %s AS (
                SELECT
                    e.id                                   AS id,
                    e.id                                   AS inspector_id,
                    e.name                                 AS inspector_name,
                    e.jobproof_code                        AS inspector_code,
                    COUNT(t.id) FILTER (WHERE t.state <> 'cancelled')
                                                           AS total_count,
                    COUNT(t.id) FILTER (
                        WHERE t.state IN ('assigned','in_progress','rejected'))
                                                           AS open_count,
                    COUNT(t.id) FILTER (WHERE t.state = 'assigned')
                                                           AS assigned_count,
                    COUNT(t.id) FILTER (WHERE t.state = 'in_progress')
                                                           AS in_progress_count,
                    COUNT(t.id) FILTER (WHERE t.state = 'submitted')
                                                           AS submitted_count,
                    COUNT(t.id) FILTER (WHERE t.state = 'rejected')
                                                           AS rejected_count,
                    COUNT(t.id) FILTER (WHERE t.state = 'approved')
                                                           AS approved_count,
                    COUNT(t.id) FILTER (WHERE t.result = 'fail'
                                          AND t.state = 'approved')
                                                           AS failed_count,
                    COUNT(t.id) FILTER (
                        WHERE t.state IN ('assigned','in_progress','rejected')
                          AND t.inspection_date = CURRENT_DATE)
                                                           AS today_count,
                    COUNT(t.id) FILTER (
                        WHERE t.state IN ('assigned','in_progress','rejected')
                          AND t.inspection_date < CURRENT_DATE)
                                                           AS overdue_count,
                    CASE WHEN COUNT(t.id) FILTER (WHERE t.state <> 'cancelled') > 0
                         THEN 100.0 * COUNT(t.id) FILTER (WHERE t.state = 'approved')
                              / COUNT(t.id) FILTER (WHERE t.state <> 'cancelled')
                         ELSE 0 END                        AS completion_rate
                FROM hr_employee e
                LEFT JOIN jobproof_task t ON t.inspector_id = e.id
                LEFT JOIN jobproof_job j ON j.id = t.job_id
                WHERE e.jobproof_is_inspector = TRUE AND e.active = TRUE
                GROUP BY e.id, e.name, e.jobproof_code
            )
        """ % self._table)

    def action_view_tasks(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('%s - Inspections', self.inspector_name),
            'res_model': 'jobproof.task',
            'view_mode': 'list,form',
            'views': [(False, 'list'), (False, 'form')],
            'domain': [('inspector_id', '=', self.inspector_id.id)],
        }


OPEN_TASK_STATES = ('assigned', 'in_progress', 'rejected')
CHECKLIST_TYPES = ('equipment', 'operator')
PERIODS = ('month', 'quarter', 'year', 'all')


class JobproofDashboard(models.AbstractModel):
    """The numbers behind the JobProof dashboard client action.

    One call returns the whole page, so the screen paints once instead of
    flickering in tile by tile. Everything is read as the current user: the
    record rules already decide what an inspector may see, and the dashboard
    must not become the one screen that shows them everybody else's work.
    """

    _name = 'jobproof.dashboard'
    _description = 'JobProof Dashboard'

    @api.model
    def get_dashboard_data(self, period='all', filters=None):
        Task = self.env['jobproof.task']
        Job = self.env['jobproof.job']
        Task.check_access('read')
        Job.check_access('read')

        if period not in PERIODS:
            period = 'all'
        filters = filters or {}
        today = fields.Date.context_today(self)
        start = self._period_start(period, today)
        today_str = fields.Date.to_string(today)

        # Category and inspector narrow everything, live figures included;
        # status and the date range narrow the period figures and charts.
        scope = []
        if filters.get('category_id'):
            scope.append(('equipment_id.category_id', '=', int(filters['category_id'])))
        if filters.get('inspector_id'):
            scope.append(('inspector_id', '=', int(filters['inspector_id'])))
        checklist_type = filters.get('checklist_type')
        if checklist_type in CHECKLIST_TYPES:
            scope.append(('checklist_type', '=', checklist_type))
        else:
            checklist_type = False
        date_from, date_to = filters.get('date_from'), filters.get('date_to')

        # Inspections are scheduled on their own date; jobs, having none,
        # count from when they were opened.
        task_domain = list(scope)
        job_domain = []
        if date_from or date_to:
            period = 'custom'
            if date_from:
                task_domain.append(('inspection_date', '>=', date_from))
                job_domain.append(('create_date', '>=', date_from))
            if date_to:
                task_domain.append(('inspection_date', '<=', date_to))
                job_domain.append(('create_date', '<', fields.Date.to_string(
                    fields.Date.from_string(date_to) + relativedelta(days=1))))
        elif start:
            task_domain.append(('inspection_date', '>=', start))
            job_domain.append(('create_date', '>=', start))
        if filters.get('state'):
            task_domain.append(('state', '=', filters['state']))
        job_scope = scope + ([('state', '=', filters['state'])] if filters.get('state') else [])
        if job_scope:
            job_domain.append(('task_ids', 'any', job_scope))
        live_task = [('state', 'in', list(OPEN_TASK_STATES))] + scope

        task_states = dict(Task._read_group(task_domain, ['state'], ['__count']))
        job_states = dict(Job._read_group(job_domain, ['state'], ['__count']))
        results = dict(Task._read_group(
            task_domain + [('state', '=', 'approved')], ['result'], ['__count']))
        passed, failed = results.get('pass', 0), results.get('fail', 0)

        kpis_live = [
            self._kpi('open', _('Open Inspections'), 'fa-clipboard',
                      'jobproof.task', live_task),
            self._kpi('today', _('Due Today'), 'fa-calendar-check-o',
                      'jobproof.task',
                      live_task + [('inspection_date', '=', today_str)]),
            self._kpi('overdue', _('Overdue'), 'fa-exclamation-triangle',
                      'jobproof.task',
                      live_task + [('inspection_date', '<', today_str)]),
            self._kpi('approval', _('Awaiting Approval'), 'fa-hourglass-half',
                      'jobproof.task', [('state', '=', 'submitted')] + scope),
        ]
        kpis_period = [
            self._kpi('jobs', _('Jobs'), 'fa-briefcase', 'jobproof.job',
                      job_domain, value=sum(job_states.values())),
            self._kpi('tasks', _('Inspections'), 'fa-search', 'jobproof.task',
                      task_domain + [('state', '!=', 'cancelled')],
                      value=sum(v for k, v in task_states.items()
                                if k != 'cancelled')),
            self._kpi('approved', _('Approved'), 'fa-check-circle',
                      'jobproof.task', task_domain + [('state', '=', 'approved')],
                      value=task_states.get('approved', 0)),
            self._kpi('pass_rate', _('Pass Rate'), 'fa-line-chart',
                      'jobproof.task', task_domain + [('state', '=', 'approved')],
                      value=round(100.0 * passed / (passed + failed), 1)
                      if passed + failed else 0, suffix='%'),
        ]

        return {
            'period': period,
            'today': today_str,
            'user_name': self.env.user.name,
            'kpis_live': kpis_live,
            'kpis_period': kpis_period,
            'task_states': self._selection_series(
                Task, 'state', task_states, task_domain),
            'job_states': self._selection_series(
                Job, 'state', job_states, job_domain),
            'results': self._selection_series(
                Task, 'result', results,
                task_domain + [('state', '=', 'approved')]),
            'trend': self._monthly_trend(today, scope, job_scope),
            'inspectors': self._inspector_workload(task_domain),
            'customers': self._top_customers(job_domain),
            'categories': self._category_split(task_domain),
            'overdue_tasks': self._overdue_tasks(live_task, today),
            'recent_jobs': self._recent_jobs(job_domain),
            'inspector_status': self._inspector_status(checklist_type),
            'checklist_type': checklist_type or '',
            'type_split': self._type_split(task_domain, scope),
            'approvals': self._approvals(scope, today),
            'is_manager': self.env.user.has_group('jobproof.group_jobproof_manager'),
            'filters': filters,
            'filter_options': self._filter_options(),
            'counts': {
                'equipment': self.env['jobproof.equipment'].search_count([]),
                'customers': self.env['res.partner'].search_count(
                    [('jobproof_is_customer', '=', True)]),
                # A count, not a list: inspectors may not read hr.employee.
                'inspectors': self.env['hr.employee'].sudo().search_count(
                    [('jobproof_is_inspector', '=', True)]),
            },
        }

    # ------------------------------------------------------------------
    @api.model
    def _period_start(self, period, today):
        if period == 'month':
            return fields.Date.to_string(today.replace(day=1))
        if period == 'quarter':
            month = 3 * ((today.month - 1) // 3) + 1
            return fields.Date.to_string(today.replace(month=month, day=1))
        if period == 'year':
            return fields.Date.to_string(today.replace(month=1, day=1))
        return False

    @api.model
    def _kpi(self, key, label, icon, model, domain, value=None, suffix=''):
        if value is None:
            value = self.env[model].search_count(domain)
        return {'key': key, 'label': label, 'icon': icon, 'value': value,
                'suffix': suffix, 'model': model, 'domain': domain}

    @api.model
    def _selection_series(self, model, field, counts, domain):
        labels = dict(model._fields[field]._description_selection(self.env))
        return [{'key': key, 'label': labels.get(key, key), 'count': counts[key],
                 'domain': domain + [(field, '=', key)]}
                for key in labels if counts.get(key)]

    @api.model
    def _monthly_trend(self, today, scope=(), job_scope=()):
        first = today.replace(day=1) - relativedelta(months=11)
        months = [first + relativedelta(months=i) for i in range(12)]
        start = fields.Date.to_string(first)

        def by_month(model, date_field, domain):
            rows = self.env[model]._read_group(
                domain + [(date_field, '>=', start)],
                ['%s:month' % date_field], ['__count'])
            return {d.strftime('%Y-%m'): count for d, count in rows if d}

        jobs = by_month('jobproof.job', 'create_date',
                        [('task_ids', 'any', list(job_scope))] if job_scope else [])
        submitted = by_month('jobproof.task', 'submitted_on', list(scope))
        approved = by_month('jobproof.task', 'approved_on',
                            [('state', '=', 'approved')] + list(scope))
        keys = [m.strftime('%Y-%m') for m in months]
        return {
            'labels': [m.strftime('%b %y') for m in months],
            'jobs': [jobs.get(k, 0) for k in keys],
            'submitted': [submitted.get(k, 0) for k in keys],
            'approved': [approved.get(k, 0) for k in keys],
        }

    @api.model
    def _inspector_workload(self, task_domain, limit=10):
        rows = self.env['jobproof.task']._read_group(
            task_domain + [('inspector_id', '!=', False),
                           ('state', '!=', 'cancelled')],
            ['inspector_id', 'state'], ['__count'])
        by_inspector = {}
        for inspector, state, count in rows:
            entry = by_inspector.setdefault(inspector.id, {
                'id': inspector.id, 'name': inspector.sudo().name, 'total': 0})
            entry[state] = count
            entry['total'] += count
        ranked = sorted(by_inspector.values(), key=lambda e: -e['total'])
        return ranked[:limit]

    @api.model
    def _top_customers(self, job_domain, limit=8):
        rows = self.env['jobproof.job']._read_group(
            job_domain, ['partner_id'], ['__count'],
            order='__count desc', limit=limit)
        return [{'id': partner.id, 'name': partner.display_name, 'count': count}
                for partner, count in rows if partner]

    @api.model
    def _category_split(self, task_domain):
        rows = self.env['jobproof.task']._read_group(
            task_domain + [('state', '!=', 'cancelled')],
            ['equipment_id'], ['__count'])
        by_category = {}
        for equipment, count in rows:
            category = equipment.category_id
            entry = by_category.setdefault(category.id or 0, {
                'id': category.id or False,
                'name': category.name or _('Uncategorised'), 'count': 0})
            entry['count'] += count
        return sorted(by_category.values(), key=lambda e: -e['count'])

    @api.model
    def _overdue_tasks(self, live_task, today, limit=8):
        tasks = self.env['jobproof.task'].search(
            live_task + [('inspection_date', '<',
                          fields.Date.to_string(today))])
        tasks = tasks.sorted(lambda t: t.inspection_date)[:limit]
        return [{
            'id': task.id,
            'name': task.name,
            'equipment': task.equipment_id.display_name,
            'inspector': task.inspector_id.sudo().name or '',
            'state': task.state,
            'state_label': dict(task._fields['state']._description_selection(
                self.env)).get(task.state),
            'date': fields.Date.to_string(task.inspection_date),
            'days_late': (today - task.inspection_date).days,
        } for task in tasks]

    @api.model
    def _filter_options(self):
        """Choices for the dashboard's filter bar."""
        categories = self.env['jobproof.equipment.category'].search([])
        inspectors = self.env['hr.employee'].sudo().search(
            [('jobproof_is_inspector', '=', True)], order='name')
        labels = dict(self.env['jobproof.task']._fields['state']._description_selection(self.env))
        return {
            'categories': [{'id': c.id, 'name': c.name} for c in categories],
            'inspectors': [{'id': e.id, 'name': e.name} for e in inspectors],
            'states': [{'key': k, 'name': v} for k, v in labels.items() if k != 'draft'],
        }

    @api.model
    def _approvals(self, scope, today, limit=50):
        """Checklists submitted and waiting on a manager, oldest first."""
        if not self.env.user.has_group('jobproof.group_jobproof_manager'):
            return []
        tasks = self.env['jobproof.task'].search(
            [('state', '=', 'submitted')] + list(scope), order='submitted_on asc, id', limit=limit)
        return [{
            'id': task.id,
            'name': task.name,
            'legacy': task.legacy_number or '',
            'equipment': task.equipment_id.display_name,
            'customer': task.job_id.partner_id.display_name,
            'inspector': task.inspector_id.sudo().name or '',
            'checklist': task.template_id.title or task.template_id.name or '',
            'result': task.result or '',
            'submitted_on': fields.Datetime.to_string(task.submitted_on) if task.submitted_on else '',
            'days_waiting': (today - task.submitted_on.date()).days if task.submitted_on else 0,
        } for task in tasks]

    @api.model
    def _type_split(self, task_domain, scope):
        """Equipment checklists and operator checklists side by side."""
        Task = self.env['jobproof.task']
        base = [d for d in task_domain if not (isinstance(d, tuple) and d[0] == 'checklist_type')]
        live = [d for d in scope if not (isinstance(d, tuple) and d[0] == 'checklist_type')]
        labels = dict(Task._fields['checklist_type']._description_selection(self.env))
        rows = []
        for key in CHECKLIST_TYPES:
            mine = [('checklist_type', '=', key)]
            states = dict(Task._read_group(base + mine, ['state'], ['__count']))
            results = dict(Task._read_group(
                base + mine + [('state', '=', 'approved')], ['result'], ['__count']))
            passed, failed = results.get('pass', 0), results.get('fail', 0)
            rows.append({
                'key': key,
                'label': labels.get(key, key),
                'total': sum(v for k, v in states.items() if k != 'cancelled'),
                'open': Task.search_count(live + mine + [('state', 'in', list(OPEN_TASK_STATES))]),
                'awaiting': Task.search_count(live + mine + [('state', '=', 'submitted')]),
                'approved': states.get('approved', 0),
                'failed': failed,
                'pass_rate': round(100.0 * passed / (passed + failed), 1) if passed + failed else 0,
            })
        return rows

    @api.model
    def _inspector_status(self, checklist_type=False):
        """Where every inspector stands right now, for managers and oversight."""
        Status = self.env['jobproof.inspector.status']
        if not Status.has_access('read'):
            return []
        if checklist_type:
            return self._inspector_status_for_type(checklist_type)
        rows = []
        for line in Status.search([], limit=40):
            if line.overdue_count:
                status = 'overdue'
            elif line.in_progress_count:
                status = 'inspecting'
            elif line.today_count:
                status = 'today'
            elif line.open_count:
                status = 'assigned'
            else:
                status = 'free'
            login = line.inspector_id.sudo().jobproof_last_login
            rows.append({
                'id': line.inspector_id.id,
                'name': line.inspector_name,
                'code': line.inspector_code or '',
                'status': status,
                'today': line.today_count,
                'open': line.open_count,
                'in_progress': line.in_progress_count,
                'overdue': line.overdue_count,
                'awaiting': line.submitted_count,
                'returned': line.rejected_count,
                'approved': line.approved_count,
                'last_login': fields.Datetime.to_string(login) if login else '',
            })
        order = {'overdue': 0, 'inspecting': 1, 'today': 2, 'assigned': 3, 'free': 4}
        return sorted(rows, key=lambda r: (order[r['status']], r['name']))

    @api.model
    def _inspector_status_for_type(self, checklist_type):
        """The same table, counting one kind of checklist only."""
        Task = self.env['jobproof.task'].sudo()
        today = fields.Date.context_today(self)
        inspectors = self.env['hr.employee'].sudo().search(
            [('jobproof_is_inspector', '=', True)], order='name', limit=40)
        counts = {}
        for inspector, state, count in Task._read_group(
                [('checklist_type', '=', checklist_type), ('inspector_id', 'in', inspectors.ids)],
                ['inspector_id', 'state'], ['__count']):
            counts.setdefault(inspector.id, {})[state] = count
        open_domain = [('checklist_type', '=', checklist_type),
                       ('state', 'in', list(OPEN_TASK_STATES))]
        dated = {}
        for inspector, day, count in Task._read_group(
                open_domain + [('inspector_id', 'in', inspectors.ids)],
                ['inspector_id', 'inspection_date:day'], ['__count']):
            entry = dated.setdefault(inspector.id, {'today': 0, 'overdue': 0})
            if isinstance(day, datetime):
                day = day.date()
            if day == today:
                entry['today'] += count
            elif day and day < today:
                entry['overdue'] += count
        rows = []
        for inspector in inspectors:
            c = counts.get(inspector.id, {})
            d = dated.get(inspector.id, {'today': 0, 'overdue': 0})
            open_count = sum(c.get(s, 0) for s in OPEN_TASK_STATES)
            if d['overdue']:
                status = 'overdue'
            elif c.get('in_progress'):
                status = 'inspecting'
            elif d['today']:
                status = 'today'
            elif open_count:
                status = 'assigned'
            else:
                status = 'free'
            login = inspector.jobproof_last_login
            rows.append({
                'id': inspector.id,
                'name': inspector.name,
                'code': inspector.jobproof_code or '',
                'status': status,
                'today': d['today'],
                'open': open_count,
                'in_progress': c.get('in_progress', 0),
                'overdue': d['overdue'],
                'awaiting': c.get('submitted', 0),
                'returned': c.get('rejected', 0),
                'approved': c.get('approved', 0),
                'last_login': fields.Datetime.to_string(login) if login else '',
            })
        order = {'overdue': 0, 'inspecting': 1, 'today': 2, 'assigned': 3, 'free': 4}
        return sorted(rows, key=lambda r: (order[r['status']], r['name']))

    @api.model
    def _recent_jobs(self, job_domain, limit=8):
        labels = dict(self.env['jobproof.job']._fields['state']
                      ._description_selection(self.env))
        return [{
            'id': job.id,
            'name': job.name,
            'legacy': job.legacy_number,
            'customer': job.partner_id.display_name,
            'date': fields.Date.to_string(job.first_inspection_date)
                    if job.first_inspection_date else '',
            'state': job.state,
            'state_label': labels.get(job.state),
            'progress': round(job.progress or 0),
        } for job in self.env['jobproof.job'].search(job_domain, limit=limit)]
