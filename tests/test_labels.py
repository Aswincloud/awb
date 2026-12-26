"""app/labels.py: page detection, 4x6 conversion and parsing (synthetic + anonymised fixtures)."""
from pathlib import Path

import fitz
import pytest

import labels
import synth
from labels import W, H

FIXTURES = Path(__file__).parent / 'fixtures'


def one_page(add, *args, **kw):
    doc = fitz.open()
    add(doc, *args, **kw)
    return doc[0]


@pytest.fixture(scope='module')
def mixed():
    return labels.convert(synth.mixed_pdf())


# ---------- classify ----------

@pytest.mark.parametrize('build, kind', [
    (lambda d: synth.add_amazon_label(d, synth.AMZ_AWB), 'amz_label'),
    (lambda d: synth.add_amazon_invoice(d, synth.AMZ_ORDER, synth.AMZ_ITEMS), 'amz_inv'),
    (lambda d: synth.add_flipkart_page(d, synth.FK_AWB, synth.FK_ORDER, synth.FK_ITEMS), 'fk'),
    (lambda d: synth.add_meesho_page(d, synth.MSH_AWB, synth.MSH_ORDER, synth.MSH_ITEMS), 'meesho'),
    (lambda d: synth.add_unknown_page(d), 'other'),
    (lambda d: d.new_page(), 'other'),  # blank page: no text, no image
], ids=['amazon-label', 'amazon-invoice', 'flipkart', 'meesho', 'unknown', 'blank'])
def test_classify(build, kind):
    doc = fitz.open()
    build(doc)
    assert labels.classify(doc[0]) == kind


# ---------- convert ----------

def test_convert_pages_are_4x6(mixed):
    pdf, _, _ = mixed
    out = fitz.open(stream=pdf, filetype='pdf')
    assert len(out) == 5
    for p in out:
        assert (p.rect.width, p.rect.height) == (W, H) == (288, 432)


def test_convert_order_label_then_invoice(mixed):
    pdf, _, st = mixed
    out = fitz.open(stream=pdf, filetype='pdf')
    assert st['kinds'] == ['label', 'invoice', 'label', 'invoice', 'other']
    # Amazon label: just the image; its invoice comes right after
    assert out[0].get_images() and not out[0].get_text().strip()
    assert 'Order Number:' in out[1].get_text()
    # Flipkart: label part (AWB, no invoice) then the invoice part (no AWB)
    assert 'AWB No' in out[2].get_text() and 'Tax Invoice' not in out[2].get_text()
    assert 'Tax Invoice' in out[3].get_text() and 'AWB No' not in out[3].get_text()
    assert 'Packing slip' in out[4].get_text()


def test_convert_stats(mixed):
    _, _, st = mixed
    assert {k: st[k] for k in ('labels', 'invoices', 'other', 'pages')} == \
        {'labels': 2, 'invoices': 2, 'other': 1, 'pages': 4}


@pytest.mark.parametrize('awb', ['12345678', '361234567890', '12345678901234567890', 'AM123456785IN'])
def test_awb_decoded_from_barcode(awb):
    _, recs, _ = labels.convert(synth.amazon_pdf([(awb, synth.AMZ_ORDER, synth.AMZ_ITEMS[:1])]))
    assert recs[0]['awb'] == awb


def test_label_without_readable_barcode_has_empty_awb():
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(fitz.Rect(40, 40, 340, 490), stream=synth.blank_png())
    synth.add_amazon_invoice(doc, synth.AMZ_ORDER, synth.AMZ_ITEMS[:1])
    _, recs, st = labels.convert(doc.tobytes())
    assert st['labels'] == 1 and recs[0]['awb'] == '' and recs[0]['order'] == synth.AMZ_ORDER


def test_amazon_order_and_items(mixed):
    _, recs, _ = mixed
    amz = recs[0]
    assert (amz['channel'], amz['awb'], amz['order'], amz['cod']) == ('Amazon', synth.AMZ_AWB, synth.AMZ_ORDER, None)
    assert [(it['asin'], it['sku'], it['qty'], it['title']) for it in amz['items']] == \
        [(asin, sku, qty, desc) for desc, asin, sku, qty in synth.AMZ_ITEMS]
    assert [it['variant'] for it in amz['items']] == ['Slim disk Hex stand · BLACK', 'Disc stand · WHITE']


