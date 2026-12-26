"""Synthetic label / invoice PDFs that imitate the layouts app/labels.py expects.

No real shipping labels are ever used in tests: they carry customer names and
addresses. Everything here is generated in code with PyMuPDF + zxing-cpp.
"""
import io

import fitz
import zxingcpp
from PIL import Image

A4 = (595, 842)
_FONT = None


def _font():
    # The 'cjk' built-in keeps U+20B9 (₹) in the extracted text, like real Amazon invoices.
    global _FONT
    if _FONT is None:
        _FONT = fitz.Font('cjk')
    return _FONT


def put(page, x, y, text, size=8):
    tw = fitz.TextWriter(page.rect)
    tw.append((x, y), text, font=_font(), fontsize=size)
    tw.write_text(page)


def barcode_png(text, w=400, h=600):
    """A w x h (2:3) white label image with a Code128 barcode of `text` near the top."""
    bm = memoryview(zxingcpp.write_barcode(zxingcpp.BarcodeFormat.Code128, text, width=w - 40, height=120))
    bar = Image.frombytes('L', (bm.shape[1], bm.shape[0]), bm.tobytes())
    img = Image.new('L', (w, h), 255)
    img.paste(bar, (20, 40))
    buf = io.BytesIO()
    img.save(buf, 'PNG')
    return buf.getvalue()


def blank_png(w=400, h=600):
    """A 2:3 label image with no barcode on it."""
    buf = io.BytesIO()
    Image.new('L', (w, h), 255).save(buf, 'PNG')
    return buf.getvalue()


def add_amazon_label(doc, awb):
    page = doc.new_page(width=A4[0], height=A4[1])
    page.insert_image(fitz.Rect(40, 40, 340, 490), stream=barcode_png(awb))
    return page


def add_amazon_invoice(doc, order, items, wide=False):
    """items: [(desc, asin, sku, qty)]. wide=True keeps the content short and full-width
    (landscape shaped) so convert() turns it sideways."""
    page = doc.new_page(width=A4[0], height=A4[1])
    put(page, 40, 40, 'Tax Invoice/Bill of Supply/Cash Memo', 11)
    put(page, 40, 55, '(Original for Recipient)')
    put(page, 40, 70, 'Sold By : Example Seller Pvt Ltd, 1 Test Street, Testville')
    put(page, 40, 85, f'Order Number: {order}')
    put(page, 40, 97, 'Order Date: 01.12.2026')
    hy = 120
    put(page, 40, hy, 'Sl. No Description')
    put(page, 300, hy, 'Unit Price')
    put(page, 362, hy, 'Qty')
    put(page, 395, hy, 'Net Amount Tax Rate Tax Type Tax Amount Total Amount', 6)
    y = hy + 22
    for n, (desc, asin, sku, qty) in enumerate(items, 1):
        put(page, 40, y, str(n))
        put(page, 55, y, desc)
        put(page, 55, y + 11, f'| {asin} ( {sku} )')
        put(page, 364, y + 6, str(qty))
        put(page, 395, y + 6, '₹847.46 ₹847.46 18% IGST ₹152.54 ₹999.00', 6)
        y += 34
    foot = y + 20 if wide else 700
    put(page, 40, foot, 'TOTAL: ₹999.00   Amount in Words: Nine Hundred Ninety-nine only')
    put(page, 420, foot + 14, 'Authorized Signatory')
    return page


def amazon_pdf(pairs, wide=False):
    """pairs: [(awb, order, items)] -> Amazon Easy Ship style A4 PDF bytes."""
    doc = fitz.open()
    for awb, order, items in pairs:
        add_amazon_label(doc, awb)
        add_amazon_invoice(doc, order, items, wide=wide)
    return doc.tobytes()


def add_flipkart_page(doc, awb, order, items, cod=False):
    """items: [(sku, title, qty)]. Label on top, Tax Invoice below."""
    page = doc.new_page(width=A4[0], height=A4[1])
    page.draw_rect(fitz.Rect(30, 30, 330, 330), color=(0, 0, 0), width=1)
    put(page, 40, 50, 'E-Kart Logistics', 10)
    put(page, 40, 68, f'AWB No. {awb}')
    put(page, 230, 68, 'COD' if cod else 'PREPAID', 12)
    put(page, 40, 86, f'Order Id: {order}')
    put(page, 40, 104, 'Shipping/Customer address: Test Customer, 1 Example Road')
    put(page, 40, 140, 'SKU ID | Description')
    put(page, 290, 140, 'Qty')
    y = 158
    for n, (sku, title, qty) in enumerate(items, 1):
        put(page, 40, y, f'{n} {sku} | {title}')
        put(page, 292, y, str(qty))
        y += 16
    # dashed full-width cut line, then the invoice
    page.draw_line((0, 380), (A4[0], 380), dashes='[4] 0')
    put(page, 40, 420, 'Tax Invoice', 12)
    put(page, 40, 440, f'Order ID: {order}   Invoice No: FAAB0000000001')
    put(page, 40, 460, 'Sold By: Example Seller, 1 Test Street, Testville')
    put(page, 40, 480, 'Product Title  Qty  Gross Amount  Discount  Taxable Value  IGST  Total')
    for i, (sku, title, qty) in enumerate(items):
        put(page, 40, 498 + 16 * i, f'{title}  {qty}  999.00  0.00  847.46  152.54  999.00')
    put(page, 40, 600, 'Grand Total  999.00')
    return page


