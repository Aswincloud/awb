"""Converter and Pack Check pages in a real browser (the camera is not exercised)."""
import io
import json
import time

from PIL import Image
from playwright.sync_api import expect

import synth

XSS = '<img src=x onerror="window.__xss=1;alert(1)">'


def seed(server, store, enrich=None, images=()):
    now = time.time()
    (server.data / 'awb.json').write_text(json.dumps({k: {'added': now, **v} for k, v in store.items()}))
    if enrich is not None:
        (server.data / 'enrich.json').write_text(json.dumps(enrich))
    for sku in images:
        buf = io.BytesIO()
        Image.new('RGB', (60, 40), (30, 120, 200)).save(buf, 'JPEG')
        (server.data / 'img' / f'{sku}.jpg').write_bytes(buf.getvalue())


AMZ = {'awb': synth.AMZ_AWB, 'order': synth.AMZ_ORDER, 'channel': 'Amazon', 'cod': None,
       'items': [{'sku': 'SKU-PS5-SLIM-HEX-BLACK', 'asin': 'B0ABCDEFGH', 'qty': 2,
                  'title': 'Hexagon Stand for PS5 Slim, Black', 'variant': 'Slim disk Hex stand · BLACK'}]}
FK = {'awb': synth.FK_AWB, 'order': synth.FK_ORDER, 'channel': 'Flipkart', 'cod': True,
      'items': [{'sku': 'PS5-PRO-STAND-DPURPLE-01', 'qty': 3, 'title': 'Stand for PS5 Pro',
                 'variant': 'Pro stand · DARK PURPLE'}]}


def check(page, code):
    page.fill('#awb', code)
    page.click('#f button')


# ---------- converter ----------

def test_converter_upload(page, server):
    page.goto(server.url + '/')
    expect(page.locator('#go')).to_be_disabled()
    page.set_input_files('#f', files=[{'name': 'mixed.pdf', 'mimeType': 'application/pdf', 'buffer': synth.mixed_pdf()}])
    expect(page.locator('#fl')).to_have_text('mixed.pdf')
    page.click('#go')
    link = page.locator('a.open')
    expect(link).to_be_visible()
    # stats
    expect(page.locator('#pr')).to_have_text('🖨️ Print 2 labels + 2 invoices')
    page.get_by_text('Label only', exact=True).click()
    expect(page.locator('#pr')).to_have_text('🖨️ Print 2 labels only')
    expect(page.locator('#out')).to_contain_text('1 page(s) were not recognised as a label')
    expect(page.locator('#out')).to_contain_text('No product photo yet for: PS5-DISC-STAND-WHITE')
    # records with variants
    items = page.locator('#out ol li')
    expect(items).to_have_count(2)
    expect(items.nth(0)).to_contain_text(f'Amazon · AWB {synth.AMZ_AWB} · {synth.AMZ_ORDER}')
    expect(items.nth(0)).to_contain_text('2× Slim disk Hex stand · BLACK · 1× Disc stand · WHITE')
    expect(items.nth(1)).to_contain_text(f'Flipkart · AWB {synth.FK_AWB} · {synth.FK_ORDER}')
    expect(items.nth(1)).to_contain_text('3× Pro stand · DARK PURPLE')
    # the 4x6 PDF link
    href = link.get_attribute('href')
    r = page.request.get(f'{server.url}/{href}')
    assert r.status == 200 and r.headers['content-type'] == 'application/pdf' and r.body().startswith(b'%PDF')
    # printing goes nowhere in tests: the error is shown, not swallowed
    page.click('#pr')
    expect(page.locator('#prs')).to_contain_text('Print failed: Printer: cannot reach the print server',
                                                  timeout=40000)
    # the labels are now in Pack Check
    page.goto(server.url + '/scan')
    check(page, synth.FK_AWB)
    expect(page.locator('#banner')).to_have_text('✓ Flipkart order')


