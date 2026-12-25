"""app/main.py through FastAPI's TestClient, with DATA in a temp dir and no real printer."""
import importlib
import io
import json
import os
import sys
import time

import fitz
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image

import synth

DAY = 86400


@pytest.fixture
def app(tmp_path, monkeypatch):
    """Fresh `main` module bound to tmp_path as DATA."""
    monkeypatch.setenv('DATA', str(tmp_path))
    monkeypatch.setenv('PRINTER_URI', 'ipp://127.0.0.1:9/printers/none')
    main = importlib.reload(sys.modules['main']) if 'main' in sys.modules else importlib.import_module('main')
    assert main.DATA == tmp_path
    import printer

    def no_printer(*a, **kw):
        raise AssertionError('tests must not reach a printer')
    monkeypatch.setattr(printer, 'send', no_printer)
    main.client = TestClient(main.app)
    return main


def upload(app, *files):
    return app.client.post('/api/convert', files=[('files', (n, b, 'application/pdf')) for n, b in files])


def png(w, h, color=(200, 30, 30)):
    buf = io.BytesIO()
    Image.new('RGB', (w, h), color).save(buf, 'PNG')
    return buf.getvalue()


# ---------- pages ----------

def test_pages_served(app):
    for path in ('/', '/convert'):
        r = app.client.get(path)
        assert r.status_code == 200 and 'PDF → 4×6 labels' in r.text
    r = app.client.get('/scan')
    assert r.status_code == 200 and '<title>Pack Check</title>' in r.text
    assert r.headers['cache-control'] == 'no-cache'


# ---------- /api/convert ----------

def test_convert_rejects_non_pdf(app):
    r = upload(app, ('notes.txt', b'hello'))
    assert r.status_code == 400 and r.json()['detail'] == 'notes.txt is not a PDF'


def test_convert_rejects_broken_pdf(app):
    r = upload(app, ('broken.pdf', b'%PDF-1.7 garbage'))
    assert r.status_code == 400 and r.json()['detail'].startswith('broken.pdf: could not read')


def test_convert_writes_store_and_pdf(app):
    r = upload(app, ('mixed.pdf', synth.mixed_pdf()))
    assert r.status_code == 200, r.text
    j = r.json()
    assert j['stats'] == {'labels': 2, 'invoices': 2, 'other': 1, 'pages': 4, 'files': 1}
    assert j['no_awb'] == 0
    assert j['missing_images'] == sorted(['SKU-PS5-SLIM-HEX-BLACK', 'PS5-DISC-STAND-WHITE', 'PS5-PRO-STAND-DPURPLE-01'])
    assert j['records'] == [
        {'awb': synth.AMZ_AWB, 'order': synth.AMZ_ORDER, 'channel': 'Amazon', 'ship_date': '', 'invoices': 1,
         'items': ['2× Slim disk Hex stand · BLACK', '1× Disc stand · WHITE']},
        {'awb': synth.FK_AWB, 'order': synth.FK_ORDER, 'channel': 'Flipkart', 'ship_date': '', 'invoices': 1,
         'items': ['3× Pro stand · DARK PURPLE']}]
    pdf = app.DATA / j['pdf']
    assert j['pdf'].startswith('out/labels-4x6-') and pdf.read_bytes().startswith(b'%PDF')
    assert json.loads(pdf.with_suffix('.json').read_text()) == {
        'kinds': ['label', 'invoice', 'label', 'invoice', 'other'], 'groups': [[0, 1], [2, 3]],
        'awbs': [synth.AMZ_AWB, synth.FK_AWB], 'orders': [synth.AMZ_ORDER, synth.FK_ORDER]}
    store = json.loads(app.STORE.read_text())
    assert set(store) == {synth.AMZ_AWB, synth.FK_AWB}
    assert store[synth.FK_AWB]['cod'] is True and abs(store[synth.FK_AWB]['added'] - time.time()) < 60
    assert [it['sku'] for it in store[synth.AMZ_AWB]['items']] == ['SKU-PS5-SLIM-HEX-BLACK', 'PS5-DISC-STAND-WHITE']
    # the PDF link works
    r = app.client.get('/' + j['pdf'])
    assert r.status_code == 200 and r.headers['content-type'] == 'application/pdf'


