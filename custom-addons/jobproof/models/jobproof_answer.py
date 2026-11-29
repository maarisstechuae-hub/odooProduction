import base64

from odoo import api, fields, models, _
from odoo.exceptions import UserError

from .jobproof_checklist_template import ATTACHMENT_TYPES, BOOLEAN_TYPES

# 20 MB once decoded; base64 is a third larger.
MAX_ATTACHMENT_B64 = 20 * 1024 * 1024 * 4 // 3 + 4


class JobproofAnswer(models.Model):
    """One answer to one question, on one inspection.

    Typed columns rather than a single text blob so an answer stays searchable
    and a failure can be counted; the question is denormalised onto the row so
    an old certificate still reads correctly after the template is revised.
    """

    _name = 'jobproof.answer'
    _description = 'Checklist Answer'
    _order = 'sequence, id'

    task_id = fields.Many2one('jobproof.task', required=True,
                              ondelete='cascade', index=True)
    question_id = fields.Many2one('jobproof.checklist.question', required=True,
                                  ondelete='restrict', index=True)
    sequence = fields.Integer(default=10)

    # Denormalised at answer time: a revised template must not rewrite history.
    section_name = fields.Char(readonly=True)
    question_text = fields.Text(related='question_id.name', store=True,
                                string='Question')
    question_code = fields.Char(related='question_id.code', store=True)
    question_type = fields.Selection(related='question_id.question_type',
                                     store=True)
    required = fields.Boolean(related='question_id.required')

    value_text = fields.Text(string='Answer')
    value_bool = fields.Boolean(string='Yes')
    value_number = fields.Float()
    value_date = fields.Date()
    verdict = fields.Selection(
        [('pass', 'Pass'), ('fail', 'Fail'), ('na', 'N.A.')],
        string='Result')
    attachment = fields.Binary(attachment=True)
    attachment_name = fields.Char()
    # The same file, shown as a download link (an Attachment answer) where
    # the picture column would only show a broken image.
    attachment_file = fields.Binary(related='attachment', readonly=False,
                                    string='File')
    remark = fields.Text()

    display_value = fields.Char(compute='_compute_display_value', store=True)

    _sql_constraints = [
        ('one_answer_per_question', 'unique(task_id, question_id)',
         'That question has already been answered on this inspection.'),
    ]

    @api.depends('value_text', 'value_bool', 'value_number', 'value_date',
                 'verdict', 'attachment_name', 'question_type')
    def _compute_display_value(self):
        for answer in self:
            answer.display_value = answer.as_text()

    def is_answered(self):
        """Whether this counts as filled in.

        A Pass/Fail of N.A. is an answer: the inspector looked and recorded
        that it did not apply. An empty one is not.
        """
        self.ensure_one()
        qtype = self.question_type
        if qtype == 'pass_fail':
            return bool(self.verdict)
        if qtype in BOOLEAN_TYPES:
            # A tri-state in a boolean column: anything written counts, and the
            # app always writes one, so an untouched row stays unanswered.
            return bool(self.value_text) or self.value_bool
        if qtype in ATTACHMENT_TYPES:
            return bool(self.attachment)
        if qtype in ('number', 'decimal'):
            return bool(self.value_text)
        if qtype == 'date':
            return bool(self.value_date)
        if qtype == 'checklist_item':
            return bool((self.value_text or '').strip())
        return bool((self.value_text or '').strip())

    def as_text(self):
        """What the certificate prints for this answer."""
        self.ensure_one()
        qtype = self.question_type
        if qtype == 'pass_fail':
            return dict(self._fields['verdict'].selection).get(self.verdict, '')
        if qtype in BOOLEAN_TYPES:
            if not self.is_answered():
                return ''
            return _('Yes') if self.value_bool else _('No')
        if qtype in ATTACHMENT_TYPES:
            if not self.attachment:
                return ''
            return self.attachment_name or _('Attached')
        if qtype in ('number', 'decimal'):
            return self.value_text or ''
        if qtype == 'date':
            return fields.Date.to_string(self.value_date) if self.value_date else ''
        if qtype == 'checklist_item':
            return self.value_text or ''
        return self.value_text or ''

    def to_mobile_value(self):
        self.ensure_one()
        return {
            'verdict': self.verdict or '',
            'value': self.value_text or '',
            'bool': self.value_bool,
            'date': fields.Date.to_string(self.value_date) if self.value_date else '',
            'remark': self.remark or '',
            'has_attachment': bool(self.attachment),
            'attachment_name': self.attachment_name or '' if self.attachment else '',
        }

    def apply_mobile_value(self, payload):
        """Write one answer from what a client sent.

        Tolerant on purpose: a phone, a browser form and an import all shape
        values slightly differently, and the question's own type decides which
        column the value belongs in.
        """
        self.ensure_one()
        if not isinstance(payload, dict):
            payload = {'value': payload}
        qtype = self.question_type
        vals = {'remark': payload.get('remark') or False}

        if qtype == 'pass_fail':
            verdict = (payload.get('verdict') or payload.get('value') or '').lower()
            vals['verdict'] = verdict if verdict in ('pass', 'fail', 'na') else False
        elif qtype in BOOLEAN_TYPES:
            raw = payload.get('bool', payload.get('value'))
            truthy = str(raw).strip().lower() in ('1', 'true', 'yes', 'on')
            vals['value_bool'] = truthy
            # Mark it as touched, so an untouched No is not mistaken for an answer.
            vals['value_text'] = 'yes' if truthy else 'no'
        elif qtype in ATTACHMENT_TYPES:
            raw = payload.get('value') or payload.get('data') or ''
            if raw:
                data = raw.split('base64,')[-1]
                if len(data) > MAX_ATTACHMENT_B64:
                    raise UserError(_('The file for "%s" is larger than 20 MB.', self.question_text))
                try:
                    base64.b64decode(data, validate=True)
                    vals['attachment'] = data
                    default = '%s.%s' % (self.question_code or 'file', {
                        'photo': 'jpg', 'signature': 'png'}.get(qtype, 'bin'))
                    name = (payload.get('name') or '').replace('/', '_').replace('\\', '_').strip()
                    vals['attachment_name'] = name[:200] or default
                except Exception:  # noqa: BLE001 - drop a malformed upload
                    pass
        elif qtype == 'date':
            # to_mobile_value() hands dates back under 'date'; accept both so
            # an answer read from one inspection can be written to another.
            vals['value_date'] = payload.get('value') or payload.get('date') or False
        elif qtype == 'checklist_item':
            raw = payload.get('value') or []
            if isinstance(raw, (list, tuple)):
                vals['value_text'] = ', '.join(str(v).strip() for v in raw if str(v).strip())
            else:
                vals['value_text'] = str(raw or '').strip()   
        else:
            vals['value_text'] = payload.get('value')
        self.write(vals)
        return True