def test_converter_print_selected_labels(page, server):
    page.goto(server.url + '/')
    page.set_input_files('#f', files=[{'name': 'mixed.pdf', 'mimeType': 'application/pdf', 'buffer': synth.mixed_pdf()}])
    page.click('#go')
    pr, picks = page.locator('#pr'), page.locator('.pick')
    expect(picks).to_have_count(2)
    expect(pr).to_have_text('🖨️ Print 2 labels + 2 invoices')
    picks.nth(0).uncheck()
    expect(pr).to_have_text('🖨️ Print 1 label + 1 invoice')
    page.get_by_text('Label only', exact=True).click()
    expect(pr).to_have_text('🖨️ Print 1 label only')
    page.get_by_text('Label + invoice', exact=True).click()
    page.click('#all')  # some unticked -> "Tick all"
    expect(pr).to_have_text('🖨️ Print 2 labels + 2 invoices')
    page.click('#all')  # all ticked -> "Untick all"
    expect(pr).to_be_disabled()
    expect(pr).to_have_text('Tick at least one order')
    page.locator('ol.sel label').nth(1).click()  # tapping the order text ticks it too
    expect(pr).to_have_text('🖨️ Print 1 label + 1 invoice')
    sent = []
    page.route('**/api/print', lambda r: (sent.append(r.request.post_data), r.fulfill(json={'job': 3, 'pages': 2})))
    pr.click()
    expect(page.locator('#prs')).to_contain_text('Sent 2 page(s) to the printer (job 3)')
    assert 'name="labels"\r\n\r\n1\r\n' in sent[0] and 'name="invoices"\r\n\r\ntrue' in sent[0]


def test_converter_print_stays_disabled_while_sending(page, server):
    page.goto(server.url + '/')
    page.set_input_files('#f', files=[{'name': 'mixed.pdf', 'mimeType': 'application/pdf', 'buffer': synth.mixed_pdf()}])
    page.click('#go')
    pr = page.locator('#pr')
    expect(pr).to_be_enabled()
    held = []
    page.route('**/api/print', lambda r: held.append(r))
    pr.click()
    expect(pr).to_be_disabled()
    page.locator('.pick').nth(0).uncheck()  # changing the selection must not re-enable Print mid-send
    page.get_by_text('Label only', exact=True).click()
    expect(pr).to_be_disabled()
    held[0].fulfill(json={'job': 1, 'pages': 3})
    expect(page.locator('#prs')).to_contain_text('Sent 3 page(s)')
    expect(pr).to_be_enabled()
    expect(pr).to_have_text('🖨️ Print 1 label only')


def test_converter_invoice_only_batch_is_printable(page, server):
    page.route('**/api/convert', lambda r: r.fulfill(json={
        'pdf': 'out/x.pdf', 'stats': {'labels': 0, 'invoices': 2, 'other': 0, 'pages': 2, 'files': 1},
        'missing_images': [], 'no_awb': 0, 'records': []}))
    page.goto(server.url + '/')
    page.set_input_files('#f', files=[{'name': 'a.pdf', 'mimeType': 'application/pdf', 'buffer': synth.unknown_pdf()}])
    page.click('#go')
    expect(page.locator('#pr')).to_be_enabled()
    page.get_by_text('Label only', exact=True).click()
    expect(page.locator('#pr')).to_be_disabled()


def test_converter_invoice_only(page, server):
    page.goto(server.url + '/')
    page.set_input_files('#f', files=[{'name': 'mixed.pdf', 'mimeType': 'application/pdf', 'buffer': synth.mixed_pdf()}])
    page.click('#go')
    pr = page.locator('#pr')
    expect(pr).to_have_text('🖨️ Print 2 labels + 2 invoices')
    page.get_by_text('Invoice only', exact=True).click()
    expect(page.locator('#w-invoices')).to_be_checked()
    expect(pr).to_have_text('🖨️ Print 2 invoices only')
    page.locator('.pick').nth(0).uncheck()
    expect(pr).to_have_text('🖨️ Print 1 invoice only')
    sent = []
    page.route('**/api/print', lambda r: (sent.append(r.request.post_data), r.fulfill(json={'job': 4, 'pages': 1})))
    pr.click()
    expect(page.locator('#prs')).to_contain_text('Sent 1 page(s) to the printer (job 4)')
    body = sent[0]
    assert 'name="invoices"\r\n\r\ntrue' in body and 'name="print_labels"\r\n\r\nfalse' in body
    assert 'name="labels"\r\n\r\n1\r\n' in body


def test_converter_invoice_only_without_invoices_disabled(page, server):
    page.route('**/api/convert', lambda r: r.fulfill(json={
        'pdf': 'out/x.pdf', 'stats': {'labels': 1, 'invoices': 0, 'other': 0, 'pages': 1, 'files': 1},
        'missing_images': [], 'no_awb': 0,
        'records': [{'awb': '1', 'order': 'o', 'channel': 'Amazon', 'invoices': 0, 'items': []}]}))
    page.goto(server.url + '/')
    page.set_input_files('#f', files=[{'name': 'a.pdf', 'mimeType': 'application/pdf', 'buffer': synth.unknown_pdf()}])
    page.click('#go')
    page.get_by_text('Invoice only', exact=True).click()
    expect(page.locator('#pr')).to_be_disabled()
    expect(page.locator('#pr')).to_have_text('No invoices for these orders')