def test_convert_several_files_and_no_awb(app):
    import fitz
    doc = fitz.open()
    doc.new_page(width=595, height=842).insert_image(fitz.Rect(40, 40, 340, 490), stream=synth.blank_png())
    r = upload(app, ('a.pdf', synth.mixed_pdf()), ('b.pdf', doc.tobytes()))
    j = r.json()
    assert j['stats'] == {'labels': 3, 'invoices': 2, 'other': 1, 'pages': 5, 'files': 2}
    assert j['no_awb'] == 1  # the barcode-less label
    assert '' not in json.loads(app.STORE.read_text())


def test_convert_prunes_old_records(app):
    now = time.time()
    app.STORE.write_text(json.dumps({
        'OLD': {'awb': 'OLD', 'items': [], 'added': now - 46 * DAY},
        'RECENT': {'awb': 'RECENT', 'items': [], 'added': now - 44 * DAY},
        'UNDATED': {'awb': 'UNDATED', 'items': []}}))
    assert upload(app, ('u.pdf', synth.unknown_pdf())).status_code == 200
    assert set(json.loads(app.STORE.read_text())) == {'RECENT', 'UNDATED'}


def test_convert_deletes_old_out_files(app):
    old = time.time() - 8 * DAY
    keep = time.time() - 6 * DAY
    files = {n: app.OUT / n for n in ('old.pdf', 'old.json', 'new.pdf', 'new.json', 'old.txt')}
    for n, p in files.items():
        p.write_text('x')
        os.utime(p, (old, old) if n.startswith('old') else (keep, keep))
    assert upload(app, ('u.pdf', synth.unknown_pdf())).status_code == 200
    assert not files['old.pdf'].exists() and not files['old.json'].exists()
    assert files['new.pdf'].exists() and files['new.json'].exists()
    assert files['old.txt'].exists()  # only .pdf / .json are cleaned up


# ---------- /api/print ----------

@pytest.fixture
def converted(app):
    return upload(app, ('mixed.pdf', synth.mixed_pdf())).json()['pdf']


@pytest.fixture
def sent(app, monkeypatch):
    import printer
    calls = []

    def fake_send(data, job_name='awb labels', uri=None):
        calls.append({'data': data, 'job_name': job_name})
        return 7
    monkeypatch.setattr(printer, 'send', fake_send)
    return calls


def test_print_missing_pdf(app, sent):
    r = app.client.post('/api/print', data={'pdf': 'out/nope.pdf'})
    assert r.status_code == 404 and sent == []


def test_print_all_pages(app, converted, sent):
    r = app.client.post('/api/print', data={'pdf': converted})
    assert r.status_code == 200 and r.json() == {'job': 7, 'pages': 5}
    [call] = sent
    assert call['job_name'] == converted.split('/')[-1] and call['data'].count(b'CLS\r\n') == 5


def test_print_labels_only_skips_invoices(app, converted, sent, monkeypatch):
    import printer
    seen = []
    real = printer.to_tspl
    monkeypatch.setattr(printer, 'to_tspl',
                        lambda b, pages=None, bold_pages=(): seen.append((pages, bold_pages)) or real(b, pages, bold_pages))
    r = app.client.post('/api/print', data={'pdf': converted, 'invoices': 'false'})
    assert r.status_code == 200 and r.json() == {'job': 7, 'pages': 3}
    assert seen == [({0, 2, 4}, {1, 3})]  # label, label, other; invoices (if printed) get bold text
    assert sent[0]['data'].count(b'CLS\r\n') == 3


