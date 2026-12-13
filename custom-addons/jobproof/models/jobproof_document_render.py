"""Fill a Word template's {{placeholders}} and turn the result into a PDF.

Kept apart from the models: it only knows .docx files, values and
LibreOffice, so it can be read (and tested) without the rest of JobProof.
"""
import io
import logging
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path

try:
    import resource  # POSIX only
except ImportError:  # Windows
    resource = None

from lxml import etree
from PIL import Image

_logger = logging.getLogger(__name__)

PLACEHOLDER = re.compile(r'\{\{\s*([^{}]+?)\s*\}\}')
W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
REL = 'http://schemas.openxmlformats.org/package/2006/relationships'
CT = 'http://schemas.openxmlformats.org/package/2006/content-types'
XML_SPACE = '{http://www.w3.org/XML/1998/namespace}space'
EMU_PER_CM = 360000
IMAGE_WIDTH_CM = 4.5
IMAGE_MAX_HEIGHT_CM = 2.6


class DocxImage:
    """An image to place where a placeholder was (a signature, a photo)."""

    def __init__(self, content):
        self.content = content


# How a form labels each signature box. The inspector's is often called the
# engineer's or examiner's; anything naming the customer or client is theirs.
SIGNATURE_LABELS = {
    'inspector': re.compile(
        r'(inspector|inspection\s+engineer|engineer|examiner|surveyor|inspected\s+by|technician)'
        r'.{0,40}signature|signature.{0,25}(inspector|engineer|examiner)', re.I),
    'customer': re.compile(
        r'(customer|client|owner|representative).{0,40}signature'
        r'|signature.{0,25}(customer|client)', re.I),
}


class SignatureBlock:
    """A signature placed by its label, for templates without a placeholder.

    `role` picks the label to look for; `fallback_title` (when set) adds a
    titled block at the end of the document if no such label exists.
    """

    def __init__(self, role, image, name='', fallback_title=None):
        self.role = role
        self.image = image
        self.name = name
        self.fallback_title = fallback_title


def _text(element):
    return ''.join(t.text or '' for t in element.iter('{%s}t' % W))


def _has_drawing(element):
    return element.find('.//{%s}drawing' % W) is not None


def _paragraph(runs=(), bold=False, size=None):
    """A new w:p holding `runs` (text strings or ready w:r elements)."""
    p = etree.Element('{%s}p' % W)
    for run in runs:
        if isinstance(run, str):
            r = etree.SubElement(p, '{%s}r' % W)
            if bold or size:
                rpr = etree.SubElement(r, '{%s}rPr' % W)
                if bold:
                    etree.SubElement(rpr, '{%s}b' % W)
                if size:
                    etree.SubElement(rpr, '{%s}sz' % W).set('{%s}val' % W, str(size))
            t = etree.SubElement(r, '{%s}t' % W)
            t.text = run
            t.set(XML_SPACE, 'preserve')
        else:
            p.append(run)
    return p


def _drawing_run(rel_id, number, width_emu, height_emu):
    xml = (
        '<w:r xmlns:w="%(w)s"><w:drawing>'
        '<wp:inline xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" distT="0" distB="0" distL="0" distR="0">'
        '<wp:extent cx="%(cx)d" cy="%(cy)d"/><wp:docPr id="%(n)d" name="JobProof %(n)d"/>'
        '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        '<pic:nvPicPr><pic:cNvPr id="%(n)d" name="jobproof%(n)d.png"/><pic:cNvPicPr/></pic:nvPicPr>'
        '<pic:blipFill><a:blip xmlns:r="%(r)s" r:embed="%(rid)s"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="%(cx)d" cy="%(cy)d"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
        '</pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r>'
    ) % {'w': W, 'r': R, 'rid': rel_id, 'n': number, 'cx': width_emu, 'cy': height_emu}
    return etree.fromstring(xml)