def test_converter_same_print_twice_asks_first(page, server):
    page.goto(server.url + '/')
    page.set_input_files('#f', files=[{'name': 'mixed.pdf', 'mimeType': 'application/pdf', 'buffer': synth.mixed_pdf()}])
    page.click('#go')
    pr, prs = page.locator('#pr'), page.locator('#prs')
    sent = []
    page.route('**/api/print', lambda r: (sent.append(r.request.post_data),
                                          r.fulfill(json={'job': len(sent), 'pages': 4})))
    pr.click()
    expect(prs).to_contain_text('(job 1)')
    expect(pr).to_have_text('🖨️ Print 2 labels + 2 invoices')
    # misclick: same thing again -> asks, sends nothing
    pr.click()
    expect(pr).to_have_text('⚠️ Already printed. Tap again to print the same again')
    expect(pr).to_have_class('pr again')
    assert len(sent) == 1
    # confirm -> prints
    pr.click()
    expect(prs).to_contain_text('(job 2)')
    assert len(sent) == 2
    # asking again, then a change cancels the prompt and the changed print goes straight out
    pr.click()
    expect(pr).to_have_class('pr again')
    page.locator('.pick').nth(0).uncheck()
    expect(pr).to_have_text('🖨️ Print 1 label + 1 invoice')
    pr.click()
    expect(prs).to_contain_text('(job 3)')
    assert len(sent) == 3
    # same as that one -> asks again
    pr.click()
    expect(pr).to_have_class('pr again')
    page.get_by_text('Label only', exact=True).click()
    pr.click()
    expect(prs).to_contain_text('(job 4)')


def test_converter_failed_print_is_not_a_repeat(page, server):
    page.goto(server.url + '/')
    page.set_input_files('#f', files=[{'name': 'mixed.pdf', 'mimeType': 'application/pdf', 'buffer': synth.mixed_pdf()}])
    page.click('#go')
    pr = page.locator('#pr')
    page.route('**/api/print', lambda r: r.fulfill(status=502, json={'detail': 'Printer: offline'}))
    pr.click()
    expect(page.locator('#prs')).to_contain_text('Print failed: Printer: offline')
    page.unroute('**/api/print')
    sent = []
    page.route('**/api/print', lambda r: (sent.append(1), r.fulfill(json={'job': 9, 'pages': 4})))
    pr.click()  # retry after a failure prints straight away
    expect(page.locator('#prs')).to_contain_text('(job 9)')
    assert sent == [1]


def test_converter_printer_status_followed_until_ready(page, server):
    states = [{'ready': True, 'printing': False, 'message': 'ready'},
              {'ready': True, 'printing': True, 'message': 'printing'},
              {'ready': True, 'printing': False, 'message': 'ready'}]
    page.route('**/api/printer', lambda r: r.fulfill(json=states.pop(0) if len(states) > 1 else states[0]))
    page.route('**/api/print', lambda r: r.fulfill(json={'job': None, 'pages': 4}))
    page.goto(server.url + '/')
    page.set_input_files('#f', files=[{'name': 'mixed.pdf', 'mimeType': 'application/pdf', 'buffer': synth.mixed_pdf()}])
    page.click('#go')
    pst = page.locator('#pst')
    expect(pst).to_have_text('Printer: ready')
    page.locator('#pr').click()
    expect(pst).to_have_text('Printer: printing')
    expect(pst).to_have_text('Printer: ready', timeout=8000)  # polled again after 3 s


def test_converter_rejects_non_pdf(page, server):
    page.goto(server.url + '/')
    page.set_input_files('#f', files=[{'name': 'x.pdf', 'mimeType': 'application/pdf', 'buffer': b'not a pdf'}])
    page.click('#go')
    expect(page.locator('#out .err')).to_have_text('Failed: x.pdf is not a PDF')


def test_converter_escapes_server_values(page, server):
    """convert.html already escapes; prove it with hostile values in the API response."""
    page.route('**/api/convert', lambda r: r.fulfill(json={
        'pdf': 'out/x.pdf', 'stats': {'labels': 1, 'invoices': 0, 'other': 0, 'pages': 1, 'files': 1},
        'missing_images': [XSS], 'no_awb': 0,
        'records': [{'awb': XSS, 'order': XSS, 'channel': XSS, 'items': [XSS]}]}))
    page.goto(server.url + '/')
    page.set_input_files('#f', files=[{'name': 'a.pdf', 'mimeType': 'application/pdf', 'buffer': synth.unknown_pdf()}])
    page.click('#go')
    expect(page.locator('#out ol li')).to_contain_text(XSS)
    expect(page.locator('#out img')).to_have_count(0)
    assert page.evaluate('window.__xss') is None