def test_amazon_title_starting_with_a_number():
    items = [('Hexagon Stand for PS5', 'B0ABCDEFGH', 'PS5-HEX-BLACK', 2),
             ('2 Pack Stand for PS5', 'B0ZYXWVUTS', 'PS5-STAND-WHITE', 1),
             ('3 in 1 Stand', 'B0QQQQQQQQ', 'PS5-PRO-STAND-RED', 2),
             ('2-in-1 stand with 2 clips', 'B0RRRRRRRR', 'PS5-SLIM-STAND-GOLD', 1)]
    _, recs, _ = labels.convert(synth.amazon_pdf([(synth.AMZ_AWB, synth.AMZ_ORDER, items)]))
    assert [(it['title'], it['qty']) for it in recs[0]['items']] == [(d, q) for d, _, _, q in items]


def test_flipkart_title_keeps_its_own_trailing_number():
    # the title ends in a separate "2024" cell and the Qty cell sits a little lower,
    # on its own line: only a number in the Qty column may be dropped from the title
    doc = fitz.open()
    page = synth.add_flipkart_page(doc, synth.FK_AWB, synth.FK_ORDER, [])
    synth.put(page, 40, 158, '1 PS5-STAND-RED | Stand Model')
    synth.put(page, 200, 158, '2024')
    synth.put(page, 292, 168, '2')
    _, recs, _ = labels.convert(doc.tobytes())
    [it] = recs[0]['items']
    assert it['qty'] == 2 and it['title'].split() == ['Stand', 'Model', '2024']


def test_amazon_invoice_without_label_is_still_converted():
    doc = fitz.open()
    synth.add_amazon_invoice(doc, synth.AMZ_ORDER, synth.AMZ_ITEMS)
    _, recs, st = labels.convert(doc.tobytes())
    assert recs == [] and st['kinds'] == ['invoice'] and st['invoices'] == 1


@pytest.mark.parametrize('cod', [True, False], ids=['COD', 'PREPAID'])
def test_flipkart(cod):
    pdf = synth.flipkart_pdf([(synth.FK_AWB, synth.FK_ORDER, synth.FK_ITEMS, cod)])
    out, recs, st = labels.convert(pdf)
    assert st['kinds'] == ['label', 'invoice'] and st['labels'] == st['invoices'] == 1
    assert recs == [{
        'awb': synth.FK_AWB, 'order': synth.FK_ORDER, 'channel': 'Flipkart', 'cod': cod,
        'items': [{'sku': 'PS5-PRO-STAND-DPURPLE-01', 'qty': 3, 'title': 'Stand for PS5 Pro',
                   'variant': 'Pro stand · DARK PURPLE'}]}]


@pytest.mark.parametrize('cod', [True, False])
def test_meesho(cod):
    pdf, recs, st = labels.convert(synth.meesho_pdf([(synth.MSH_AWB, synth.MSH_ORDER, synth.MSH_ITEMS, cod),
                                                     ('VL0081234567890', '223456789012345678', synth.MSH_ITEMS[:1], cod)]))
    assert st['kinds'] == ['label', 'invoice'] * 2 and st['other'] == 0
    r = recs[0]
    assert (r['awb'], r['order'], r['channel'], r['cod']) == (synth.MSH_AWB, synth.MSH_ORDER, 'Meesho', cod)
    assert [(i['sku'], i['title'], i['qty']) for i in r['items']] == synth.MSH_ITEMS
    assert (recs[1]['awb'], recs[1]['order'], len(recs[1]['items'])) == ('VL0081234567890', '223456789012345678', 1)
    out = fitz.open(stream=pdf, filetype='pdf')
    # the label part carries the readable barcode and no invoice; the invoice part no address label
    assert 'Customer Address' in out[0].get_text() and 'TAX INVOICE' not in out[0].get_text()
    assert 'TAX INVOICE' in out[1].get_text() and 'Customer Address' not in out[1].get_text()
    assert labels._decode(out[0], out[0].rect) == synth.MSH_AWB


def test_meesho_awb_falls_back_to_the_barcode():
    doc = fitz.open()
    p = synth.add_meesho_page(doc, synth.MSH_AWB, synth.MSH_ORDER, synth.MSH_ITEMS)
    p.add_redact_annot(fitz.Rect(345, 208, 500, 229))
    p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)
    assert synth.MSH_AWB not in p.get_text()
    assert labels.parse_meesho(p, labels.meesho_cut(p))['awb'] == synth.MSH_AWB