class _Filler:
    def __init__(self, archive, values, remarks_by_code=None):
        self.archive = archive
        self.values = {self.norm(k): v for k, v in values.items()}
        self.remarks_by_code = remarks_by_code or {}
        self.media = {}            # zip path -> bytes
        self.rels = {}             # part rels path -> [(rid, target)]
        self.counter = 0

    @staticmethod
    def norm(key):
        return (key or '').strip()

    def value_for(self, key):
        return self.values.get(self.norm(key))

    def add_image(self, part, image):
        """Register a PNG for `part` and return its relationship id and size."""
        self.counter += 1
        try:
            picture = Image.open(io.BytesIO(image.content))
            picture.load()
        except Exception:  # noqa: BLE001 - an unreadable image is left out
            return None
        buffer = io.BytesIO()
        picture.convert('RGBA').save(buffer, 'PNG')
        name = 'media/jobproof_%d.png' % self.counter
        self.media['word/' + name] = buffer.getvalue()
        rels_path = 'word/_rels/%s.rels' % os.path.basename(part)
        rel_id = 'rIdJobProof%d' % self.counter
        self.rels.setdefault(rels_path, []).append((rel_id, name))
        width = IMAGE_WIDTH_CM * EMU_PER_CM
        height = width * picture.height / max(picture.width, 1)
        if height > IMAGE_MAX_HEIGHT_CM * EMU_PER_CM:
            height = IMAGE_MAX_HEIGHT_CM * EMU_PER_CM
            width = height * picture.width / max(picture.height, 1)
        return rel_id, int(width), int(height)

    def fill_part(self, part, xml, signatures=()):
        root = etree.fromstring(xml)
        changed = False
        if self.remarks_by_code and part == 'word/document.xml':
            if self._fill_table_row_remarks(root):
                changed = True
        for paragraph in root.iter('{%s}p' % W):
            if self.fill_paragraph(part, paragraph):
                changed = True
        for block in signatures:
            if self.place_signature(part, root, block):
                changed = True
        if not changed:
            return xml
        return etree.tostring(root, xml_declaration=True, encoding='UTF-8', standalone=True)

    def _image_paragraph(self, part, block):
        image = self.add_image(part, block.image)
        if not image:
            return None
        rel_id, width, height = image
        return _paragraph([_drawing_run(rel_id, 9000 + self.counter, width, height)])

    def place_signature(self, part, root, block):
        """Put `block` under its label: "Inspection engineer's signature:".

        The image goes into the first empty paragraph after the label in the
        same table cell (the space left for signing), else straight after the
        label. Nothing is added when a picture already sits there - the
        inspector signed a signature question placed under it.
        """
        pattern = SIGNATURE_LABELS.get(block.role)
        body = root.find('{%s}body' % W)
        if pattern is None or body is None:
            return False
        labels = [p for p in body.iter('{%s}p' % W) if pattern.search(_text(p))]
        if labels:
            label = labels[-1]
            container = label.getparent()
            siblings = [p for p in container if p.tag == '{%s}p' % W]
            after = siblings[siblings.index(label) + 1:]
            if _has_drawing(label) or any(_has_drawing(p) for p in after[:3]):
                return False
            picture = self._image_paragraph(part, block)
            if picture is None:
                return False
            # Keep the label's alignment for what goes under it.
            ppr = label.find('{%s}pPr' % W)
            if ppr is not None:
                picture.insert(0, etree.fromstring(etree.tostring(ppr)))
            blank = next((p for p in after if not _text(p).strip()), None)
            if blank is not None and container.tag == '{%s}tc' % W:
                blank.addprevious(picture)
                container.remove(blank)
            else:
                label.addnext(picture)
            if block.name:
                picture.addnext(_paragraph([block.name], size=18))
            return True
        if not block.fallback_title:
            return False
        # No signature box on the form: close it with one.
        picture = self._image_paragraph(part, block)
        if picture is None:
            return False
        section = body.find('{%s}sectPr' % W)
        new = [_paragraph([block.fallback_title + ':'], bold=True), picture]
        if block.name:
            new.append(_paragraph([block.name], size=18))
        for paragraph in new:
            if section is not None:
                section.addprevious(paragraph)
            else:
                body.append(paragraph)
        return True

    def fill_paragraph(self, part, paragraph):
        """Replace placeholders even when Word split them across runs.

        Word stores "{{customer}}" as "{{" + "customer" + "}}" whenever
        formatting, spelling or editing history changes inside it. The text of
        the runs is read as one string, and the replacement goes into the run
        where the placeholder starts, so its formatting is kept.
        """
        nodes = [n for n in paragraph.iter('{%s}t' % W)]
        if not nodes:
            return False
        full = ''.join(n.text or '' for n in nodes)
        matches = list(PLACEHOLDER.finditer(full))
        if not matches:
            return False
        for match in reversed(matches):
            value = self.value_for(match.group(1))
            if value is None:
                text_value = ''
            elif isinstance(value, DocxImage):
                text_value = ''
            else:
                text_value = str(value).replace('\n', ' / ')
            texts = [n.text or '' for n in nodes]
            starts, position = [], 0
            for text in texts:
                starts.append(position)
                position += len(text)

            def locate(offset, is_end=False):
                for index in range(len(texts)):
                    lo, hi = starts[index], starts[index] + len(texts[index])
                    if lo <= offset < hi or (is_end and lo < offset <= hi):
                        return index, offset - lo
                return len(texts) - 1, len(texts[-1])

            first, first_off = locate(match.start())
            last, last_off = locate(match.end(), is_end=True)
            if first == last:
                nodes[first].text = texts[first][:first_off] + text_value + texts[first][last_off:]
            else:
                nodes[first].text = texts[first][:first_off] + text_value
                for index in range(first + 1, last):
                    nodes[index].text = ''
                nodes[last].text = texts[last][last_off:]
            for index in range(first, last + 1):
                nodes[index].set(XML_SPACE, 'preserve')
            if isinstance(value, DocxImage):
                image = self.add_image(part, value)
                run = nodes[first].getparent()
                if image and run is not None and run.getparent() is not None:
                    rel_id, width, height = image
                    run.addnext(_drawing_run(rel_id, 9000 + self.counter, width, height))
        return True
    
    def _fill_table_row_remarks(self, root):
        """Replace {{default_remark}} per row with the matching question's remark."""
        changed = False
        t_tag = '{%s}t' % W

        for row in root.iter('{%s}tr' % W):
            # Gather all text in this row to identify which question code is present
            row_text = ''.join(t.text or '' for t in row.iter(t_tag))

            if '{{default_remark}}' not in row_text:
                continue

            # Identify which question code placeholder sits in this row
            matched_code = None
            for code in self.remarks_by_code:
                if f'{{{{{code}}}}}' in row_text:
                    matched_code = code
                    break

            # If matched, fetch the remark; otherwise clear the tag
            remark_val = str(self.remarks_by_code.get(matched_code) or '') if matched_code else ''

            # Direct replacement in any <w:t> element containing {{default_remark}}
            for t in row.iter(t_tag):
                if t.text and '{{default_remark}}' in t.text:
                    t.text = t.text.replace('{{default_remark}}', remark_val)
                    changed = True

            # Fallback if Word split {{default_remark}} across multiple XML runs inside a cell
            row_check = ''.join(t.text or '' for t in row.iter(t_tag))
            if '{{default_remark}}' in row_check:
                for cell in row.iter('{%s}tc' % W):
                    cell_text = ''.join(t.text or '' for t in cell.iter(t_tag))
                    if '{{default_remark}}' in cell_text:
                        nodes = list(cell.iter(t_tag))
                        if nodes:
                            nodes[0].text = cell_text.replace('{{default_remark}}', remark_val)
                            for extra_node in nodes[1:]:
                                extra_node.text = ''
                            changed = True

        return changed


