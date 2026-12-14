"""Build an anonymised, real-layout fixture from a real Amazon / Flipkart label PDF.

    python -I tests/fixtures/build_real_layout.py SOURCE.pdf OUT.pdf [--seed N]

Keeps the page sizes and the positions of every text span, image and drawing, and the
barcode symbology and placement, but nothing personal:

* Every text span is redacted (PyMuPDF redaction) and re-inserted at the same origin and
  size. Each word is kept only if it is generic invoice vocabulary (KEEP) or a PS5
  variant keyword the parser needs; every other word is replaced by random characters of
  the same class and length (digits stay digits, upper stays upper), with prefixes the
  parser keys on kept (ASIN `B0`, Flipkart order `OD`). The same word always maps to the
  same fake word, so e.g. an order id matches between label and invoice. Numbers of one
  or two digits (qty, serial no., tax rate) are kept; dates are scrambled whole.
* Every image is replaced by a generated one of the same pixel size: barcodes / QR /
  DataMatrix are regenerated at the same spot with fake contents (Code128 carries the
  fake AWB), everything else (logos, signatures) becomes a grey placeholder. The Amazon
  label raster also gets a fake address.
* Metadata, XMP, annotations, links and embedded files are removed and the file is
  rewritten from scratch (garbage=4, clean) so no incremental history survives.

Then it verifies the result against the source, in memory, printing no source values:
no source word (other than KEEP vocabulary), digit run or barcode payload appears in the
fixture's text, barcodes or raw streams; and convert() finds the same structure (records,
items, qtys, COD flags, variants). It exits non-zero if any check fails.
"""
import argparse, io, math, random, re, sys
from pathlib import Path

import fitz
import zxingcpp
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'app'))
import labels  # noqa: E402

# Generic words kept as-is: invoice / label vocabulary the parser and layout rely on.
KEEP = set('''
Tax Invoice Bill of Supply Cash Memo Original for Recipient Order Number Date Invoice
Details Sold By Billing Address Shipping Ship To Place State UT Code Sl No Description
Unit Price Qty QTY Net Amount Rate Type Total TOTAL Words Signatory Authorized For
IGST CGST SGST INR Charges and the in only Whether is payable under reverse charge
AWB COD PREPAID SKU ID Product Title Gross Discount Taxable Value Grand Handling
Fee Courier Name Not Return HSN Item Ordered Through Std Deliver Pay of on
'''.split())
VARIANT = {'PS5', 'SLIM', 'HEX', 'DISC', 'STAND', 'PRO', 'DIGITAL', 'DPURPLE', *labels.COL}
WORD = re.compile(r'[A-Za-z0-9]+')
DATE = re.compile(r'\b\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4}\b')


class Faker:
    def __init__(self, seed, avoid):
        self.rng = random.Random(seed)
        self.memo = {}
        self.avoid = avoid  # never emit a word that exists in the source

    def _scramble(self, s):
        while True:
            out = ''.join(self.rng.choice('0123456789') if c.isdigit()
                          else self.rng.choice('ABCDEFGHIJKLMNOPQRSTUVWXYZ') if c.isupper()
                          else self.rng.choice('abcdefghijklmnopqrstuvwxyz') for c in s)
            if out not in self.avoid and (len(s) < 2 or out != s):
                return out

    def word(self, w):
        if w in KEEP or w in VARIANT:
            return w
        if w.isdigit() and len(w) <= 2:
            return w  # qty, serial numbers, tax rates
        if w not in self.memo:
            m = re.match(r'^(B0|OD)(?=\d|[A-Z0-9]{8}$)', w)
            p = m.group(1) if m else ''
            self.memo[w] = p + self._scramble(w[len(p):])
        return self.memo[w]

    def text(self, s):
        # dates are made of short numbers that word() would keep: scramble them whole
        s = DATE.sub(lambda m: self.memo.setdefault(m.group(0), self._date(m.group(0))), s)
        return WORD.sub(lambda m: self.word(m.group(0)), s)

    def _date(self, d):
        return re.sub(r'\d+', lambda m: self.rng.choice(['01', '02', '03', '04', '05', '06', '07', '08', '09', '10', '11', '12'])
                      if len(m.group(0)) <= 2 else self._scramble(m.group(0)), d)


def source_secrets(doc):
    """Every non-KEEP word and digit run in the source text and barcodes (never printed)."""
    words, payloads, phones = set(), set(), set()
    for page in doc:
        t = page.get_text()
        words.update(WORD.findall(t))
        # phone numbers / pincodes written with separators ("98765 43210", "560 001")
        for m in re.finditer(r'\d[\d \-]{5,}\d', t):
            d = re.sub(r'\D', '', m.group(0))
            if len(d) >= 6:
                phones.add(d)
        for b in page_barcodes(page) + [b for x in page.get_images(full=True) for b in img_barcodes(doc, x[0])]:
            payloads.add(b.text)
            words.update(WORD.findall(b.text))
    sensitive = {w for w in words if w not in KEEP and w not in VARIANT and not (w.isdigit() and len(w) <= 2)}
    return words, sensitive, payloads | phones


