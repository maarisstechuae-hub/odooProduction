from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError

FIELD_TYPES = [
    ('text', 'Text'),
    ('textarea', 'Long Text'),
    ('number', 'Number'),
    ('decimal', 'Decimal'),
    ('date', 'Date'),
    ('yesno', 'Yes / No'),
    ('pass_fail', 'Pass / Fail / N.A.'),
    ('select', 'Dropdown'),
    ('photo', 'Photo'),
    ('signature', 'Signature'),
    ('attachment', 'Attachment'),
   ('checklist_item', 'Checklist Item'),
]

# Answers whose value lives in the boolean column rather than as text.
BOOLEAN_TYPES = ('yesno',)
# Answers that are an attachment rather than a scalar.
ATTACHMENT_TYPES = ('photo', 'signature', 'attachment')
# Of those, the ones that are pictures (printed as an image, not a file name).
IMAGE_TYPES = ('photo', 'signature')
CUSTOMER_SIGNATURE = [
    ('none', 'Not Needed'),
    ('optional', 'Optional'),
    ('required', 'Required'),
]
# What an issued checklist may no longer change: the questions as asked.
CONTENT_FIELDS = {'name', 'title', 'description', 'section_ids',
                  'customer_signature', 'state', 'active'}


def sequence_key(record):
    """Sort key that survives unsaved rows inside an onchange."""
    return (record.sequence or 0, record._origin.id or 0)


class JobproofChecklistTemplate(models.Model):
    """A checklist as a definition: sections, each holding questions.

    Sections first, questions inside them. The alternative - one flat list
    where a row is either a heading or a question - lets the two drift apart
    and is harder to reason about when a template is revised.
    """

    _name = 'jobproof.checklist.template'
    _description = 'Checklist Template'
    _inherit = ['mail.thread']
    _order = 'name'

    name = fields.Char(string='Checklist Name', required=True, tracking=True)
    code = fields.Char(copy=False, tracking=True)
    title = fields.Char(string='Printed Title', required=True,
                        help='Heading shown on the certificate and in the app.')
    active = fields.Boolean(default=True)
    revision = fields.Integer(default=1, readonly=True, copy=False, tracking=True)
    description = fields.Text()

    category_ids = fields.One2many('jobproof.equipment.category',
                                   'checklist_template_id', readonly=True)
    section_ids = fields.One2many('jobproof.checklist.section', 'template_id',
                                  string='Sections', copy=True)
    question_count = fields.Integer(compute='_compute_counts', store=True)
    section_count = fields.Integer(compute='_compute_counts', store=True)

    checklist_type = fields.Selection(
        [('equipment', 'Equipment Checklist'), ('operator', 'Operator Checklist')],
        string='Checklist Type', default='equipment', required=True,
        tracking=True,
        help='Equipment checklists examine the machine; operator checklists '
             'assess the person operating it. The coordinator picks the type '
             'first when assigning an inspection.')
    state = fields.Selection(
        [('draft', 'Draft'), ('published', 'Published'), ('archived', 'Archived')],
        default='draft', required=True, tracking=True, copy=False)

    customer_signature = fields.Selection(
        CUSTOMER_SIGNATURE, string='Customer Signature', default='optional',
        required=True, tracking=True,
        help='Not Needed hides the customer signature on the app and the web; '
             'Optional shows it without insisting; Required blocks submission '
             'until the customer has signed.')
    requires_customer_signature = fields.Boolean(
        compute='_compute_requires_customer_signature')

    # A checklist with a task is the copy issued for that one inspection; one
    # without is a reusable template. Copying on release means editing a
    # template later never changes what an inspector was already asked.
    task_id = fields.Many2one('jobproof.task', string='Issued For',
                              readonly=True, copy=False, index=True,
                              ondelete='cascade')
    source_template_id = fields.Many2one(
        'jobproof.checklist.template', string='Copied From', readonly=True,
        copy=False, ondelete='set null')
    is_locked = fields.Boolean(compute='_compute_is_locked')

    @api.depends('section_ids.question_ids')
    def _compute_counts(self):
        for template in self:
            template.section_count = len(template.section_ids)
            template.question_count = sum(
                len(s.question_ids) for s in template.section_ids)

    @api.depends('customer_signature')
    def _compute_requires_customer_signature(self):
        for template in self:
            template.requires_customer_signature = template.customer_signature == 'required'

    def iter_questions(self):
        """Every question in display order, with its section."""
        self.ensure_one()
        rows = []
        for section in self.section_ids.sorted(sequence_key):
            for question in section.question_ids.sorted(sequence_key):
                rows.append((section, question))
        return rows

    @api.depends('task_id.state')
    def _compute_is_locked(self):
        for template in self:
            template.is_locked = bool(
                template.task_id and template.task_id.state != 'draft')

    def _assert_editable(self):
        if self.env.context.get('jobproof_issue_checklist'):
            return True
        for template in self:
            if template.is_locked:
                raise UserError(_(
                    'Checklist "%s" was issued to %s for %s and can no longer '
                    'change. Edit the template "%s" instead; the next '
                    'inspection picks the change up.',
                    template.name,
                    template.task_id.inspector_id.sudo().name or _('an inspector'),
                    template.task_id.name,
                    template.source_template_id.name or template.name))
        return True

    def write(self, vals):
        if CONTENT_FIELDS.intersection(vals):
            self._assert_editable()
        return super().write(vals)

    def unlink(self):
        self._assert_editable()
        return super().unlink()

    def copy_for_task(self, task):
        """Issue this template to one inspection as a frozen, published copy."""
        self.ensure_one()
        return self.with_context(jobproof_issue_checklist=True).copy({
            'name': _('%(task)s - %(name)s', task=task.name, name=self.name),
            'code': self.code,
            'state': 'published',
            'revision': self.revision,
            'task_id': task.id,
            'source_template_id': self.id,
        })

    @api.constrains('state', 'section_ids')
    def _check_publishable(self):
        for template in self:
            if template.state == 'published' and not template.iter_questions():
                raise ValidationError(_(
                    'Cannot publish "%s": it has no questions.', template.name))

    def action_publish(self):
        for template in self:
            template.write({'state': 'published',
                            'revision': template.revision + 1})
        return True

    def action_draft(self):
        self.write({'state': 'draft'})

    def action_archive_template(self):
        self.write({'state': 'archived'})

    def copy(self, default=None):
        default = dict(default or {})
        default.setdefault('name', _('%s (copy)', self.name))
        default.setdefault('state', 'draft')
        default.setdefault('revision', 1)
        return super().copy(default)

    def to_mobile_dict(self, include_questions=True):
        self.ensure_one()
        payload = {
            'id': self.id,
            'name': self.name,
            'title': self.title,
            'description': self.description or '',
            'revision': self.revision,
            'checklist_type': self.checklist_type,
            'question_count': self.question_count,
            'requires_customer_signature': self.requires_customer_signature,
            'customer_signature': self.customer_signature,
        }
        if not include_questions:
            return payload
        payload['sections'] = [{
            'id': section.id,
            'title': section.name,
            'questions': [q.to_mobile_dict()
                          for q in section.question_ids.sorted(sequence_key)],
        } for section in self.section_ids.sorted(sequence_key)]
        return payload


