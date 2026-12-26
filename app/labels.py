"""Shipping-label PDF -> 4x6 label PDF, plus AWB -> order/items extraction.

Handles:
  * Amazon Easy Ship A4 PDFs: pages alternate [label image page, invoice page].
    The label is a 2:3 raster image (already 4x6 shaped) placed on A4.
  * Flipkart A4 PDFs: label in the top part of each page, Tax Invoice below.
  * Meesho A4 PDFs: label in the top part of each page, TAX INVOICE below.
  * Anything else: the whole page is fitted onto 4x6 (so nothing is lost).
"""
import re
import fitz  # PyMuPDF
import zxingcpp
from PIL import Image

W, H = 288, 432  # 4x6 inch in points

COL = ['BLACK', 'WHITE', 'RED', 'BLUE', 'GOLD', 'GREEN', 'BROWN', 'ORANGE',
       'PURPLE', 'GREY', 'SILVER', 'PINK', 'YELLOW']


def ps5_variant(sku):
    """Variant name Aswin uses for PS5 stands, from the SKU (never from the title)."""
    u = sku.upper()
    if 'PS5' not in u:
        return ''
    parts = u.split('-')
    col = next((c for c in COL if c in parts), 'DARK PURPLE' if 'DPURPLE' in u else '')
    if 'SLIM' in u and 'HEX' in u:
        k = 'Slim disk Hex stand'
    elif 'HEX' in u:
        k = 'Normal Hex stand'
    elif 'DISC-STAND' in u:
        k = 'Disc stand'
    elif 'SLIM' in u:
        k = 'Slim stand'
    elif 'PRO' in u:
        k = 'Pro stand'
    elif 'DIGITAL' in u:
        k = 'Digital stand'
    else:
        k = 'PS5 stand'
    return f'{k} · {col}'.strip(' ·')


def classify(page):
    t = page.get_text()
    if 'Tax Invoice' in t and re.search(r'AWB No', t):
        return 'fk'
    if 'Order Number:' in t and 'Tax Invoice' in t:
        return 'amz_inv'
    if 'Customer Address' in t and 'Product Details' in t and re.search(r'\b\d{15,20}_\d+\b', t):
        return 'meesho'
    if len(t.strip()) < 5 and page.get_images():
        return 'amz_label'
    return 'other'


# courier AWBs are digits; India Post (Speed Post) uses two letters, 9 digits, two letters: AM110086445IN
AWB_RE = r'^(\d{8,20}|[A-Z]{2}\d{9}[A-Z]{2})$'


def _decode(page, clip, want=AWB_RE):
    """Return the topmost linear barcode in clip whose text matches `want`."""
    pix = page.get_pixmap(clip=clip, dpi=220, colorspace=fitz.csGRAY)
    img = Image.frombytes('L', (pix.width, pix.height), pix.samples)
    best = None
    for b in zxingcpp.read_barcodes(img):
        if b.format in (zxingcpp.BarcodeFormat.QRCode, zxingcpp.BarcodeFormat.DataMatrix):
            continue
        if re.match(want, b.text):
            y = b.position.top_left.y
            if best is None or y < best[0]:
                best = (y, b.text)
    return best[1] if best else ''


SHIP_RE = re.compile(r'Ship\s*Date\s*[:;]?\s*(\d{1,2})\s*[/-]\s*(\d{1,2})\s*[/-]\s*(\d{4})', re.I)


def amz_ship_date(page, clip=None):
    """'YYYY-MM-DD' from the 'Ship Date: dd/mm/yyyy' line on an Amazon Easy Ship label
    (the Easy Ship pickup date, which can be a day before the API's LatestShipDate). '' if not found."""
    try:
        import pytesseract
    except ImportError:
        return ''
    pix = page.get_pixmap(clip=clip, dpi=200, colorspace=fitz.csGRAY)
    img = Image.frombytes('L', (pix.width, pix.height), pix.samples)
    if img.width > img.height:
        img = img.rotate(90, expand=True)
    for im in (img, img.rotate(180)):
        w, h = im.size
        crop = im.crop((0, int(h * 0.25), int(w * 0.6), int(h * 0.5)))
        try:
            m = SHIP_RE.search(pytesseract.image_to_string(crop, config='--psm 6'))
        except Exception:
            return ''
        if m:
            dd, mm, yy = (int(x) for x in m.groups())
            if 1 <= dd <= 31 and 1 <= mm <= 12:
                return f'{yy:04d}-{mm:02d}-{dd:02d}'
    return ''