def test_print_all_pages_bolds_only_invoices(app, converted, sent, monkeypatch):
    import printer
    seen = []
    real = printer.to_tspl
    monkeypatch.setattr(printer, 'to_tspl',
                        lambda b, pages=None, bold_pages=(): seen.append((pages, bold_pages)) or real(b, pages, bold_pages))
    assert app.client.post('/api/print', data={'pdf': converted}).status_code == 200
    assert seen == [(None, {1, 3})]


@pytest.mark.parametrize('name', ['../awb.json', 'out/../awb.json', 'awb.json', 'labels-4x6-x.pdf', 'out/labels.pdf'])
def test_print_rejects_non_output_names(app, sent, name):
    (app.DATA / 'out' / 'labels.pdf').write_bytes(b'%PDF-1.4')
    r = app.client.post('/api/print', data={'pdf': name})
    assert r.status_code == 404 and sent == []


def test_same_second_conversions_get_separate_files(app, monkeypatch):
    monkeypatch.setattr(app.time, 'time', lambda: 1797000000.0)
    names = []
    for _ in range(2):
        r = upload(app, ('mixed.pdf', synth.mixed_pdf()))
        assert r.status_code == 200
        names.append(r.json()['pdf'])
    assert names[0] != names[1]
    for n in names:
        assert (app.DATA / n).exists() and (app.DATA / n).with_suffix('.json').exists()


@pytest.fixture
def spy_pages(monkeypatch):
    import printer
    seen = []
    real = printer.to_tspl
    monkeypatch.setattr(printer, 'to_tspl',
                        lambda b, pages=None, bold_pages=(): seen.append(pages) or real(b, pages, bold_pages))
    return seen


def test_convert_lists_invoices_per_label(app):
    recs = upload(app, ('mixed.pdf', synth.mixed_pdf())).json()['records']
    assert [r['invoices'] for r in recs] == [1, 1]


@pytest.mark.parametrize('labels,invoices,pages', [
    ('1', 'true', {2, 3}),          # second label + its invoice
    ('1', 'false', {2}),            # second label only
    ('0, 1', 'true', {0, 1, 2, 3}),  # both labels; unrecognised page not part of any label
    ('0', 'false', {0}),
])
def test_print_selected_labels(app, converted, sent, spy_pages, labels, invoices, pages):
    r = app.client.post('/api/print', data={'pdf': converted, 'labels': labels, 'invoices': invoices})
    assert r.status_code == 200 and r.json()['pages'] == len(pages)
    assert spy_pages == [pages] and sent[0]['data'].count(b'CLS\r\n') == len(pages)


@pytest.mark.parametrize('labels', ['2', '-1', 'x', ','])
def test_print_selected_labels_rejects_bad_input(app, converted, sent, labels):
    r = app.client.post('/api/print', data={'pdf': converted, 'labels': labels})
    assert r.status_code == 400 and sent == []


def test_print_selected_needs_kinds_sidecar(app, converted, sent):
    (app.DATA / converted).with_suffix('.json').unlink()
    r = app.client.post('/api/print', data={'pdf': converted, 'labels': '0'})
    assert r.status_code == 409 and sent == []


def invoice_only_pdf():
    import fitz
    doc = fitz.open()
    synth.add_amazon_invoice(doc, synth.AMZ_ORDER, synth.AMZ_ITEMS)
    return doc.tobytes()


def test_invoice_only_file_not_attached_to_previous_files_label(app, sent, spy_pages):
    j = upload(app, ('pair.pdf', synth.amazon_pdf([(synth.AMZ_AWB, synth.AMZ_ORDER, synth.AMZ_ITEMS)])),
               ('inv.pdf', invoice_only_pdf())).json()
    assert [r['invoices'] for r in j['records']] == [1]
    r = app.client.post('/api/print', data={'pdf': j['pdf'], 'labels': '0'})
    assert r.status_code == 200 and spy_pages == [{0, 1}]  # not page 2, the other file's invoice
    # printing everything still includes it
    spy_pages.clear()
    assert app.client.post('/api/print', data={'pdf': j['pdf']}).json()['pages'] == 3