# ---------- Pack Check (manual AWB form) ----------

def test_scan_shows_product_qty_variant(page, server):
    seed(server, {synth.AMZ_AWB: AMZ, synth.FK_AWB: FK},
         {synth.AMZ_AWB: {'shipby': '2026-12-16'}}, images=['SKU-PS5-SLIM-HEX-BLACK'])
    page.clock.set_fixed_time('2026-12-16T10:00:00')
    page.goto(server.url + '/scan')
    check(page, synth.AMZ_AWB)
    expect(page.locator('#banner')).to_have_text('✓ Amazon order')
    expect(page.locator('#banner')).to_have_class('ok')
    expect(page.locator('#res .q')).to_have_text('× 2')
    expect(page.locator('#res .t')).to_have_text('Slim disk Hex stand · BLACK')
    expect(page.locator('#res')).to_contain_text('Hexagon Stand for PS5 Slim, Black')
    expect(page.locator('#res')).to_contain_text('SKU-PS5-SLIM-HEX-BLACK')
    expect(page.locator('#res')).to_contain_text(f'Order {synth.AMZ_ORDER} · AWB {synth.AMZ_AWB}')
    expect(page.locator('#disp')).to_have_text('🚚 Dispatch: TODAY')
    img = page.locator('#res img')
    expect(img).to_have_attribute('src', 'img/SKU-PS5-SLIM-HEX-BLACK.jpg')
    page.wait_for_function("document.querySelector('#res img').naturalWidth > 0")
    # by Flipkart order id; no photo yet -> "Add product photo"
    check(page, synth.FK_ORDER)
    expect(page.locator('#banner')).to_have_text('✓ Flipkart order')
    expect(page.locator('#res .q')).to_have_text('× 3')
    expect(page.locator('#res .t')).to_have_text('Pro stand · DARK PURPLE')
    expect(page.locator('#res')).to_contain_text('COD')
    expect(page.locator('#res label.add')).to_contain_text('Add product photo')
    expect(page.locator('#res label.add input')).to_have_attribute('data-sku', 'PS5-PRO-STAND-DPURPLE-01')


def test_scan_repeat_warning(page, server):
    seed(server, {synth.AMZ_AWB: AMZ})
    page.goto(server.url + '/scan')
    check(page, synth.AMZ_AWB)
    expect(page.locator('#banner')).to_have_text('✓ Amazon order')
    check(page, synth.AMZ_AWB)
    expect(page.locator('#banner')).to_contain_text('ALREADY SCANNED')
    expect(page.locator('#banner')).to_have_class('done')


def test_scan_cancelled_warning(page, server):
    seed(server, {synth.FK_AWB: FK}, {synth.FK_ORDER: {'cancelled': True}})
    page.goto(server.url + '/scan')
    check(page, synth.FK_AWB)
    expect(page.locator('#banner')).to_have_text("❌ ORDER CANCELLED — DON'T SHIP")
    expect(page.locator('#banner')).to_have_class('bad')


def test_scan_not_found(page, server):
    seed(server, {synth.AMZ_AWB: AMZ})
    page.goto(server.url + '/scan')
    check(page, '999999999999')
    expect(page.locator('#banner')).to_have_text('NOT FOUND')
    expect(page.locator('#res')).to_contain_text('999999999999')


def test_scan_escapes_parsed_text(page, server):
    """Item text comes from parsed PDFs: it must render as text and never run."""
    sku = "X');window.__xss=1;//"
    seed(server, {'111111111111': {'awb': '111111111111', 'order': XSS, 'channel': XSS, 'cod': False,
                                    'items': [{'sku': sku, 'qty': XSS, 'title': XSS, 'variant': '<b>bold</b>'}]}},
         {'111111111111': {'shipby': XSS}})
    page.goto(server.url + '/scan')
    check(page, '111111111111')
    res = page.locator('#res')
    expect(page.locator('#res .t')).to_have_text('<b>bold</b>')
    expect(res).to_contain_text(XSS)
    expect(res).to_contain_text(sku)
    expect(page.locator('#res img')).to_have_count(0)
    expect(page.locator('#res b')).to_have_count(0)
    expect(page.locator('#res label.add input')).to_have_attribute('data-sku', sku)
    # typed / scanned codes are escaped too
    check(page, XSS)
    expect(page.locator('#banner')).to_have_text('NOT FOUND')
    expect(res).to_contain_text(XSS)
    expect(page.locator('#res img')).to_have_count(0)
    page.wait_for_timeout(300)
    assert page.evaluate('window.__xss') is None