def _qty_near(words, y, header_words=('Qty', 'QTY')):
    """Digit word under the Qty column header, on the row nearest to y."""
    hdr = [w for w in words if w[4] in header_words]
    if not hdr:
        return 1
    hx0, hx1 = hdr[0][0] - 12, hdr[0][2] + 12
    cands = [w for w in words if w[4].isdigit() and len(w[4]) < 4 and w[0] >= hx0 and w[2] <= hx1 and w[1] > hdr[0][3]]
    if not cands:
        return 1
    w = min(cands, key=lambda w: abs((w[1] + w[3]) / 2 - y))
    return int(w[4]) if abs((w[1] + w[3]) / 2 - y) < 45 else 1


def _in_qty_column(words, text, y, header_words=('Qty', 'QTY')):
    """True if a word `text` sits under the Qty column header, on the row at y."""
    hdr = [w for w in words if w[4] in header_words]
    if not hdr:
        return False
    hx0, hx1 = hdr[0][0] - 12, hdr[0][2] + 12
    return any(w[4] == text and w[0] >= hx0 and w[2] <= hx1 and abs((w[1] + w[3]) / 2 - y) < 6 for w in words)


def parse_amz_invoice(page):
    t = page.get_text()
    m = re.search(r'Order Number:\s*([\d-]{15,})', t)
    order = m.group(1) if m else ''
    words = page.get_text('words')
    items = []
    flat = re.sub(r'\s+', ' ', t)
    prev = 0
    for n, m in enumerate(re.finditer(r'\|\s*(B0[A-Z0-9]{8})\s*\(\s*([A-Za-z0-9_.\-]+)\s*\)', flat), 1):
        asin, sku = m.group(1), m.group(2)
        aw = [w for w in words if w[4] == asin]
        y = (aw[0][1] + aw[0][3]) / 2 if aw else 0
        # description = flattened text between the previous row marker and the ASIN;
        # after the first row it starts at this row's serial number "<n> <text>"
        pre = flat[prev:m.start()]
        prev = m.end()
        # (the first "<n> " not followed by a price: the previous row's qty is followed by one)
        sl = re.search(rf'(?<!\S){n}\s+(?!₹|[\d,]*\.\d)', pre) if n > 1 else None
        if sl:
            pre = pre[sl.start():]
        desc = re.split(r'Amount Amount|Tax Type|\bINR\b|₹[\d,.]+ ₹[\d,.]+ \d+% \w+ ₹[\d,.]+ ₹[\d,.]+', pre)[-1]
        desc = re.sub(r'^\s*(Sl\.|No|Description|Qty|Unit|Price|Net|Tax|Rate|Type|Total|Amount|\s)+', '', desc)
        desc = re.sub(r'^\s*\d+\s+', '', desc).strip()
        items.append({'sku': sku, 'asin': asin, 'qty': _qty_near(words, y), 'title': desc[:120]})
    return order, items


def flipkart_label_rect(page):
    """Bounding box of everything above the 'Tax Invoice' heading."""
    hits = page.search_for('Tax Invoice')
    cut = min(r.y0 for r in hits) - 2 if hits else page.rect.height / 2
    rects = []
    for b in page.get_text('blocks'):
        r = fitz.Rect(b[:4])
        if r.y1 <= cut:
            rects.append(r)
    for img in page.get_images(full=True):
        for r in page.get_image_rects(img[0]):
            if r.y1 <= cut:
                rects.append(r)
    if not rects:
        return fitz.Rect(0, 0, page.rect.width, cut), cut
    u = fitz.Rect(rects[0])
    for r in rects[1:]:
        u |= r
    # add drawings (label border, table lines) that touch the content box;
    # skip the dashed full-width cut line and thin rules spanning the page
    near = u + (-12, -12, 12, 12)
    for d in page.get_drawings():
        r = d['rect']
        if r.y1 <= cut and r.width < page.rect.width * 0.8 and r.intersects(near):
            u |= r
    return (u + (-3, -3, 3, 3)) & page.rect, cut