class JobproofChecklistSection(models.Model):
    """A titled group of questions within a checklist."""

    _name = 'jobproof.checklist.section'
    _description = 'Checklist Section'
    _order = 'sequence, id'

    template_id = fields.Many2one('jobproof.checklist.template', required=True,
                                  ondelete='cascade', index=True)
    sequence = fields.Integer(default=10)
    name = fields.Char(string='Section', required=True)
    question_ids = fields.One2many('jobproof.checklist.question', 'section_id',
                                   string='Questions', copy=True)
    question_count = fields.Integer(compute='_compute_question_count')

    @api.depends('question_ids')
    def _compute_question_count(self):
        for section in self:
            section.question_count = len(section.question_ids)

    @api.model_create_multi
    def create(self, vals_list):
        sections = super().create(vals_list)
        sections.template_id._assert_editable()
        return sections

    def write(self, vals):
        self.template_id._assert_editable()
        return super().write(vals)

    def unlink(self):
        self.template_id._assert_editable()
        return super().unlink()


class JobproofChecklistQuestion(models.Model):
    """One thing an inspector has to answer."""

    _name = 'jobproof.checklist.question'
    _description = 'Checklist Question'
    _order = 'sequence, id'

    section_id = fields.Many2one('jobproof.checklist.section', required=True,
                                 ondelete='cascade', index=True)
    template_id = fields.Many2one(related='section_id.template_id', store=True,
                                  index=True)
    sequence = fields.Integer(default=10)

    name = fields.Text(string='Question', required=True)
    code = fields.Char(string='Variable', required=True,
                       help='Used on the printed certificate and in the app.')
    question_type = fields.Selection(FIELD_TYPES, string='Answer Type',
                                     required=True, default='pass_fail')
    required = fields.Boolean(default=True)
    help_text = fields.Char()
    options = fields.Char(
        string='Options',
        help='Comma-separated choices, for a Dropdown answer.')
    allow_remark = fields.Boolean(
        string='Allow Remark', default=True,
        help='An inspector can always explain a failure; turn this off only '
             'for answers where a remark would be noise.')

    _sql_constraints = [
        ('code_unique_per_template', 'unique(template_id, code)',
         'Each question code must be unique within one checklist.'),
    ]

    @api.constrains('question_type', 'options')
    def _check_options(self):
        for question in self:
            if question.question_type == 'select' and not (question.options or '').strip():
                raise ValidationError(_(
                    'Question "%s" is a dropdown but lists no options.',
                    question.name))

    @api.model_create_multi
    def create(self, vals_list):
        questions = super().create(vals_list)
        questions.section_id.template_id._assert_editable()
        return questions

    def write(self, vals):
        self.section_id.template_id._assert_editable()
        return super().write(vals)

    def unlink(self):
        self.section_id.template_id._assert_editable()
        return super().unlink()

    def get_options(self):
        self.ensure_one()
        return [o.strip() for o in (self.options or '').split(',') if o.strip()]

    def to_mobile_dict(self):
        self.ensure_one()
        return {
            'id': self.id,
            'code': self.code,
            'text': self.name,
            'type': self.question_type,
            'required': self.required,
            'help': self.help_text or '',
            'options': self.get_options(),
            'allow_remark': self.allow_remark,
        }