def fill_docx(content, values, signatures=(), remarks_by_code=None):
    """Return the .docx `content` with every known {{placeholder}} filled in.

    `values` maps a placeholder name to text, or to a DocxImage. Placeholders
    with no value are left as they are, so a gap is visible rather than silent.
    `signatures` (SignatureBlock) are placed by their label in the body.
    """
    source = zipfile.ZipFile(io.BytesIO(content))
    filler = _Filler(source, values,remarks_by_code=remarks_by_code)
    parts = {}
    for name in source.namelist():
        data = source.read(name)
        if name == 'word/document.xml':
            data = filler.fill_part(name, data, signatures)
        elif re.match(r'word/(header\d*|footer\d*|footnotes|endnotes)\.xml$', name):
            data = filler.fill_part(name, data)
        parts[name] = data

    for rels_path, entries in filler.rels.items():
        if rels_path in parts:
            rels = etree.fromstring(parts[rels_path])
        else:
            rels = etree.Element('{%s}Relationships' % REL, nsmap={None: REL})
        for rel_id, target in entries:
            etree.SubElement(rels, '{%s}Relationship' % REL, Id=rel_id, Target=target,
                             Type='http://schemas.openxmlformats.org/officeDocument/2006/relationships/image')
        parts[rels_path] = etree.tostring(rels, xml_declaration=True, encoding='UTF-8', standalone=True)
    if filler.media:
        types = etree.fromstring(parts['[Content_Types].xml'])
        if not any(d.get('Extension', '').lower() == 'png' for d in types.findall('{%s}Default' % CT)):
            etree.SubElement(types, '{%s}Default' % CT, Extension='png', ContentType='image/png')
        parts['[Content_Types].xml'] = etree.tostring(types, xml_declaration=True, encoding='UTF-8', standalone=True)
        parts.update(filler.media)

    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as target:
        for name, data in parts.items():
            target.writestr(name, data)
    return output.getvalue()


def _lift_memory_limit():
    # Odoo caps a worker's address space; LibreOffice reserves more than that
    # without using it, and would crash under the cap, like wkhtmltopdf did.
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    resource.setrlimit(resource.RLIMIT_AS, (hard, hard))


def docx_to_pdf(content, timeout=120):
    """Convert a .docx to PDF with headless LibreOffice; raises on failure."""
    with tempfile.TemporaryDirectory(prefix='jobproof_doc_') as folder:
        source = os.path.join(folder, 'report.docx')
        with open(source, 'wb') as handle:
            handle.write(content)
        command = [
            'soffice', '--headless', '--norestore', '--nologo', '--nodefault',
            '-env:UserInstallation=%s' % Path(folder, 'profile').as_uri(),
            '--convert-to', 'pdf', '--outdir', folder, source,
        ]
        # preexec_fn is POSIX-only; Windows has no address-space cap to lift.
        result = subprocess.run(
            command, capture_output=True, timeout=timeout,
            preexec_fn=_lift_memory_limit if resource else None,
            env=dict(os.environ, HOME=folder))
        target = os.path.join(folder, 'report.pdf')
        if not os.path.exists(target):
            _logger.error('LibreOffice conversion failed: %s %s', result.stdout, result.stderr)
            raise RuntimeError('The Word report could not be converted to PDF.')
        with open(target, 'rb') as handle:
            return handle.read()