def parse_flipkart(page, label_rect, cut):
    t = page.get_text(clip=label_rect)
    full = page.get_text()
    awb = (re.search(r'AWB No\.?\s*:?\s*(\w{8,25})', t) or re.search(r'AWB No\.?\s*:?\s*(\w{8,25})', full))
    order = re.search(r'\b(OD\d{12,})', full)
    cod = bool(re.search(r'\bCOD\b', t)) and not re.search(r'\bPREPAID\b', t)
    words = page.get_text('words', clip=label_rect)
    items = []
    for m in re.finditer(r'(?m)^\s*(?:\d+\s+)?([A-Z0-9][A-Z0-9_.\-]{5,})\s*\|\s*(.*)$', page.get_text(clip=label_rect, sort=True)):
        sku = m.group(1)
        sw = [w for w in words if w[4] == sku or w[4].startswith(sku)]
        y = (sw[0][1] + sw[0][3]) / 2 if sw else 0
        # sorted text puts the Qty cell on the same line: drop it from the title, but only
        # when that number really sits in the Qty column on this row
        title = m.group(2)
        q = re.search(r'\s{2,}(\d+)\s*$', title)
        if q and _in_qty_column(words, q.group(1), y):
            title = title[:q.start()]
        title = title.strip()
        items.append({'sku': sku, 'qty': _qty_near(words, y), 'title': title[:120]})
    return {'awb': awb.group(1) if awb else '', 'order': order.group(1) if order else '',
            'channel': 'Flipkart', 'cod': cod, 'items': items}


MEESHO_AWB_RE = r'^(?=.*\d)[A-Z0-9]{8,25}$'


def meesho_cut(page):
    """Top edge of the invoice: the 'TAX INVOICE' title bar under the label."""
    heads = [w for w in page.get_text('words') if w[4] == 'INVOICE']
    if not heads:
        return page.rect.height
    y = min(w[1] for w in heads)
    # the title sits inside a box whose top line is the label's bottom edge
    lines = [d['rect'].y0 for d in page.get_drawings() if d['rect'].width > page.rect.width / 2 and y - 12 <= d['rect'].y0 <= y + 2]
    return min(lines, default=y - 2)


def _column(words, x0, x1, y0, y1):
    """Words inside a table cell, in reading order."""
    ws = [w for w in words if w[0] >= x0 - 3 and w[0] < x1 - 3 and w[1] >= y0 - 2 and w[1] < y1 - 2]
    return [w[4] for w in sorted(ws, key=lambda w: (round(w[1]), w[0]))]


def meesho_titles(words, page, cut):
    """Product names from the invoice table, one per row (without the 'Other Charges' row)."""
    ws = [w for w in words if w[1] >= cut]
    desc = next((w for w in ws if w[4] == 'Description'), None)
    hsn = next((w for w in ws if w[4] == 'HSN'), None)
    if not desc or not hsn:
        return []
    ys = sorted({round(d['rect'].y0) for d in page.get_drawings()
                 if d['rect'].height < 1 and d['rect'].x0 < hsn[0] and d['rect'].y0 > desc[3]})
    out, top = [], desc[3]
    for y in ys:
        t = ' '.join(_column(ws, desc[0], hsn[0], top, y))
        top = y
        if t.startswith(('Other Charges', 'Total')):
            break
        if t:
            out.append(re.sub(r'\s+-\s+Free Size$', '', t))
    return out


def parse_meesho(page, cut):
    words = page.get_text('words')
    label = [w for w in words if w[1] < cut]
    t = page.get_text(clip=fitz.Rect(0, 0, page.rect.width, cut))
    # the AWB is printed above its barcode, as the last line before the product table
    m = re.search(r'(?m)^\s*([A-Z0-9]{8,25})\s*\n\s*Product Details', t)
    awb = m.group(1) if m and re.match(MEESHO_AWB_RE, m.group(1)) else ''
    awb = awb or _decode(page, fitz.Rect(0, 0, page.rect.width, cut), MEESHO_AWB_RE)
    items, order = [], ''
    sku_head = max((w for w in label if w[4] == 'SKU'), key=lambda w: w[1], default=None)
    head = {w[4]: w for w in label if sku_head and abs(w[1] - sku_head[1]) < 3}  # the table's header row only
    rows = sorted((w for w in label if re.fullmatch(r'\d{15,20}_\d+', w[4])), key=lambda w: w[1])
    if rows:
        order = rows[0][4].split('_')[0]
    if rows and {'SKU', 'Size', 'Qty', 'Color'} <= set(head):
        for i, r in enumerate(rows):
            y0, y1 = r[1], rows[i + 1][1] if i + 1 < len(rows) else cut
            cell = lambda a, b: _column(label, head[a][0], head[b][0], y0, y1)
            qty = next((int(x) for x in cell('Qty', 'Color') if x.isdigit()), 1)
            items.append({'sku': ''.join(cell('SKU', 'Size')), 'qty': qty, 'title': ''})  # a long SKU wraps
    titles = meesho_titles(words, page, cut)
    if len(titles) == len(items):
        for it, title in zip(items, titles):
            it['title'] = title[:120]
    return {'awb': awb, 'order': order, 'channel': 'Meesho', 'cod': bool(re.search(r'\bCOD\b', t)), 'items': items}