def test_converter_shows_printer_status(page, server):
    page.route('**/api/printer', lambda r: r.fulfill(json={'ready': False, 'printing': False,
                                                            'message': f'out of labels {XSS}'}))
    page.goto(server.url + '/')
    page.set_input_files('#f', files=[{'name': 'mixed.pdf', 'mimeType': 'application/pdf', 'buffer': synth.mixed_pdf()}])
    page.click('#go')
    pst = page.locator('#pst')
    expect(pst).to_have_text(f'Printer: out of labels {XSS}')  # text only, never markup
    expect(pst).to_have_class('warn')
    expect(page.locator('#out img')).to_have_count(0)
    expect(page.locator('#pr')).to_be_enabled()  # status is advisory: Print still works


def test_converter_hides_unknown_printer_status(page, server):
    page.goto(server.url + '/')  # PRINTER_URI is ipp:// here: no status to show
    page.set_input_files('#f', files=[{'name': 'mixed.pdf', 'mimeType': 'application/pdf', 'buffer': synth.mixed_pdf()}])
    page.click('#go')
    expect(page.locator('#pr')).to_be_enabled()
    expect(page.locator('#pst')).to_be_hidden()


def test_unprinted_list(page, server):
    day = time.strftime('%Y-%m-%d', time.localtime(time.time() + 2 * 86400))
    o = {'channel': 'Amazon', 'mkt': 'Unshipped', 'shipby': day, 'order_items': [{'sku': 'S', 'qty': 1, 'title': XSS}]}
    seed(server, {synth.AMZ_AWB: AMZ}, {'orders': {synth.AMZ_ORDER: o, 'OTHER-ORDER': o, XSS: {**o, 'cancelled': True}}})
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
    page.goto(server.url + '/')
    up = page.locator('#up')
    expect(up.locator('h2')).to_contain_text('Labels to print (2)')
    row = up.locator('.o', has_text='OTHER-ORDER')
    expect(row).to_contain_text('Label not uploaded yet')
    expect(row).to_contain_text(XSS)  # text only, never markup
    expect(up.locator('img')).to_have_count(0)
    row.locator('.cp').click()
    expect(row.locator('.cp')).to_have_text('Copied ✓')
    assert page.evaluate('navigator.clipboard.readText()') == 'OTHER-ORDER'
    expect(up.locator('.o', has_text=synth.AMZ_ORDER)).to_contain_text('upload it again to print')


def test_unprinted_print_button(page, server):
    page.goto(server.url + '/')
    expect(page.locator('#up h2')).to_have_text('✅ All labels printed')
    day = time.strftime('%Y-%m-%d', time.localtime(time.time() + 86400))
    seed(server, {}, {'orders': {synth.FK_ORDER: {'channel': 'Flipkart', 'mkt': 'APPROVED', 'shipby': day}}})
    page.set_input_files('#f', files=[{'name': 'mixed.pdf', 'mimeType': 'application/pdf', 'buffer': synth.mixed_pdf()}])
    page.click('#go')
    btn = page.locator('#up .go1')  # the list refreshes after converting
    expect(btn).to_have_count(1)
    sent = []
    page.route('**/api/print', lambda r: (sent.append(r.request.post_data), r.fulfill(json={'job': 1, 'pages': 2})))
    btn.click()
    expect(btn).to_have_text('Sent ✓')
    assert len(sent) == 1 and 'name="labels"\r\n\r\n1\r\n' in sent[0]


def test_unprinted_print_failure_keeps_the_row(page, server):
    day = time.strftime('%Y-%m-%d', time.localtime(time.time() + 86400))
    o = {'channel': 'Flipkart', 'mkt': 'APPROVED', 'shipby': day}
    seed(server, {}, {'orders': {synth.AMZ_ORDER: o, synth.FK_ORDER: o}})
    page.goto(server.url + '/')
    page.set_input_files('#f', files=[{'name': 'mixed.pdf', 'mimeType': 'application/pdf', 'buffer': synth.mixed_pdf()}])
    page.click('#go')
    expect(page.locator('#up .go1')).to_have_count(2)
    page.route('**/api/print', lambda r: r.fulfill(status=502, json={'detail': 'Printer: offline'}))
    row = page.locator('#up .o', has_text=synth.FK_ORDER)
    row.locator('.go1').click()
    expect(row.locator('.err')).to_have_text('Print failed: Printer: offline')
    expect(row.locator('.go1')).to_be_enabled()
    expect(page.locator('#up .err', has_text='Print failed')).to_have_count(1)