def flipkart_pdf(pages):
    """pages: [(awb, order, items, cod)]."""
    doc = fitz.open()
    for awb, order, items, cod in pages:
        add_flipkart_page(doc, awb, order, items, cod)
    return doc.tobytes()


def add_meesho_page(doc, awb, order, items, cod=False):
    """items: [(sku, title, qty)]. Wide label on top, TAX INVOICE below, like Meesho's supplier panel."""
    page = doc.new_page(width=A4[0], height=A4[1])
    line = lambda *p: page.draw_line(p[:2], p[2:], color=(0, 0, 0), width=1)
    put(page, 19, 30, 'Customer Address')
    put(page, 19, 48, 'Test Customer')
    put(page, 19, 64, '1 Example Road, Testville, 500001')
    put(page, 261, 30, 'COD: Check the payable amount on the app' if cod else 'Prepaid: Do not collect cash')
    put(page, 265, 65, 'Test Courier', 12)
    put(page, 265, 90, 'Pickup')
    put(page, 265, 194, '500001,1234567')
    put(page, 353, 225, awb)
    bm = memoryview(zxingcpp.write_barcode(zxingcpp.BarcodeFormat.Code128, awb, width=560, height=90))
    buf = io.BytesIO()
    Image.frombytes('L', (bm.shape[1], bm.shape[0]), bm.tobytes()).save(buf, 'PNG')
    page.insert_image(fitz.Rect(285, 232, 564, 278), stream=buf.getvalue(), keep_proportion=False)
    put(page, 20, 305, 'Product Details')
    for x, h in ((19, 'SKU'), (203, 'Size'), (298, 'Qty'), (345, 'Color'), (439, 'Order No.')):
        put(page, x, 324, h)
    y = 340
    for n, (sku, title, qty) in enumerate(items, 1):
        # a long SKU wraps in its cell
        for k, part in enumerate([sku[i:i + 30] for i in range(0, len(sku), 30)]):
            put(page, 19, y + 11 * k, part)
        put(page, 203, y, 'Free Size')
        put(page, 298, y, str(qty))
        put(page, 345, y, 'Multi')
        put(page, 439, y, f'{order}_{n}')
        y += 11 * (1 + (len(sku) - 1) // 30) + 5
    line(12, y, 583, y)
    put(page, 250, y + 15, 'TAX INVOICE')
    put(page, 480, y + 15, 'Original For Recipient', 6)
    put(page, 19, y + 40, 'BILL TO / SHIP TO')
    put(page, 230, y + 40, f'Purchase Order No. {order}')
    y += 110
    put(page, 19, y, 'Description')
    put(page, 131, y, 'HSN')
    put(page, 176, y, 'Qty Gross Amount Discount Taxable Value Taxes Total')
    for title, qty in [(f'{t} - Free Size', q) for _, t, q in items] + [('Other Charges', 'NA'), ('Total', '')]:
        put(page, 19, y + 18, title, 5)
        put(page, 131, y + 18, '950510')
        put(page, 176, y + 18, str(qty))
        y += 26
        line(16, y, 129, y)
    return page


def meesho_pdf(pages):
    """pages: [(awb, order, items, cod)]."""
    doc = fitz.open()
    for awb, order, items, cod in pages:
        add_meesho_page(doc, awb, order, items, cod)
    return doc.tobytes()


def add_unknown_page(doc, text='Packing slip: nothing to see here, just plain text.'):
    page = doc.new_page(width=A4[0], height=A4[1])
    put(page, 40, 80, text, 12)
    return page


def unknown_pdf():
    doc = fitz.open()
    add_unknown_page(doc)
    return doc.tobytes()


# Ready-made sample data shared by the unit, API and E2E tests.
AMZ_AWB = '361234567890'
AMZ_ORDER = '123-1234567-1234567'
AMZ_ITEMS = [
    ('Hexagon Stand for PS5 Slim, Black', 'B0ABCDEFGH', 'SKU-PS5-SLIM-HEX-BLACK', 2),
    ('Vertical Disc Stand for PS5, White', 'B0ZYXWVUTS', 'PS5-DISC-STAND-WHITE', 1),
]
FK_AWB = 'FMPC1234567890'
FK_ORDER = 'OD123456789012345678'
FK_ITEMS = [('PS5-PRO-STAND-DPURPLE-01', 'Stand for PS5 Pro', 3)]

MSH_AWB = '9876543210987654'
MSH_ORDER = '123456789012345678'
MSH_ITEMS = [('SKU-TEST-SLEIGH', 'Toy Sleigh with Two Deer', 1),
             ('SKU-TEST-VERY-LONG-NAME-GOLD-15CM-IDOL', 'Gold Idol', 2)]


def mixed_pdf():
    """Amazon pair + Flipkart page + unknown page, one file."""
    doc = fitz.open()
    add_amazon_label(doc, AMZ_AWB)
    add_amazon_invoice(doc, AMZ_ORDER, AMZ_ITEMS)
    add_flipkart_page(doc, FK_AWB, FK_ORDER, FK_ITEMS, cod=True)
    add_unknown_page(doc)
    return doc.tobytes()