def test_print_selected_needs_groups_in_sidecar(app, converted, sent):
    side = (app.DATA / converted).with_suffix('.json')
    meta = json.loads(side.read_text())
    side.write_text(json.dumps({'kinds': meta['kinds']}))  # sidecar from before per-file groups
    r = app.client.post('/api/print', data={'pdf': converted, 'labels': '0'})
    assert r.status_code == 409 and 'convert it again' in r.json()['detail'] and sent == []
    assert app.client.post('/api/print', data={'pdf': converted}).status_code == 200


@pytest.mark.parametrize('data,pages', [
    ({'print_labels': 'false'}, {1, 3}),                     # every invoice, no labels/unrecognised
    ({'print_labels': 'false', 'labels': '1'}, {3}),         # one order's invoice
    ({'print_labels': 'true', 'invoices': 'false'}, {0, 2, 4}),
])
def test_print_invoice_only(app, converted, sent, spy_pages, data, pages):
    r = app.client.post('/api/print', data={'pdf': converted, **data})
    assert r.status_code == 200 and spy_pages == [pages]


def test_print_nothing_rejected(app, converted, sent):
    r = app.client.post('/api/print', data={'pdf': converted, 'print_labels': 'false', 'invoices': 'false'})
    assert r.status_code == 400 and sent == []


def test_print_invoice_only_for_order_without_invoice(app, sent):
    import fitz
    doc = fitz.open()
    synth.add_amazon_label(doc, synth.AMZ_AWB)
    j = upload(app, ('label.pdf', doc.tobytes())).json()
    r = app.client.post('/api/print', data={'pdf': j['pdf'], 'print_labels': 'false', 'labels': '0'})
    assert r.status_code == 400 and 'no invoices' in r.json()['detail'] and sent == []


def test_label_groups(app):
    assert app.label_groups(['invoice', 'label', 'invoice', 'other', 'label', 'label', 'invoice', 'invoice']) == \
        [[1, 2], [4], [5, 6, 7]]


def test_print_labels_only_needs_kinds_sidecar(app, converted, sent):
    (app.DATA / converted).with_suffix('.json').unlink()
    r = app.client.post('/api/print', data={'pdf': converted, 'invoices': 'false'})
    assert r.status_code == 409 and 'convert it again' in r.json()['detail'] and sent == []
    # printing everything does not need the sidecar
    assert app.client.post('/api/print', data={'pdf': converted}).status_code == 200


def test_print_printer_error_is_502(app, converted, monkeypatch):
    import printer

    def boom(*a, **kw):
        raise RuntimeError('cannot reach the print server on the Pi (refused)')
    monkeypatch.setattr(printer, 'send', boom)
    r = app.client.post('/api/print', data={'pdf': converted})
    assert r.status_code == 502
    assert r.json()['detail'] == 'Printer: cannot reach the print server on the Pi (refused)'


# ---------- path traversal ----------

@pytest.fixture
def secrets(app):
    """Files just outside out/ and img/ that must never be served."""
    import fitz
    doc = fitz.open()
    doc.new_page(width=288, height=432)
    (app.DATA / 'secret.pdf').write_bytes(doc.tobytes())
    (app.DATA / 'secret.jpg').write_bytes(png(4, 4))
    return app


@pytest.mark.parametrize('url', ['/out/..%2Fsecret.pdf', '/out/..%2F..%2Fsecret.pdf', '/out/%2E%2E%2Fsecret.pdf',
                                 '/img/..%2Fsecret.jpg', '/img/%2E%2E%2Fsecret.jpg', '/out/../secret.pdf',
                                 '/..%2Fmain.py', '/main.py', '/labels.py'])
