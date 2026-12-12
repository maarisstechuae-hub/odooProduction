import base64
import binascii
import io
import re
import zipfile

from lxml import etree

from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError

# {{ customer }}, {{inspection date}}, {{ hook_condition }} ...
PLACEHOLDER = re.compile(r'\{\{\s*([^{}]+?)\s*\}\}')
# Typos that look like a placeholder but will never be filled: {{name}, {name}}
MALFORMED = re.compile(r'(?<!\{)\{\{[^{}]+\}(?!\})|(?<!\{)\{[^{}]+\}\}(?!\})')
WORD_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
MAX_DOCX_BYTES = 20 * 1024 * 1024

# What a report can print without anybody adding a checklist question.
SYSTEM_FIELDS = [
    ('job_number', 'Job Number (JobProof)'),
    ('legacy_number', 'Old System Job No.'),
    ('inspection_number', 'Inspection Number'),
    ('customer', 'Customer'),
    ('location', 'Location'),
    ('inspection_date', 'Date of Inspection'),
    ('timesheet_number', 'Time Sheet No.'),
    ('equipment', 'Equipment'),
    ('equipment_code', 'Equipment Code'),
    ('serial_number', 'Serial Number'),
    ('manufacturer', 'Manufacturer'),
    ('model', 'Model'),
    ('capacity', 'Capacity'),
    ('operator', 'Operator'),
    ('inspector', 'Inspector'),
    ('inspector_code', 'Inspector Code'),
    ('checklist_title', 'Checklist Title'),
    ('result', 'Result'),
    ('approved_by', 'Approved By'),
    ('approved_on', 'Approved On'),
    ('customer_signatory', 'Customer Signed By'),
    ('customer_signature', 'Customer Signature'),
    ('inspector_signature', 'Inspector Signature'),
]

# Spellings people put in their Word documents for the same detail.
ALIASES = {
    'job_number': ('job', 'job_no', 'job_number', 'jobproof_number', 'new_job_no', 'new_job_number', 'reference'),
    'legacy_number': ('legacy', 'legacy_number', 'old_job_no', 'old_job_number', 'legacy_job_number', 'job_order'),
    'inspection_number': ('inspection_no', 'inspection_number', 'task_number', 'report_no', 'report_number', 'certificate_no'),
    'customer': ('customer', 'customer_name', 'client', 'client_name', 'company'),
    'location': ('location', 'site', 'site_location'),
    'inspection_date': ('date', 'inspection_date', 'date_of_inspection', 'inspected_on'),
    'timesheet_number': ('timesheet', 'timesheet_no', 'timesheet_number', 'time_sheet_no', 'time_sheet_number'),
    'equipment': ('equipment', 'equipment_name', 'description', 'equipment_description'),
    'equipment_code': ('equipment_code', 'equipment_id', 'asset_code', 'asset_no', 'id_no'),
    'serial_number': ('serial', 'serial_no', 'serial_number', 'sn'),
    'manufacturer': ('manufacturer', 'make', 'brand'),
    'model': ('model', 'model_no', 'model_name'),
    'capacity': ('capacity', 'swl', 'safe_working_load', 'rated_capacity'),
    'operator': ('operator', 'operator_name'),
    'inspector': ('inspector', 'inspector_name', 'inspected_by'),
    'inspector_code': ('inspector_code', 'inspector_id'),
    'checklist_title': ('title', 'checklist', 'checklist_title', 'report_title'),
    'result': ('result', 'overall_result', 'verdict', 'status'),
    'approved_by': ('approved_by', 'verified_by'),
    'approved_on': ('approved_on', 'approval_date', 'verified_on'),
    'customer_signatory': ('customer_signatory', 'signed_by', 'customer_representative'),
    'customer_signature': ('customer_signature',),
    'inspector_signature': ('inspector_signature',),
}
ALIAS_TO_FIELD = {alias: field for field, names in ALIASES.items() for alias in names}


def normalise(key):
    """'Inspection Date' / 'inspection-date' / ' inspection_date ' -> 'inspection_date'."""
    return re.sub(r'[^a-z0-9]+', '_', (key or '').strip().lower()).strip('_')


def _paragraph_texts(content):
    archive = zipfile.ZipFile(io.BytesIO(content))
    parts = ['word/document.xml'] + sorted(
        n for n in archive.namelist() if re.match(r'word/(header|footer)\d*\.xml$', n))
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
    for part in parts:
        root = etree.fromstring(archive.read(part), parser)
        for paragraph in root.iter('{%s}p' % WORD_NS):
            yield ''.join(node.text or '' for node in paragraph.iter('{%s}t' % WORD_NS))


