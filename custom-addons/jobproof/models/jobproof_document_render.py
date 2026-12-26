"""Fill a Word template's {{placeholders}} and turn the result into a PDF.

Kept apart from the models: it only knows .docx files, values and
LibreOffice, so it can be read (and tested) without the rest of JobProof.
"""
import io
import logging
import os
import re
import subprocess
import shutil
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
        if part == 'word/document.xml':
            if self._fill_split_checkbox_cells(root):
                changed = True      
            if self._fill_char_box_cells(root):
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
        matches = [m for m in PLACEHOLDER.finditer(full) if self.value_for(m.group(1)) is not None]
        if not matches:
            return False
        for match in reversed(matches):
            value = self.value_for(match.group(1))
            text_value = '' if isinstance(value, DocxImage) else str(value).replace('\n', ' / ')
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
                if f'{{{{{code}}}}}' in row_text or re.search(
                   r'\{\{\s*%s(?:_split_\d+|_box)\s*\}\}' % re.escape(code), row_text):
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

    def _fill_split_checkbox_cells(self, root):
        """Unmerge a <w:tc> that already spans `cols` columns (e.g. merged OK+REPAIR)
        into `cols` real sibling <w:tc> cells without shifting any other row."""
        changed = False
        w_ns = '{%s}' % W
        for tbl in list(root.iter(f'{w_ns}tbl')):
            rows = list(tbl.findall(f'{w_ns}tr'))
            if not rows:
                continue

            # Read existing grid column widths so the new unmerged cells match the header
            tblGrid = tbl.find(f'{w_ns}tblGrid')
            grid_widths = []
            if tblGrid is not None:
                for gc in tblGrid.findall(f'{w_ns}gridCol'):
                    w_val = gc.get(f'{w_ns}w')
                    grid_widths.append(int(w_val) if (w_val or '').isdigit() else 1200)

            for tr in rows:
                col_idx = 0
                for tc in list(tr.findall(f'{w_ns}tc')):
                    tcPr = tc.find(f'{w_ns}tcPr')
                    gs_el = tcPr.find(f'{w_ns}gridSpan') if tcPr is not None else None
                    span = int(gs_el.get(f'{w_ns}val')) if (gs_el is not None and (gs_el.get(f'{w_ns}val') or '').isdigit()) else 1

                    cell_text = _text(tc)
                    matched_val = None
                    for match in PLACEHOLDER.finditer(cell_text):
                        val = self.value_for(match.group(1))
                        if isinstance(val, dict) and val.get('__split_checkboxes__'):
                            matched_val = val
                            break

                    if matched_val:
                        items = matched_val.get('items', [])
                        cols = max(int(matched_val.get('cols', 2)), 1)

                        # Use the exact widths of the existing header columns under this span
                        if col_idx + cols <= len(grid_widths):
                            col_widths = grid_widths[col_idx:col_idx + cols]
                        else:
                            tcW = tcPr.find(f'{w_ns}tcW') if tcPr is not None else None
                            total_w = int(tcW.get(f'{w_ns}w')) if (tcW is not None and (tcW.get(f'{w_ns}w') or '').isdigit()) else 2400
                            col_widths = [max(total_w // cols, 400)] * cols

                        self._split_tc_into_siblings(tr, tc, items, cols, col_widths)
                        changed = True
                        col_idx += max(span, cols)
                        continue

                    col_idx += span

        return changed

    def _split_tc_into_siblings(self, tr, tc, items, cols=2, col_widths=None):
        """Replace one merged <w:tc> with `cols` real sibling <w:tc> cells."""
        w_ns = '{%s}' % W
        tcPr = tc.find(f'{w_ns}tcPr')
        if not col_widths:
            tcW = tcPr.find(f'{w_ns}tcW') if tcPr is not None else None
            total_w = int(tcW.get(f'{w_ns}w')) if (tcW is not None and (tcW.get(f'{w_ns}w') or '').isdigit()) else 2400
            col_widths = [max(total_w // cols, 400)] * cols

        insert_pos = list(tr).index(tc)
        tr.remove(tc)

        for col_i in range(cols):
            new_tc = etree.Element(f'{w_ns}tc')
            if tcPr is not None:
                new_tcPr = etree.fromstring(etree.tostring(tcPr))
            else:
                new_tcPr = etree.Element(f'{w_ns}tcPr')

            # Remove gridSpan so each cell occupies exactly 1 column under OK / REPAIR
            old_gs = new_tcPr.find(f'{w_ns}gridSpan')
            if old_gs is not None:
                new_tcPr.remove(old_gs)

            # Match exact width of the column above it
            new_tcW = new_tcPr.find(f'{w_ns}tcW')
            if new_tcW is None:
                new_tcW = etree.SubElement(new_tcPr, f'{w_ns}tcW')
            new_tcW.set(f'{w_ns}w', str(col_widths[col_i]))
            new_tcW.set(f'{w_ns}type', 'dxa')

            new_tc.append(new_tcPr)

            col_items = [items[idx] for idx in range(col_i, len(items), cols)]
            if not col_items:
                etree.SubElement(new_tc, f'{w_ns}p')
            else:
                for label, checked in col_items:
                    p = etree.SubElement(new_tc, f'{w_ns}p')
                    box = '\u2611 ' if checked else '\u2610 '

                    r_box = etree.SubElement(p, f'{w_ns}r')
                    rPr = etree.SubElement(r_box, f'{w_ns}rPr')
                    rFonts = etree.SubElement(rPr, f'{w_ns}rFonts')
                    rFonts.set(f'{w_ns}ascii', 'DejaVu Sans')
                    rFonts.set(f'{w_ns}hAnsi', 'DejaVu Sans')
                    t_box = etree.SubElement(r_box, f'{w_ns}t')
                    t_box.set(XML_SPACE, 'preserve')
                    t_box.text = box

                    r_lbl = etree.SubElement(p, f'{w_ns}r')
                    t_lbl = etree.SubElement(r_lbl, f'{w_ns}t')
                    t_lbl.text = label

            tr.insert(insert_pos + col_i, new_tc)

    def _render_split_checkboxes_in_cell(self, tc, items, cols=2):
        """Replace cell content with a nested `cols`-column table of checkboxes."""
        w_ns = '{%s}' % W
        tcPr = tc.find(f'{w_ns}tcPr')
        tcW = tcPr.find(f'{w_ns}tcW') if tcPr is not None else None
        total_w = int(tcW.get(f'{w_ns}w')) if (tcW is not None and (tcW.get(f'{w_ns}w') or '').isdigit()) else 3000
        col_w = max(total_w // max(cols, 1), 600)

        # Keep tcPr, remove existing cell content
        for child in list(tc):
            if child.tag != f'{w_ns}tcPr':
                tc.remove(child)

        # Remove inner cell margins so nested borders align flush
        if tcPr is None:
            tcPr = etree.SubElement(tc, f'{w_ns}tcPr')
        tcMar = tcPr.find(f'{w_ns}tcMar')
        if tcMar is not None:
            tcPr.remove(tcMar)
        tcMar = etree.SubElement(tcPr, f'{w_ns}tcMar')
        for side in ('top', 'left', 'bottom', 'right'):
            m = etree.SubElement(tcMar, f'{w_ns}{side}')
            m.set(f'{w_ns}w', '0')
            m.set(f'{w_ns}type', 'dxa')

        # Build nested table
        tbl = etree.SubElement(tc, f'{w_ns}tbl')
        tblPr = etree.SubElement(tbl, f'{w_ns}tblPr')
        tblW = etree.SubElement(tblPr, f'{w_ns}tblW')
        tblW.set(f'{w_ns}w', str(total_w))
        tblW.set(f'{w_ns}type', 'dxa')

        tblBorders = etree.SubElement(tblPr, f'{w_ns}tblBorders')
        for bname in ('top', 'left', 'bottom', 'right', 'insideH'):
            b = etree.SubElement(tblBorders, f'{w_ns}{bname}')
            b.set(f'{w_ns}val', 'none')
        insideV = etree.SubElement(tblBorders, f'{w_ns}insideV')
        insideV.set(f'{w_ns}val', 'single')
        insideV.set(f'{w_ns}sz', '4')
        insideV.set(f'{w_ns}color', 'D0D5DD')

        tblGrid = etree.SubElement(tbl, f'{w_ns}tblGrid')
        for _ in range(cols):
            gc = etree.SubElement(tblGrid, f'{w_ns}gridCol')
            gc.set(f'{w_ns}w', str(col_w))

        for i in range(0, len(items), cols):
            tr = etree.SubElement(tbl, f'{w_ns}tr')
            chunk = items[i:i + cols]
            for j in range(cols):
                sub_tc = etree.SubElement(tr, f'{w_ns}tc')
                sub_tcPr = etree.SubElement(sub_tc, f'{w_ns}tcPr')
                sub_w = etree.SubElement(sub_tcPr, f'{w_ns}tcW')
                sub_w.set(f'{w_ns}w', str(col_w))
                sub_w.set(f'{w_ns}type', 'dxa')

                p = etree.SubElement(sub_tc, f'{w_ns}p')
                if j < len(chunk):
                    label, checked = chunk[j]
                    box = '\u2611 ' if checked else '\u2610 '

                    r_box = etree.SubElement(p, f'{w_ns}r')
                    rPr = etree.SubElement(r_box, f'{w_ns}rPr')
                    rFonts = etree.SubElement(rPr, f'{w_ns}rFonts')
                    rFonts.set(f'{w_ns}ascii', 'DejaVu Sans')
                    rFonts.set(f'{w_ns}hAnsi', 'DejaVu Sans')
                    t_box = etree.SubElement(r_box, f'{w_ns}t')
                    t_box.set(XML_SPACE, 'preserve')
                    t_box.text = box

                    r_lbl = etree.SubElement(p, f'{w_ns}r')
                    t_lbl = etree.SubElement(r_lbl, f'{w_ns}t')
                    t_lbl.text = label

        # Word requires a trailing paragraph after a nested table inside <w:tc>
        trailing_p = etree.SubElement(tc, f'{w_ns}p')
        pPr = etree.SubElement(trailing_p, f'{w_ns}pPr')
        spacing = etree.SubElement(pPr, f'{w_ns}spacing')
        spacing.set(f'{w_ns}before', '0')
        spacing.set(f'{w_ns}after', '0')
        spacing.set(f'{w_ns}line', '20')
        spacing.set(f'{w_ns}lineRule', 'exact')    
    
    def _fill_char_box_cells(self, root):
     """Find paragraphs containing a *_box placeholder and replace them
     with a row of single-character bordered boxes (e.g. [1][3][5][6][7])."""
     changed = False
     w_ns = '{%s}' % W
     for p in list(root.iter(f'{w_ns}p')):
         p_text = _text(p)
         matched_val = None
         for match in PLACEHOLDER.finditer(p_text):
             val = self.value_for(match.group(1))
             if isinstance(val, dict) and val.get('__char_boxes__'):
                 matched_val = val
                 break
         if matched_val:
             self._replace_paragraph_with_char_boxes(p, matched_val.get('chars', []))
             changed = True
     return changed

    def _replace_paragraph_with_char_boxes(self, p, chars, box_size_dxa=380):
     """Replace paragraph `p` with a 1-row inline table where each character
     sits centered inside its own bordered square box."""
     w_ns = '{%s}' % W
     parent = p.getparent()
     if parent is None:
         return

     if not chars:
         for t in p.iter(f'{w_ns}t'):
             t.text = ''
         return

     tbl = etree.Element(f'{w_ns}tbl')
     tblPr = etree.SubElement(tbl, f'{w_ns}tblPr')

     # Auto width based on number of boxes
     tblW = etree.SubElement(tblPr, f'{w_ns}tblW')
     tblW.set(f'{w_ns}w', str(box_size_dxa * len(chars)))
     tblW.set(f'{w_ns}type', 'dxa')

     # Crisp dark border around every box
     tblBorders = etree.SubElement(tblPr, f'{w_ns}tblBorders')
     for bname in ('top', 'left', 'bottom', 'right', 'insideV'):
         b = etree.SubElement(tblBorders, f'{w_ns}{bname}')
         b.set(f'{w_ns}val', 'single')
         b.set(f'{w_ns}sz', '6')      # 0.75pt border
         b.set(f'{w_ns}space', '0')
         b.set(f'{w_ns}color', '000000')
     insideH = etree.SubElement(tblBorders, f'{w_ns}insideH')
     insideH.set(f'{w_ns}val', 'none')

     # Zero cell padding so numbers center tightly
     tblCellMar = etree.SubElement(tblPr, f'{w_ns}tblCellMar')
     for side in ('top', 'left', 'bottom', 'right'):
         m = etree.SubElement(tblCellMar, f'{w_ns}{side}')
         m.set(f'{w_ns}w', '40' if side in ('top', 'bottom') else '0')
         m.set(f'{w_ns}type', 'dxa')

     tblGrid = etree.SubElement(tbl, f'{w_ns}tblGrid')
     for _ in chars:
         gc = etree.SubElement(tblGrid, f'{w_ns}gridCol')
         gc.set(f'{w_ns}w', str(box_size_dxa))

     tr = etree.SubElement(tbl, f'{w_ns}tr')
     for ch in chars:
         tc = etree.SubElement(tr, f'{w_ns}tc')
         tcPr = etree.SubElement(tc, f'{w_ns}tcPr')
         tcW = etree.SubElement(tcPr, f'{w_ns}tcW')
         tcW.set(f'{w_ns}w', str(box_size_dxa))
         tcW.set(f'{w_ns}type', 'dxa')
         vAlign = etree.SubElement(tcPr, f'{w_ns}vAlign')
         vAlign.set(f'{w_ns}val', 'center')

         box_p = etree.SubElement(tc, f'{w_ns}p')
         pPr = etree.SubElement(box_p, f'{w_ns}pPr')
         jc = etree.SubElement(pPr, f'{w_ns}jc')
         jc.set(f'{w_ns}val', 'center')
         spacing = etree.SubElement(pPr, f'{w_ns}spacing')
         spacing.set(f'{w_ns}before', '0')
         spacing.set(f'{w_ns}after', '0')

         r = etree.SubElement(box_p, f'{w_ns}r')
         rPr = etree.SubElement(r, f'{w_ns}rPr')
         etree.SubElement(rPr, f'{w_ns}b')  # Bold digit/letter
         t = etree.SubElement(r, f'{w_ns}t')
         t.text = ch

     insert_pos = list(parent).index(p)
     parent.insert(insert_pos, tbl)
     parent.remove(p)

     # Word requires a trailing paragraph after a table inside a <w:tc>
     if parent.tag == f'{w_ns}tc':
         trailing_p = etree.Element(f'{w_ns}p')
         pPr = etree.SubElement(trailing_p, f'{w_ns}pPr')
         spacing = etree.SubElement(pPr, f'{w_ns}spacing')
         spacing.set(f'{w_ns}before', '0')
         spacing.set(f'{w_ns}after', '0')
         spacing.set(f'{w_ns}line', '20')
         spacing.set(f'{w_ns}lineRule', 'exact')
         parent.insert(insert_pos + 1, trailing_p)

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
        soffice = shutil.which('soffice') or (
          r'C:\Program Files\LibreOffice\program\soffice.exe'
          if os.path.exists(r'C:\Program Files\LibreOffice\program\soffice.exe')
          else 'soffice')    
        command = [
            soffice, '--headless', '--norestore', '--nologo', '--nodefault',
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