def test_traversal_http(secrets, url):
    assert secrets.client.get(url).status_code == 404


def test_traversal_handlers_stay_in_their_dir(secrets):
    app = secrets
    for fn, name in ((app.out_pdf, '../secret.pdf'), (app.out_pdf, '/etc/passwd'),
                     (app.img, '../secret.jpg'), (app.img, '../../../etc/passwd')):
        with pytest.raises(HTTPException) as e:
            fn(name)
        assert e.value.status_code == 404
    # the basename is looked up inside out/ only
    (app.OUT / 'secret.pdf').write_bytes((app.DATA / 'secret.pdf').read_bytes())
    assert app.out_pdf('../secret.pdf').path == app.OUT / 'secret.pdf'


def test_traversal_print(secrets, sent):
    app = secrets
    for name in ('../secret.pdf', '../../secret.pdf', str(app.DATA / 'secret.pdf')):
        r = app.client.post('/api/print', data={'pdf': name})
        assert r.status_code == 404
    assert sent == []


# ---------- /api/image + image_for ----------

def test_api_image_resizes_and_sanitises(app):
    r = app.client.post('/api/image', data={'sku': '../../evil sku/1?.x'},
                        files={'file': ('p.png', png(2000, 1000), 'image/png')})
    assert r.status_code == 200
    assert r.json() == {'ok': True, 'image': 'img/______evil_sku_1__x.jpg'}
    saved = app.IMG / '______evil_sku_1__x.jpg'
    assert list(app.IMG.iterdir()) == [saved]
    im = Image.open(saved)
    assert im.format == 'JPEG' and im.size == (800, 400)
    small = app.client.post('/api/image', data={'sku': 'SMALL'}, files={'file': ('p.png', png(300, 200), 'image/png')})
    assert small.status_code == 200 and Image.open(app.IMG / 'SMALL.jpg').size == (300, 200)  # never upscaled


def test_image_for(app):
    for n in ('PS5-HEX-BLACK', 'PS5-HEX', 'A_B', 'ABC-01'):
        (app.IMG / f'{n}.jpg').write_bytes(png(2, 2))
    assert app.image_for('PS5-HEX-BLACK') == 'img/PS5-HEX-BLACK.jpg'  # exact
    assert app.image_for('PS5-HEX-BLACK-01') == 'img/PS5-HEX-BLACK.jpg'  # Flipkart -01 suffix, longest prefix
    assert app.image_for('PS5-HEX-WHITE') == 'img/PS5-HEX.jpg'
    assert app.image_for('A/B') == 'img/A_B.jpg'  # sanitised the same way as uploads
    assert app.image_for('ABC') == 'img/ABC-01.jpg'  # known SKU extends this one
    assert app.image_for('XYZ') == ''


# ---------- /data.json ----------

def test_data_json_merges_enrich(app):
    (app.IMG / 'SKU-1.jpg').write_bytes(png(2, 2))
    app.STORE.write_text(json.dumps({
        '111': {'awb': '111', 'order': 'ORD-1', 'channel': 'Amazon', 'cod': None,
                'items': [{'sku': 'SKU-1-01', 'qty': 1}]},
        '222': {'awb': '222', 'order': 'ORD-2', 'channel': 'Flipkart', 'cod': False,
                'items': [{'sku': 'NOPE', 'qty': 2}]},
        '333': {'awb': '333', 'order': 'ORD-3', 'items': []}}))
    app.ENRICH.write_text(json.dumps({
        '111': {'shipby': '2026-12-16', 'cod': False},
        'ORD-1': {'cod': True},  # order id wins over AWB
        'ORD-2': {'cancelled': True}}))
    r = app.client.get('/data.json')
    assert r.status_code == 200 and r.headers['cache-control'] == 'no-store'
    awb = r.json()['awb']
    assert awb['111']['shipby'] == '2026-12-16' and awb['111']['cod'] is True
    assert awb['111']['items'][0]['image'] == 'img/SKU-1.jpg'
    assert awb['222']['cancelled'] is True and awb['222']['items'][0]['image'] == ''
    assert 'cancelled' not in awb['333'] and 'shipby' not in awb['333']
    assert r.json()['built'].endswith('UTC')