def find_malformed(content):
    """Brace typos such as {{name} that Word users easily make."""
    found = []
    for text in _paragraph_texts(content):
        found.extend(m.group(0) for m in MALFORMED.finditer(text) if m.group(0) not in found)
    return found


def extract_placeholders(content):
    """Placeholders in a .docx, in reading order, with how often each appears.

    Word splits text into runs wherever formatting, spell-check or editing
    history changes, so "{{customer}}" is often stored as "{{cus" + "tomer}}".
    Joining the text of each paragraph before searching is what finds them.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise ValidationError(_('This is not a Word .docx file.')) from exc
    names = archive.namelist()
    if 'word/document.xml' not in names:
        raise ValidationError(_('This is not a Word .docx file (no document body found).'))
    parts = ['word/document.xml'] + sorted(
        n for n in names if re.match(r'word/(header|footer)\d*\.xml$', n))
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
    found = {}
    for part in parts:
        root = etree.fromstring(archive.read(part), parser)
        for paragraph in root.iter('{%s}p' % WORD_NS):
            text = ''.join(node.text or '' for node in paragraph.iter('{%s}t' % WORD_NS))
            for match in PLACEHOLDER.finditer(text):
                key = match.group(1).strip()
                found[key] = found.get(key, 0) + 1
    return found


class JobproofDocumentTemplate(models.Model):
    """A Word checklist or report layout, and what fills each of its blanks."""

    _name = 'jobproof.document.template'
    _description = 'Checklist / Report Document Template'
    _inherit = ['mail.thread']
    _order = 'name'

    name = fields.Char(required=True, tracking=True)
    document_type = fields.Selection(
        [('checklist', 'Checklist'), ('report', 'Report / Certificate')],
        string='Document Type', default='report', required=True, tracking=True)
    checklist_template_id = fields.Many2one(
        'jobproof.checklist.template', string='Checklist', tracking=True,
        domain="[('task_id', '=', False)]",
        help='The checklist whose answers fill this document. Its question '
             'variables are what placeholders are matched against.')
    document = fields.Binary(string='Word Document (.docx)', attachment=True,
                             required=True)
    document_name = fields.Char(string='File Name')
    placeholder_ids = fields.One2many('jobproof.document.placeholder',
                                      'document_template_id', string='Placeholders')
    placeholder_count = fields.Integer(compute='_compute_counts', store=True)
    unmapped_count = fields.Integer(string='Unmapped', compute='_compute_counts',
                                    store=True)
    malformed_placeholders = fields.Char(
        string='Broken Placeholders', readonly=True,
        help='Text that looks like a placeholder but has a brace missing, so it '
             'will never be filled. Fix it in Word and upload the document again.')
    state = fields.Selection([('draft', 'Draft'), ('ready', 'Ready')],
                             default='draft', required=True, tracking=True)
    active = fields.Boolean(default=True)

    @api.depends('placeholder_ids.is_mapped')
    def _compute_counts(self):
        for template in self:
            template.placeholder_count = len(template.placeholder_ids)
            template.unmapped_count = len(
                template.placeholder_ids.filtered(lambda p: not p.is_mapped))

    @api.constrains('document', 'document_name')
    def _check_document(self):
        for template in self:
            if template.document_name and not template.document_name.lower().endswith('.docx'):
                raise ValidationError(_(
                    '"%s" is not a .docx file. Save the document from Word as '
                    '"Word Document (*.docx)" and upload that.', template.document_name))
            content = template._document_bytes()
            if len(content) > MAX_DOCX_BYTES:
                raise ValidationError(_('The document is larger than 20 MB.'))
            extract_placeholders(content)  # raises on anything that is not a .docx

    def _document_bytes(self):
        self.ensure_one()
        try:
            return base64.b64decode(self.with_context(bin_size=False).document or b'')
        except (binascii.Error, ValueError) as exc:
            raise ValidationError(_('The uploaded file could not be read.')) from exc

    @api.model_create_multi
    def create(self, vals_list):
        templates = super().create(vals_list)
        templates._sync_placeholders()
        return templates

    def write(self, vals):
        res = super().write(vals)
        if 'document' in vals or 'checklist_template_id' in vals:
            self._sync_placeholders()
            if 'document' in vals:
                self.filtered(lambda t: t.state == 'ready').write({'state': 'draft'})
        return res

    def _sync_placeholders(self):
        """Read the document again and bring the placeholder list in line.

        Mappings already made are kept for placeholders still in the
        document; new ones are matched automatically where the name allows.
        """
        for template in self:
            content = template._document_bytes()
            found = extract_placeholders(content)
            broken = ', '.join(find_malformed(content)) or False
            if template.malformed_placeholders != broken:
                template.malformed_placeholders = broken
            existing = {p.key: p for p in template.placeholder_ids}
            template.placeholder_ids.filtered(lambda p: p.key not in found).unlink()
            questions = template.checklist_template_id.section_ids.question_ids
            by_code = {normalise(q.code): q for q in questions}
            by_text = {normalise(q.name): q for q in questions}
            commands = []
            for sequence, (key, count) in enumerate(found.items(), start=1):
                line = existing.get(key)
                if line:
                    line.write({'occurrences': count, 'sequence': sequence})
                    if not line.is_mapped:
                        line.write(template._guess_mapping(key, by_code, by_text))
                    continue
                vals = {'key': key, 'occurrences': count, 'sequence': sequence}
                vals.update(template._guess_mapping(key, by_code, by_text))
                commands.append((0, 0, vals))
            if commands:
                template.write({'placeholder_ids': commands})
        return True

    def _guess_mapping(self, key, by_code, by_text):
        slug = normalise(key)
        if slug in by_code:
            return {'mapping_type': 'field', 'question_id': by_code[slug].id}
        if slug in ALIAS_TO_FIELD:
            return {'mapping_type': 'system', 'system_field': ALIAS_TO_FIELD[slug]}
        if slug in by_text:
            return {'mapping_type': 'field', 'question_id': by_text[slug].id}
        return {}

    # ------------------------------------------------------------------
    # Buttons
    # ------------------------------------------------------------------
    def action_detect(self):
        self._sync_placeholders()
        return True

    def action_create_missing_fields(self):
        """Add a checklist question for every placeholder nothing fills yet."""
        for template in self:
            checklist = template.checklist_template_id
            if not checklist:
                raise UserError(_('Pick the checklist these fields belong to first.'))
            if checklist.task_id or checklist.state == 'published':
                raise UserError(_(
                    'Checklist "%s" is published. Put it back to draft, create '
                    'the fields, then publish it again so the new questions get '
                    'a new revision.', checklist.name))
            missing = template.placeholder_ids.filtered(lambda p: not p.is_mapped)
            if not missing:
                continue
            section = checklist.section_ids.filtered(lambda s: s.name == _('Document Fields'))[:1]
            if not section:
                section = self.env['jobproof.checklist.section'].create({
                    'template_id': checklist.id,
                    'name': _('Document Fields'),
                    'sequence': 999,
                })
            used = set(checklist.section_ids.question_ids.mapped('code'))
            for placeholder in missing:
                code = normalise(placeholder.key) or 'field'
                base, n = code, 2
                while code in used:
                    code, n = '%s_%d' % (base, n), n + 1
                used.add(code)
                question = self.env['jobproof.checklist.question'].create({
                    'section_id': section.id,
                    'code': code,
                    'name': placeholder.label or placeholder.key,
                    'question_type': 'text',
                    'required': False,
                })
                placeholder.write({'mapping_type': 'field', 'question_id': question.id})
            template.message_post(body=_(
                '%s checklist field(s) created in "%s" for unmapped placeholders.',
                len(missing), checklist.name))
        return True

    def action_mark_ready(self):
        for template in self:
            unmapped = template.placeholder_ids.filtered(lambda p: not p.is_mapped)
            if unmapped:
                raise UserError(_(
                    'These placeholders are not mapped to anything yet: %s\n\n'
                    'Map each one to an inspection detail or a checklist field, '
                    'or use "Create Missing Fields".',
                    ', '.join('{{%s}}' % p.key for p in unmapped)))
            if not template.placeholder_ids:
                raise UserError(_('No {{placeholders}} were found in this document.'))
            template.state = 'ready'
        return True

    def action_draft(self):
        self.write({'state': 'draft'})
        return True

    def parse_layout_blocks(self):
        """Parse word/document.xml into ordered paragraph and table blocks for HTML rendering."""
        self.ensure_one()
        archive = zipfile.ZipFile(io.BytesIO(self._document_bytes()))
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
        root = etree.fromstring(archive.read('word/document.xml'), parser)
        body = root.find('{%s}body' % WORD_NS)
        if body is None:
            return []

        mapped = {}
        for line in self.placeholder_ids:
            if line.mapping_type == 'field' and line.question_id:
                mapped[line.key] = {
                    'type': 'field',
                    'code': line.question_id.code,
                    'qtype': line.question_id.question_type,
                }
            elif line.mapping_type == 'system' and line.system_field:
                mapped[line.key] = {
                    'type': 'system',
                    'field': line.system_field,
                }

        blocks = []
        for child in body:
            if child.tag == '{%s}p' % WORD_NS:
                text = ''.join(t.text or '' for t in child.iter('{%s}t' % WORD_NS)).strip()
                if text:
                    blocks.append({
                        'kind': 'paragraph',
                        'tokens': self._tokenize_text(text, mapped),
                    })
            elif child.tag == '{%s}tbl' % WORD_NS:
                rows = []
                for tr in child.iter('{%s}tr' % WORD_NS):
                    cells = []
                    row_code = None
                    for tc in tr.iter('{%s}tc' % WORD_NS):
                        tc_pr = tc.find('{%s}tcPr' % WORD_NS)
                        grid_span = 1
                        if tc_pr is not None:
                            gs = tc_pr.find('{%s}gridSpan' % WORD_NS)
                            if gs is not None:
                                try:
                                    grid_span = int(gs.get('{%s}val' % WORD_NS, 1))
                                except (TypeError, ValueError):
                                    grid_span = 1

                        cell_text = '\n'.join(
                            ''.join(t.text or '' for t in p.iter('{%s}t' % WORD_NS))
                            for p in tc.iter('{%s}p' % WORD_NS)
                        ).strip()
                        tokens = self._tokenize_text(cell_text, mapped)
                        for tok in tokens:
                            if tok.get('kind') == 'placeholder' and tok.get('type') == 'field':
                                row_code = tok.get('code')
                                break
                        cells.append({
                            'colspan': grid_span,
                            'tokens': tokens,
                        })
                    # Attach the row's question code to any {{default_remark}} token in the same row
                    if row_code:
                        for cell in cells:
                            for tok in cell['tokens']:
                                if tok.get('kind') == 'remark':
                                    tok['code'] = row_code
                    rows.append(cells)
                blocks.append({'kind': 'table', 'rows': rows})
        return blocks

    def _tokenize_text(self, text, mapped):
        """Split cell/paragraph text into static strings and interactive placeholder tokens."""
        tokens = []
        last = 0
        for match in PLACEHOLDER.finditer(text):
            if match.start() > last:
                tokens.append({'kind': 'text', 'value': text[last:match.start()]})
            key = match.group(1).strip()
            if key == 'default_remark':
                tokens.append({'kind': 'remark'})
            elif key in mapped:
                tokens.append({'kind': 'placeholder', 'key': key, **mapped[key]})
            else:
                tokens.append({'kind': 'text', 'value': match.group(0)})
            last = match.end()
        if last < len(text):
            tokens.append({'kind': 'text', 'value': text[last:]})
        return tokens


class JobproofDocumentPlaceholder(models.Model):
    """One {{blank}} in a Word template and what fills it."""

    _name = 'jobproof.document.placeholder'
    _description = 'Document Template Placeholder'
    _order = 'sequence, id'

    document_template_id = fields.Many2one('jobproof.document.template', required=True,
                                           ondelete='cascade', index=True)
    checklist_template_id = fields.Many2one(
        related='document_template_id.checklist_template_id')
    sequence = fields.Integer(default=10)
    key = fields.Char(string='Placeholder', required=True, readonly=True)
    label = fields.Char(compute='_compute_label', store=True, readonly=False,
                        help='Question text used if a checklist field is created for it.')
    occurrences = fields.Integer(string='Times Used', readonly=True)
    mapping_type = fields.Selection(
        [('system', 'Inspection Detail'), ('field', 'Checklist Field')],
        string='Filled From')
    system_field = fields.Selection(SYSTEM_FIELDS, string='Inspection Detail')
    question_id = fields.Many2one(
        'jobproof.checklist.question', string='Checklist Field', ondelete='set null',
        domain="[('template_id', '=', checklist_template_id)]")
    is_mapped = fields.Boolean(string='Mapped', compute='_compute_is_mapped', store=True)

    _sql_constraints = [
        ('key_unique', 'unique(document_template_id, key)',
         'This placeholder is already listed for the template.'),
    ]

    @api.depends('key')
    def _compute_label(self):
        for line in self:
            line.label = (line.key or '').replace('_', ' ').strip().capitalize()

    @api.depends('mapping_type', 'system_field', 'question_id')
    def _compute_is_mapped(self):
        for line in self:
            line.is_mapped = bool(
                (line.mapping_type == 'system' and line.system_field)
                or (line.mapping_type == 'field' and line.question_id))

    @api.onchange('mapping_type')
    def _onchange_mapping_type(self):
        for line in self:
            if line.mapping_type != 'system':
                line.system_field = False
            if line.mapping_type != 'field':
                line.question_id = False