def test_wide_invoice_is_rotated():
    def text_dirs(wide):
        pdf, _, st = labels.convert(synth.amazon_pdf([(synth.AMZ_AWB, synth.AMZ_ORDER, synth.AMZ_ITEMS)], wide=wide))
        inv = fitz.open(stream=pdf, filetype='pdf')[st['kinds'].index('invoice')]
        return {ln['dir'] for b in inv.get_text('dict')['blocks'] if b['type'] == 0 for ln in b['lines']}
    assert text_dirs(False) == {(1.0, 0.0)}  # tall invoice stays upright
    assert text_dirs(True) == {(0.0, -1.0)}  # wide invoice turned sideways


def test_unknown_page_kept_as_other():
    pdf, recs, st = labels.convert(synth.unknown_pdf())
    out = fitz.open(stream=pdf, filetype='pdf')
    assert recs == [] and st['kinds'] == ['other'] and st['other'] == 1 and st['labels'] == 0
    assert 'Packing slip' in out[0].get_text()


# ---------- anonymised real-layout fixtures (built by tests/fixtures/build_real_layout.py) ----------

def test_real_layout_amazon():
    pdf, recs, st = labels.convert((FIXTURES / 'amazon_real_layout.pdf').read_bytes())
    assert st['kinds'] == ['label', 'invoice'] * 3
    assert all((p.rect.width, p.rect.height) == (W, H) for p in fitz.open(stream=pdf, filetype='pdf'))
    assert [(r['awb'], r['order'], r['cod']) for r in recs] == [
        ('291417776317', '423-0411442-6942080', None),
        ('864279835806', '966-5991734-0626421', None),
        ('127889880423', '423-5685165-2910485', None)]
    assert [[(it['asin'], it['sku'], it['qty'], it['variant']) for it in r['items']] for r in recs] == [
        [('B0ZRJRIWPK', 'DGU-KBAAZJXTK-OMKMC-CKTOD-RED', 1, ''),
         ('B0ZTC3HAZH', 'DGU-MCIRCXCAUAJ-CKTOD', 1, ''),
         ('B0FBWVHI17', 'DGU-KBAAZJXTK-ZNRIROR-GREEN', 1, '')],
        [('B0IG12SOSX', 'DGU-PS5-ETIOQFEYEW-STAND-WHITE-HEX', 1, 'Normal Hex stand · WHITE')],
        [('B0PSI3WSXK', 'DGU-KBAAZJXTK-CKTOD-RED', 1, '')]]
    # each item of the 3-item invoice gets its own description (not the first row's)
    titles = [it['title'] for it in recs[0]['items']]
    assert len(set(titles)) == 3
    assert titles[0].startswith('Vdm Rlvrpyrhc Xbcef') and titles[1].startswith('Cicyocusukh Xbcef') \
        and titles[2].startswith('Hsciljsrd Yzkcq')


def test_real_layout_flipkart():
    pdf, recs, st = labels.convert((FIXTURES / 'flipkart_real_layout.pdf').read_bytes())
    assert st['kinds'] == ['label', 'invoice'] * 5
    assert all((p.rect.width, p.rect.height) == (W, H) for p in fitz.open(stream=pdf, filetype='pdf'))
    assert [(r['awb'], r['order'], r['cod']) for r in recs] == [
        ('29141777631706', 'OD063608377835337406', False),
        ('89430185283444', 'OD852791198962246390', True),
        ('86427983580696', 'OD659917340626421905', True),
        ('76233478963745', 'OD791310007569436220', False),
        ('91048564554588', 'OD081255591747756190', True)]
    assert [[(it['sku'], it['qty'], it['variant'], it['title']) for it in r['items']] for r in recs] == [
        [('OIV-RTXAMZXQZ-EQYRG-RED-01', 1, '', 'NbplsRgqnpl OIV-')]] * 3 + [
        [('OIV-PS5-DISC-STAND-RED-01', 1, 'Disc stand · RED', 'NbplsRgqnpl PS5 Amev Rbsmi')],
        [('OIV-PS5-SLIM-DISC-HEX-STAND-ORANGE-01', 1, 'Slim disk Hex stand · ORANGE', 'NbplsRgqnpl PS5')]]


# ---------- ps5_variant ----------