def test_data_json_without_files(app):
    r = app.client.get('/data.json')
    assert r.status_code == 200 and r.json()['awb'] == {}


def test_printer_status_unknown_without_bridge(app):
    assert app.client.get('/api/printer').json() == {'ready': None, 'printing': False, 'message': ''}


def test_printer_status_from_bridge(app, monkeypatch):
    import printer
    monkeypatch.setattr(printer, 'status', lambda: {'ready': False, 'printing': False, 'message': 'out of labels'})
    assert app.client.get('/api/printer').json() == {'ready': False, 'printing': False, 'message': 'out of labels'}

    def down():
        raise RuntimeError('printer bridge not running')
    monkeypatch.setattr(printer, 'status', down)
    r = app.client.get('/api/printer')
    assert r.status_code == 200 and r.json() == {'ready': False, 'printing': False, 'message': 'printer bridge not running'}


# ---------- /api/unprinted ----------

DAY_MS = DAY * 1000


def day(n):
    return time.strftime('%Y-%m-%d', time.gmtime(time.time() + n * DAY))


def unprinted(app, orders, store=None, prints=(), scans=()):
    app.ENRICH.write_text(json.dumps({'updated': 5, 'orders': orders}))
    app.STORE.write_text(json.dumps(store or {}))
    app.PRINTS.write_text(''.join(json.dumps(x) + '\n' for x in prints))
    app.SCANS.write_text(''.join(json.dumps(x) + '\n' for x in scans))
    r = app.client.get('/api/unprinted')
    assert r.status_code == 200 and r.headers['cache-control'] == 'no-store'
    return r.json()['orders']


def test_unprinted_lists_only_open_orders_by_dispatch(app):
    o = {'channel': 'Amazon', 'mkt': 'Shipped · PendingPickUp', 'shipby': day(3),
         'order_items': [{'sku': 'S', 'qty': 2, 'title': 'T'}]}
    got = unprinted(app, {
        'LATE': o, 'SOON': {**o, 'shipby': day(1), 'cod': True}, 'GONE': {**o, 'dispatched': True},
        'DELIVERED': {**o, 'delivered': True}, 'CANCELLED': {**o, 'cancelled': True}, 'PLAN-ONLY': {'print': []},
        'UNPAID': {**o, 'mkt': 'Pending'}, 'OLD': {**o, 'shipby': day(-20)}})
    assert [x['order'] for x in got] == ['SOON', 'LATE']
    assert got[0]['cod'] is True and got[0]['label'] == 'upload' and got[0]['pdf'] == ''
    assert got[0]['items'] == [{'sku': 'S', 'qty': 2, 'title': 'T', 'image': ''}]


def test_unprinted_label_states(app):
    now = time.time()
    o = {'channel': 'Amazon', 'mkt': 'Unshipped', 'shipby': day(2)}
    ids = ('UPLOADED', 'PRINTED', 'INVOICE-ONLY', 'PACKED', 'BEFORE-LOG')
    store = {i: {'awb': i, 'order': 'O-' + i, 'added': now - (9 * DAY if i == 'BEFORE-LOG' else 60)} for i in ids}
    got = unprinted(app, {'O-' + i: o for i in ids} | {'O-PACKED-BY-ID': o}, store,
                    prints=[{'ts': (now - 2 * DAY) * 1000, 'what': 'both', 'awbs': ['PRINTED']},
                            {'ts': now * 1000, 'what': 'invoices', 'awbs': ['INVOICE-ONLY']}],
                    scans=[{'awb': 'PACKED', 'status': 'packed', 'ts': now * 1000},
                           {'order': 'O-PACKED-BY-ID', 'status': 'packed', 'ts': now * 1000}])
    assert {x['order']: x['label'] for x in got} == {'O-UPLOADED': 'print', 'O-INVOICE-ONLY': 'print'}


