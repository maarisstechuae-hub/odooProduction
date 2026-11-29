import base64
import csv
import io
import logging

from odoo import api, fields, models, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# What each import understands. Headers are matched case-insensitively and
# with spaces or underscores, because a spreadsheet exported from an old
# system never has the column names a developer would have chosen.
LAYOUTS = {
    'customer': {
        'label': 'Customers',
        'required': ['name'],
        'columns': ['name', 'code', 'email', 'phone', 'street', 'city',
                    'country', 'vat'],
    },
    'equipment': {
        'label': 'Equipment',
        'required': ['name'],
        'columns': ['name', 'code', 'category', 'customer', 'customer_code',
                    'serial_number', 'manufacturer', 'model', 'capacity',
                    'location', 'year'],
    },
}


def _normalise(header):
    return (header or '').strip().lower().replace(' ', '_').replace('-', '_')


class JobproofImportWizard(models.TransientModel):
    """Load the customer and equipment masters from a spreadsheet.

    Both masters already exist in the old system. Retyping a thousand cranes
    is not a migration plan, so this reads a CSV, matches on the code where
    there is one, and reports exactly what it did rather than claiming success.
    """

    _name = 'jobproof.import.wizard'
    _description = 'Import Master Data'

    kind = fields.Selection(
        [('customer', 'Customers'), ('equipment', 'Equipment')],
        required=True, default='equipment')
    data_file = fields.Binary(string='CSV File', required=True, attachment=False)
    filename = fields.Char()
    delimiter = fields.Selection(
        [(',', 'Comma'), (';', 'Semicolon'), ('\t', 'Tab')],
        default=',', required=True)
    update_existing = fields.Boolean(
        string='Update records that already exist', default=True,
        help='Matched on the code column. Without a code, a row is always '
             'treated as new.')

    state = fields.Selection([('setup', 'Setup'), ('done', 'Done')],
                             default='setup')
    created_count = fields.Integer(readonly=True)
    updated_count = fields.Integer(readonly=True)
    skipped_count = fields.Integer(readonly=True)
    report = fields.Text(readonly=True)
    expected_columns = fields.Char(compute='_compute_expected_columns')

    @api.depends('kind')
    def _compute_expected_columns(self):
        for wizard in self:
            layout = LAYOUTS.get(wizard.kind or 'equipment')
            wizard.expected_columns = ', '.join(layout['columns'])

    def _read_rows(self):
        self.ensure_one()
        try:
            raw = base64.b64decode(self.data_file)
        except Exception as exc:  # noqa: BLE001
            raise UserError(_('That file could not be read: %s', exc)) from None
        for encoding in ('utf-8-sig', 'utf-8', 'latin-1'):
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise UserError(_('The file is not readable as text. Save it as CSV.'))

        reader = csv.DictReader(io.StringIO(text), delimiter=self.delimiter)
        if not reader.fieldnames:
            raise UserError(_('The file has no header row.'))
        headers = {_normalise(h): h for h in reader.fieldnames}

        layout = LAYOUTS[self.kind]
        missing = [c for c in layout['required'] if c not in headers]
        if missing:
            raise UserError(_(
                'The file is missing the required column(s): %s\n\n'
                'Expected any of: %s',
                ', '.join(missing), ', '.join(layout['columns'])))

        rows = []
        for raw_row in reader:
            row = {key: (raw_row.get(original) or '').strip()
                   for key, original in headers.items()}
            if any(row.values()):
                rows.append(row)
        return rows

    def action_import(self):
        self.ensure_one()
        rows = self._read_rows()
        if not rows:
            raise UserError(_('The file has a header but no data rows.'))
        handler = (self._import_customers if self.kind == 'customer'
                   else self._import_equipment)
        created, updated, skipped, notes = handler(rows)
        self.write({
            'state': 'done',
            'created_count': created,
            'updated_count': updated,
            'skipped_count': skipped,
            'report': '\n'.join(notes[:60]) or _('Nothing to report.'),
        })
        return {
            'type': 'ir.actions.act_window',
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'views': [(False, 'form')],
            'target': 'new',
        }

    def _import_customers(self, rows):
        Partner = self.env['res.partner']
        created = updated = skipped = 0
        notes = []
        Country = self.env['res.country']
        for index, row in enumerate(rows, start=2):
            name = row.get('name')
            if not name:
                skipped += 1
                notes.append(_('Row %s: no name, skipped.', index))
                continue
            vals = {
                'name': name,
                'jobproof_is_customer': True,
                'jobproof_account_code': row.get('code') or False,
                'email': row.get('email') or False,
                'phone': row.get('phone') or False,
                'street': row.get('street') or False,
                'city': row.get('city') or False,
                'vat': row.get('vat') or False,
                'company_type': 'company',
            }
            if row.get('country'):
                country = Country.search(
                    ['|', ('name', '=ilike', row['country']),
                     ('code', '=ilike', row['country'])], limit=1)
                vals['country_id'] = country.id or False

            existing = Partner.search(
                [('jobproof_account_code', '=', row['code'])], limit=1) \
                if row.get('code') else Partner.browse()
            if existing and self.update_existing:
                existing.write(vals)
                updated += 1
            elif existing:
                skipped += 1
                notes.append(_('Row %s: %s already exists, left alone.',
                               index, name))
            else:
                Partner.create(vals)
                created += 1
        return created, updated, skipped, notes

    def _import_equipment(self, rows):
        Equipment = self.env['jobproof.equipment']
        Category = self.env['jobproof.equipment.category']
        Partner = self.env['res.partner']
        created = updated = skipped = 0
        notes = []

        for index, row in enumerate(rows, start=2):
            name = row.get('name')
            if not name:
                skipped += 1
                notes.append(_('Row %s: no description, skipped.', index))
                continue

            category = Category.browse()
            if row.get('category'):
                category = Category.search(
                    [('name', '=ilike', row['category'])], limit=1)
                if not category:
                    # Creating it beats refusing the row: the category list is
                    # whatever the old system used, not a thing to curate first.
                    category = Category.create({'name': row['category']})
                    notes.append(_('Row %s: created category "%s".',
                                   index, row['category']))

            partner = Partner.browse()
            if row.get('customer_code'):
                partner = Partner.search(
                    [('jobproof_account_code', '=', row['customer_code'])], limit=1)
            if not partner and row.get('customer'):
                partner = Partner.search(
                    [('name', '=ilike', row['customer'])], limit=1)
                if not partner:
                    partner = Partner.create({
                        'name': row['customer'], 'company_type': 'company',
                        'jobproof_is_customer': True})
                    notes.append(_('Row %s: created customer "%s".',
                                   index, row['customer']))

            vals = {
                'name': name,
                'code': row.get('code') or False,
                'category_id': category.id or False,
                'partner_id': partner.id or False,
                'serial_number': row.get('serial_number') or False,
                'manufacturer': row.get('manufacturer') or False,
                'model_name': row.get('model') or False,
                'capacity': row.get('capacity') or False,
                'location': row.get('location') or False,
                'year_of_manufacture': row.get('year') or False,
            }

            existing = Equipment.search([('code', '=', row['code'])], limit=1) \
                if row.get('code') else Equipment.browse()
            if existing and self.update_existing:
                existing.write(vals)
                updated += 1
            elif existing:
                skipped += 1
                notes.append(_('Row %s: code %s already exists, left alone.',
                               index, row['code']))
            else:
                Equipment.create(vals)
                created += 1
        return created, updated, skipped, notes

    def action_view_result(self):
        self.ensure_one()
        model = ('res.partner' if self.kind == 'customer'
                 else 'jobproof.equipment')
        domain = ([('jobproof_is_customer', '=', True)]
                  if self.kind == 'customer' else [])
        return {
            'type': 'ir.actions.act_window',
            'name': LAYOUTS[self.kind]['label'],
            'res_model': model,
            'view_mode': 'list,form',
            'views': [(False, 'list'), (False, 'form')],
            'domain': domain,
        }