def page_barcodes(page):
    pix = page.get_pixmap(dpi=200, colorspace=fitz.csGRAY)
    return list(zxingcpp.read_barcodes(Image.frombytes('L', (pix.width, pix.height), pix.samples)))


def img_barcodes(doc, xref):
    return list(zxingcpp.read_barcodes(Image.open(io.BytesIO(doc.extract_image(xref)['image']))))


def bbox(b):
    p = b.position
    xs = [p.top_left.x, p.top_right.x, p.bottom_left.x, p.bottom_right.x]
    ys = [p.top_left.y, p.top_right.y, p.bottom_left.y, p.bottom_right.y]
    return min(xs), min(ys), max(xs), max(ys)


def render_code(fmt, text, w, h):
    bm = memoryview(zxingcpp.write_barcode(fmt, text, quiet_zone=0))
    im = Image.frombytes('L', (bm.shape[1], bm.shape[0]), bm.tobytes())
    return im.resize((max(w, 1), max(h, 1)), Image.NEAREST)


def fake_payload(fk, b):
    if b.format == zxingcpp.BarcodeFormat.Code128:
        return fk.text(b.text)  # AWB: same fake value as in the text
    return ('FAKE-' + b.format.name.upper() + '-NOT-REAL-DATA' * 8)[:max(len(b.text), 12)]