def test_unprinted_reopened_order_ignores_first_shipment(app):
    now = time.time()
    o = {'channel': 'Flipkart', 'mkt': 'APPROVED / RETURN_REQUESTED', 'shipby': day(1)}
    store = {'1': {'awb': '1', 'order': 'OD1', 'added': now - 18 * DAY}}
    scans = [{'awb': '1', 'order': 'OD1', 'status': 'packed', 'ts': (now - 17 * DAY) * 1000}]
    assert unprinted(app, {'OD1': o}, store, scans=scans) == []
    got = unprinted(app, {'OD1': {**o, 'reopened': True}}, store, scans=scans)
    assert [(x['order'], x['label'], x['reopened']) for x in got] == [('OD1', 'upload', True)]


def test_unprinted_3d_print_state(app):
    o = {'channel': 'Amazon', 'mkt': 'Unshipped', 'shipby': day(2)}
    plate = lambda s: {'p': 'P1', 'status': s, 'day': 'Fri 25 Dec', 'time': '8 PM'}
    got = {x['order']: x for x in unprinted(app, {
        'A': {**o, 'print': [plate('done')]}, 'B': {**o, 'print': [plate('done'), plate('printing'), plate('planned')]},
        'C': {**o, 'ready_stock': True}, 'D': o})}
    assert [got[k]['ready'] for k in 'ABCD'] == [True, False, True, False]
    assert got['B']['printing'] and got['B']['plates_left'] == 2 and got['B']['last_plate'] == 'Fri 25 Dec, 8 PM'


def test_unprinted_gives_the_print_job_for_the_label(app, sent, spy_pages):
    name = upload(app, ('mixed.pdf', synth.mixed_pdf())).json()['pdf'].split('/')[1]
    o = {'mkt': 'Unshipped', 'shipby': day(2)}
    app.PRINTS.write_text('{"ts": 1, "awbs": []}\n')  # the print log starts before this upload
    app.ENRICH.write_text(json.dumps({'orders': {synth.AMZ_ORDER: o, synth.FK_ORDER: {**o, 'shipby': day(3)}}}))
    got = app.client.get('/api/unprinted').json()['orders']
    assert [(x['order'], x['pdf'], x['idx']) for x in got] == [(synth.AMZ_ORDER, name, 0), (synth.FK_ORDER, name, 1)]
    r = app.client.post('/api/print', data={'pdf': got[1]['pdf'], 'labels': got[1]['idx']})
    assert r.status_code == 200 and spy_pages == [{2, 3}]
    left = app.client.get('/api/unprinted').json()['orders']
    assert [x['order'] for x in left] == [synth.AMZ_ORDER]


def test_unprinted_keeps_a_label_uploaded_before_the_first_print(app, sent, spy_pages):
    upload(app, ('mixed.pdf', synth.mixed_pdf()))
    o = {'mkt': 'Unshipped', 'shipby': day(2)}
    app.ENRICH.write_text(json.dumps({'orders': {synth.AMZ_ORDER: o, synth.FK_ORDER: o}}))
    got = {x['order']: x for x in app.client.get('/api/unprinted').json()['orders']}
    app.client.post('/api/print', data={'pdf': got[synth.AMZ_ORDER]['pdf'], 'labels': got[synth.AMZ_ORDER]['idx']})
    assert [x['order'] for x in app.client.get('/api/unprinted').json()['orders']] == [synth.FK_ORDER]