@pytest.mark.parametrize('sku, variant', [
    ('SKU-PS5-SLIM-HEX-BLACK', 'Slim disk Hex stand · BLACK'),
    ('PS5-HEX-WHITE', 'Normal Hex stand · WHITE'),
    ('PS5-DISC-STAND-RED', 'Disc stand · RED'),
    ('PS5-SLIM-DISC-STAND-BLUE', 'Disc stand · BLUE'),  # DISC-STAND wins over SLIM
    ('PS5-SLIM-STAND-GOLD', 'Slim stand · GOLD'),
    ('PS5-PRO-STAND-GREEN', 'Pro stand · GREEN'),
    ('PS5-DIGITAL-STAND-BROWN', 'Digital stand · BROWN'),
    ('PS5-STAND-ORANGE', 'PS5 stand · ORANGE'),
    ('PS5-STAND', 'PS5 stand'),  # no colour
    ('PS5-STAND-PURPLE', 'PS5 stand · PURPLE'),
    ('PS5-STAND-DPURPLE', 'PS5 stand · DARK PURPLE'),
    ('PS5-PRO-STAND-DPURPLE-01', 'Pro stand · DARK PURPLE'),
    ('ps5-hex-grey', 'Normal Hex stand · GREY'),  # case-insensitive
    ('PS5-STAND-SILVER', 'PS5 stand · SILVER'),
    ('PS5-STAND-PINK', 'PS5 stand · PINK'),
    ('PS5-STAND-YELLOW', 'PS5 stand · YELLOW'),
    ('PS5-STAND-BLACKISH', 'PS5 stand'),  # colour must be a whole dash part
    ('PS5-HEX-WHITE-BLACK', 'Normal Hex stand · BLACK'),  # first colour in COL order
    ('XBOX-STAND-BLACK', ''),  # not a PS5 SKU
    ('HEX-SLIM-BLACK', ''),
    ('', ''),
])
def test_ps5_variant(sku, variant):
    assert labels.ps5_variant(sku) == variant


# ---------- _qty_near ----------

def w(x0, y0, x1, y1, t):
    return (x0, y0, x1, y1, t, 0, 0, 0)


HDR = w(400, 100, 420, 110, 'Qty')


@pytest.mark.parametrize('words, y, qty', [
    ([w(402, 150, 408, 160, '7')], 155, 1),  # no header -> 1
    ([HDR], 155, 1),  # header, nothing under it -> 1
    ([HDR, w(402, 150, 408, 160, '3')], 155, 3),
    ([w(400, 100, 420, 110, 'QTY'), w(402, 150, 408, 160, '4')], 155, 4),
    ([HDR, w(402, 150, 408, 160, '2'), w(402, 200, 408, 210, '5')], 203, 5),  # nearest row
    ([HDR, w(402, 150, 408, 160, '2')], 300, 1),  # too far from the row -> 1
    ([HDR, w(300, 150, 306, 160, '9')], 155, 1),  # outside the column
    ([HDR, w(402, 80, 408, 90, '6')], 85, 1),  # above the header
    ([HDR, w(398, 150, 418, 160, '1000')], 155, 1),  # 4+ digits is not a qty
    ([HDR, w(402, 150, 408, 160, 'x2')], 155, 1),  # not a number
])
def test_qty_near(words, y, qty):
    assert labels._qty_near(words, y) == qty


def _ship_date_label(text):
    """4x6 Amazon-style label picture with a 'Ship Date' line where the real label has it."""
    import io
    import fitz
    from PIL import Image, ImageDraw, ImageFont
    pic = Image.new('L', (1216, 1824), 255)
    ImageDraw.Draw(pic).text((60, 700), text, fill=0, font=ImageFont.load_default(size=44))
    b = io.BytesIO()
    pic.save(b, 'PNG')
    doc = fitz.open()
    p = doc.new_page(width=288, height=432)
    p.insert_image(p.rect, stream=b.getvalue())
    return p


needs_tesseract = pytest.mark.skipif(not __import__('shutil').which('tesseract'), reason='tesseract not installed')


@needs_tesseract
def test_amz_ship_date_read_from_label():
    assert labels.amz_ship_date(_ship_date_label('Ship Date: 16/12/2026')) == '2026-12-16'


@needs_tesseract
def test_amz_ship_date_missing_or_invalid():
    assert labels.amz_ship_date(_ship_date_label('Order Id: 408-2827526')) == ''
    assert labels.amz_ship_date(_ship_date_label('Ship Date: 45/13/2026')) == ''


def test_amz_ship_date_without_tesseract(monkeypatch):
    import builtins
    real = builtins.__import__
    monkeypatch.setattr(builtins, '__import__',
                        lambda n, *a, **k: (_ for _ in ()).throw(ImportError()) if n == 'pytesseract' else real(n, *a, **k))
    assert labels.amz_ship_date(_ship_date_label('Ship Date: 16/12/2026')) == ''