def fake_image(fk, doc, xref, amazon_label):
    info = doc.extract_image(xref)
    src = Image.open(io.BytesIO(info['image']))
    w, h = src.size
    codes = img_barcodes(doc, xref)
    mode = 'L' if src.mode in ('1', 'L') else 'RGB'
    if codes or amazon_label:
        im = Image.new(mode, (w, h), 'white')
    else:  # logo / signature placeholder
        im = Image.new(mode, (w, h), (220, 220, 220) if mode == 'RGB' else 220)
        d = ImageDraw.Draw(im)
        d.line((0, 0, w - 1, h - 1), fill=150 if mode == 'L' else (150, 150, 150))
        d.line((0, h - 1, w - 1, 0), fill=150 if mode == 'L' else (150, 150, 150))
    for b in codes:
        x0, y0, x1, y1 = bbox(b)
        im.paste(render_code(b.format, fake_payload(fk, b), x1 - x0, y1 - y0).convert(mode), (x0, y0))
    if amazon_label:
        d = ImageDraw.Draw(im)
        font = ImageFont.load_default(size=max(12, h // 45))
        lines = ['Ship To:', 'TEST CUSTOMER', '1 EXAMPLE ROAD, TEST NAGAR', 'TESTVILLE, TS 000000', 'Phone: 0000000000']
        y = h * 18 // 100  # between the AWB barcode and the 2D codes, like the real label
        for ln in lines:
            d.text((w // 14, y), ln, fill=0, font=font)
            y += h // 30
        d.rectangle((2, 2, w - 3, h - 3), outline=0, width=3)
        im = im.convert('1', dither=Image.Dither.NONE)  # keeps the fixture small
    buf = io.BytesIO()
    im.save(buf, 'PNG')
    return buf.getvalue()


def anonymise(src_bytes, seed):
    src = fitz.open(stream=src_bytes, filetype='pdf')
    words, sensitive, payloads = source_secrets(src)
    fk = Faker(seed, avoid=words)
    doc = fitz.open(stream=src_bytes, filetype='pdf')
    cjk = fitz.Font('cjk')
    done = set()
    for page in doc:
        amazon_label = labels.classify(page) == 'amz_label'
        # 1. images (xrefs can be shared between pages)
        for x in page.get_images(full=True):
            if x[0] not in done:
                page.replace_image(x[0], stream=fake_image(fk, doc, x[0], amazon_label))
                done.add(x[0])
        # 2. text: redact every span, re-insert fake text at the same origin / size
        spans = []
        for b in page.get_text('dict')['blocks']:
            for ln in b.get('lines', []):
                for s in ln['spans']:
                    if s['text'].strip():
                        spans.append((ln['dir'], s))
                    page.add_redact_annot(fitz.Rect(s['bbox']))
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE)
        assert not page.get_text().strip(), 'text left after redaction'
        page.insert_font(fontname='cjkf', fontbuffer=cjk.buffer)
        for (dx, dy), s in spans:
            t = fk.text(s['text'])
            bold = 'Bold' in s['font'] or s['flags'] & 16
            font = 'cjkf' if any(ord(c) > 255 for c in t) else ('hebo' if bold else 'helv')
            size = s['size']
            r = fitz.Rect(s['bbox'])
            room = r.width if abs(dx) >= abs(dy) else r.height
            need = (cjk.text_length(t, size) if font == 'cjkf' else fitz.get_text_length(t, font, size))
            if need > room > 0:
                size *= room / need
            rot = round(math.degrees(math.atan2(-dy, dx))) % 360
            c = s['color']
            page.insert_text(s['origin'], t, fontsize=size, fontname=font, rotate=rot,
                             color=((c >> 16 & 255) / 255, (c >> 8 & 255) / 255, (c & 255) / 255))
        for a in list(page.annots()):
            page.delete_annot(a)
        for link in page.get_links():
            page.delete_link(link)
        page.clean_contents()
        # drop the source's own (now unused) embedded fonts from the page resources
        for f in page.get_fonts(full=True):
            if f[4] not in ('helv', 'hebo', 'cjkf') and f[6] == 0:
                doc.xref_set_key(page.xref, f'Resources/Font/{f[4]}', 'null')
    doc.scrub(attached_files=True, clean_pages=True, embedded_files=True, hidden_text=True, javascript=True,
              metadata=True, redactions=True, remove_links=True, reset_fields=True, reset_responses=True,
              thumbnails=True, xml_metadata=True)
    doc.set_metadata({})
    doc.del_xml_metadata()
    doc.subset_fonts()
    out = doc.tobytes(garbage=4, clean=True, deflate=True, no_new_id=False)
    return out, sensitive, payloads


def structure(pdf_bytes):
    _, recs, st = labels.convert(pdf_bytes)
    return ({k: st[k] for k in ('labels', 'invoices', 'other', 'pages', 'kinds')},
            [(bool(r['awb']), len(r['awb']), bool(r['order']), r['channel'], r['cod'],
              [(it['qty'], it['variant']) for it in r['items']]) for r in recs]), recs


def verify(src_bytes, out_bytes, sensitive, payloads):
    """Return a list of failed check names (never the offending values)."""
    fails = []
    doc = fitz.open(stream=out_bytes, filetype='pdf')
    texts, codes = [], []
    for page in doc:
        texts.append(page.get_text())
        codes += [b.text for b in page_barcodes(page)]
        for x in page.get_images(full=True):
            codes += [b.text for b in img_barcodes(doc, x[0])]
    words = set(WORD.findall(' '.join(texts + codes)))
    if words & sensitive:
        fails.append(f'{len(words & sensitive)} source word(s) still present')
    blob = ' '.join(texts + codes)
    long_runs = {w for w in sensitive if w.isdigit() and len(w) >= 6}
    if any(r in blob for r in long_runs):
        fails.append('a source digit run is still present')
    if set(codes) & payloads:
        fails.append('a source barcode payload is still present')
    digits = re.sub(r'\D', '', blob)
    if any(p in digits for p in payloads if p.isdigit() and len(p) >= 10):
        fails.append('a source phone-like number is still present')
    # raw scan of every stream except embedded font programs (whose built-in licence text
    # contains ordinary English words)
    fontfiles = {int(m) for x in range(1, doc.xref_length())
                 for m in re.findall(r'/FontFile\d?\s+(\d+)\s+0\s+R', doc.xref_object(x))}
    raw = [re.sub(r'\d{10} \d{5} [fn]', '', out_bytes.decode('latin-1'))]  # minus the xref table
    for xref in range(1, doc.xref_length()):
        raw.append(doc.xref_object(xref))
        try:
            if doc.xref_is_stream(xref) and xref not in fontfiles:
                raw.append(doc.xref_stream(xref).decode('latin-1'))
        except Exception:
            pass
    # hex strings in content streams are glyph ids, not text (the text checks above cover them)
    raw = re.sub(r'<[0-9A-Fa-f\s]*>', '', '\n'.join(raw))
    if any(w in raw for w in sensitive if len(w) >= 6):
        fails.append('a source word is present in the raw PDF bytes / streams')
    if any(v for v in doc.metadata.values() if v and v != 'PDF 1.7' and not v.startswith('PDF ')):
        fails.append('metadata not empty')
    if doc.get_xml_metadata() or doc.embfile_count() or any(list(p.annots()) or p.get_links() for p in doc):
        fails.append('xmp / embedded files / annotations / links left')
    s_src, _ = structure(src_bytes)
    s_out, _ = structure(out_bytes)
    if s_src != s_out:
        fails.append('parsed structure differs from the source')
    return fails


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('source')
    ap.add_argument('out')
    ap.add_argument('--seed', type=int, default=1)
    a = ap.parse_args()
    src_bytes = Path(a.source).read_bytes()
    out, sensitive, payloads = anonymise(src_bytes, a.seed)
    fails = verify(src_bytes, out, sensitive, payloads)
    if fails:
        print('FAILED:', '; '.join(fails))
        sys.exit(1)
    Path(a.out).write_bytes(out)
    st, recs = structure(out)
    print('ok', len(sensitive), 'source words checked absent;', st[0])
    for r in recs:  # fixture (fake) values only
        print(' ', r['channel'], r['awb'], r['order'], r['cod'], [(it['sku'], it['qty'], it['variant']) for it in r['items']])


if __name__ == '__main__':
    main()