def test_unprinted_hides_flipkart_until_its_label_can_be_made(app):
    now = time.time()
    o = {'channel': 'Flipkart', 'mkt': 'APPROVED', 'shipby': day(1)}
    got = unprinted(app, {'EARLY': {**o, 'label_from': now + 3600}, 'OPEN': {**o, 'label_from': now - 3600},
                          'UNKNOWN': o, 'HAS-LABEL': {**o, 'label_from': now + 3600}},
                    {'1': {'awb': '1', 'order': 'HAS-LABEL', 'added': now, 'logged': True}})
    assert {x['order'] for x in got} == {'OPEN', 'UNKNOWN', 'HAS-LABEL'}


def test_unprinted_drops_a_printed_label_with_an_unreadable_awb(app, sent, spy_pages):
    doc = fitz.open()
    synth.add_amazon_label(doc, 'NOT-AN-AWB')
    synth.add_amazon_invoice(doc, synth.AMZ_ORDER, synth.AMZ_ITEMS)
    j = upload(app, ('odd.pdf', doc.tobytes())).json()
    assert j['no_awb'] == 1
    app.ENRICH.write_text(json.dumps({'orders': {synth.AMZ_ORDER: {'mkt': 'Unshipped', 'shipby': day(2)}}}))
    left = lambda: [x['order'] for x in app.client.get('/api/unprinted').json()['orders']]
    assert left() == [synth.AMZ_ORDER]
    app.client.post('/api/print', data={'pdf': j['pdf'].split('/')[1], 'print_labels': 'false'})
    assert left() == [synth.AMZ_ORDER]
    app.client.post('/api/print', data={'pdf': j['pdf'].split('/')[1]})
    assert left() == []


def test_unprinted_cancelled_plates_and_missing_sku(app):
    (app.IMG / 'SKU-X.jpg').write_bytes(b'x')
    o = {'mkt': 'Unshipped', 'shipby': day(2), 'order_items': [{'qty': 1, 'title': 'T'}],
         'print': [{'p': 'P1', 'status': 'cancelled'}]}
    got = unprinted(app, {'A': o})[0]
    assert got['ready'] is False and got['items'][0]['image'] == ''


def test_label_pdf_is_the_newest_upload(app, tmp_path):
    for name, age in (('labels-4x6-20261225-100000-ffffff', 60), ('labels-4x6-20261225-100000-000000', 0)):
        (app.OUT / (name + '.pdf')).write_bytes(b'%PDF')
        side = app.OUT / (name + '.json')
        side.write_text(json.dumps({'awbs': ['1'], 'groups': [[0]]}))
        os.utime(side, (time.time() - age,) * 2)
    assert app.label_pdf('1') == ('labels-4x6-20261225-100000-000000.pdf', 0)


def test_status_of_a_reopened_order_ignores_the_first_shipment(app):
    now = time.time()
    unprinted(app, {'OD12345': {'channel': 'Flipkart', 'mkt': 'APPROVED', 'shipby': day(1), 'reopened': True}},
              {'1': {'awb': '1', 'order': 'OD12345', 'added': now - 18 * DAY, 'ship_date': day(-17)}},
              prints=[{'ts': (now - 18 * DAY) * 1000, 'what': 'both', 'awbs': ['1']}],
              scans=[{'awb': '1', 'order': 'OD12345', 'status': 'packed', 'ts': (now - 17 * DAY) * 1000}])
    got = app.client.get('/api/status?q=OD12345').json()['results'][0]
    assert got['packed'] is None and got['label']['uploaded'] is None and got['label']['printed'] is None
    assert got['dispatch'] == day(1)


def test_cancelled_order_state_wins_over_the_awb_entry(app):
    app.STORE.write_text(json.dumps({'1': {'awb': '1', 'order': 'O1', 'items': []}}))
    app.ENRICH.write_text(json.dumps({'1': {'cancelled': True}, 'O1': {'cancelled': False}}))
    assert app.client.get('/data.json').json()['awb']['1']['cancelled'] is False