def content_rect(page, clip=None):
    """Tight box around everything printed inside clip (drops the empty A4 margins)."""
    clip = fitz.Rect(clip or page.rect)
    rs = [fitz.Rect(b[:4]) for b in page.get_text('blocks', clip=clip)]
    rs += [d['rect'] for d in page.get_drawings() if d['rect'].intersects(clip)]
    rs += [r for i in page.get_images(full=True) for r in page.get_image_rects(i[0]) if r.intersects(clip)]
    rs = [r & clip for r in rs if not (r & clip).is_empty]
    if not rs:
        return clip
    u = fitz.Rect(rs[0])
    for r in rs[1:]:
        u |= r
    return (u + (-4, -4, 4, 4)) & clip


def convert(pdf_bytes):
    """Return (pdf_4x6_bytes, records, stats).
    One 4x6 roll: each label is followed by its invoice (cropped to its content,
    turned sideways when that makes it bigger)."""
    src = fitz.open(stream=pdf_bytes, filetype='pdf')
    out = fitz.open()
    records, stats = [], {'labels': 0, 'invoices': 0, 'other': 0, 'pages': len(src)}
    kinds = []  # per output page: 'label' | 'invoice' | 'other'
    pending = None  # Amazon label waiting for its invoice page

    def page4x6(pno, clip=None, rotate=0, kind='label'):
        kinds.append(kind)
        p = out.new_page(width=W, height=H)
        p.show_pdf_page(p.rect, src, pno, clip=clip, keep_proportion=True, rotate=rotate)

    def fit4x6(pno, clip, kind):
        r = content_rect(src[pno], clip)
        upright = min(W / r.width, H / r.height)
        sideways = min(W / r.height, H / r.width)
        page4x6(pno, r, rotate=90 if sideways > upright * 1.1 else 0, kind=kind)

    def invoice4x6(pno, clip=None):
        fit4x6(pno, clip, 'invoice')
        stats['invoices'] += 1

    for pno, page in enumerate(src):
        kind = classify(page)
        if kind == 'amz_label':
            imgs = page.get_images(full=True)
            rect = max((r for i in imgs for r in page.get_image_rects(i[0])), key=lambda r: r.get_area())
            page4x6(pno, rect, rotate=90 if rect.width > rect.height else 0)
            stats['labels'] += 1
            pending = {'awb': _decode(page, rect), 'channel': 'Amazon', 'cod': None, 'items': [], 'order': '',
                       'ship_date': amz_ship_date(page, rect)}
            records.append(pending)
        elif kind == 'amz_inv':
            order, items = parse_amz_invoice(page)
            if pending is not None and not pending['order']:
                pending['order'], pending['items'] = order, items
                pending = None
            invoice4x6(pno)
        elif kind == 'fk':
            rect, cut = flipkart_label_rect(page)
            page4x6(pno, rect)
            stats['labels'] += 1
            records.append(parse_flipkart(page, rect, cut))
            invoice4x6(pno, fitz.Rect(0, cut, page.rect.width, page.rect.height))
        elif kind == 'meesho':
            cut = meesho_cut(page)
            fit4x6(pno, fitz.Rect(0, 0, page.rect.width, cut), 'label')
            stats['labels'] += 1
            records.append(parse_meesho(page, cut))
            if cut < page.rect.height:
                invoice4x6(pno, fitz.Rect(0, cut, page.rect.width, page.rect.height))
        else:
            page4x6(pno, kind='other')
            stats['other'] += 1
    for r in records:
        for it in r['items']:
            it['variant'] = ps5_variant(it['sku'])
    stats['kinds'] = kinds
    return out.tobytes(garbage=3, deflate=True), records, stats
