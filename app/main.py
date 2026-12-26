"""awb.aswincloud.com: Pack Check scanner + shipping PDF -> 4x6 label converter.
LAN / tailnet only (see nginx/awb.conf)."""
import json, os, re, time, threading
from pathlib import Path
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from labels import convert

DATA = Path(os.environ.get('DATA', '/data'))
STORE, ENRICH = DATA / 'awb.json', DATA / 'enrich.json'
IMG, OUT = DATA / 'img', DATA / 'out'
SCANS = DATA / 'scans.jsonl'
PRINTS = DATA / 'prints.jsonl'
for d in (IMG, OUT):
    d.mkdir(parents=True, exist_ok=True)
STATIC = Path(__file__).parent / 'static'
KEEP_DAYS = 45
lock = threading.Lock()
app = FastAPI(docs_url=None, redoc_url=None)


def load(p, default):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def safe(sku):
    return re.sub(r'[^A-Za-z0-9_-]', '_', sku)


def image_for(sku):
    """img/<SKU>.jpg, else the longest known SKU that is a prefix of this one
    (Flipkart adds -01 etc.), else ''."""
    if not sku:
        return ''
    names = {p.stem: p.name for p in IMG.glob('*.jpg')}
    s = safe(sku)
    if s in names:
        return 'img/' + names[s]
    best = max((k for k in names if s.startswith(k) or k.startswith(s)), key=len, default='')
    return 'img/' + names[best] if best else ''


@app.get('/scan')
def scanner():
    return FileResponse(STATIC / 'index.html', headers={'Cache-Control': 'no-cache'})


@app.get('/')
@app.get('/convert')
def convert_page():
    return FileResponse(STATIC / 'convert.html', headers={'Cache-Control': 'no-cache'})


@app.get('/data.json')
def data():
    store = load(STORE, {})
    orders = enrich_orders()
    out = {}
    for awb, r in store.items():
        r = {**r, **order_fields(orders.get(awb)), **order_fields(orders.get(r.get('order', '')))}
        r['dispatch'] = r.get('ship_date') or r.get('shipby', '')
        for it in r.get('items', []):
            it['image'] = image_for(it['sku'])
        out[awb] = r
    return JSONResponse({'built': time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime()), 'awb': out},
                        headers={'Cache-Control': 'no-store'})


def enrich_orders():
    """enrich.json, written every 30 min by the agent (scripts/awb_enrich.py): {"updated": ts,
    "orders": {order_id: {channel, shipby, cancelled, cod, mkt, dispatched, delivered, print: [...]}}}.
    An older flat {id: fields} file still works."""
    e = load(ENRICH, {})
    return e.get('orders', e) if isinstance(e, dict) else {}


def order_fields(o):
    """The enrich fields the scanner needs, merged into a label record."""
    if not o:
        return {}
    f = {k: o[k] for k in ('shipby', 'cod') if o.get(k) not in (None, '')}
    if 'cancelled' in o:
        f['cancelled'] = bool(o['cancelled'])
    return f


def shipment_start(e):
    """Unix time from which labels, prints and scans belong to the order's current shipment. 0 = all of
    them, except on an order that already shipped once and got a new shipment ('reopened')."""
    if e.get('reopened') and e.get('shipby'):
        return time.mktime(time.strptime(e['shipby'], '%Y-%m-%d')) - 7 * 86400
    return 0


@app.post('/api/convert')
async def api_convert(files: list[UploadFile] = File(...)):
    import fitz
    merged, allrec, kinds, groups = fitz.open(), [], [], []
    stats = {'labels': 0, 'invoices': 0, 'other': 0, 'pages': 0, 'files': 0}
    for f in files:
        b = await f.read()
        if not b.startswith(b'%PDF'):
            raise HTTPException(400, f'{f.filename} is not a PDF')
        try:
            pdf, recs, st = convert(b)
        except Exception as e:
            raise HTTPException(400, f'{f.filename}: could not read ({e})')
        merged.insert_pdf(fitz.open(stream=pdf, filetype='pdf'))
        allrec += recs
        # group per file: an invoice at the start of one upload never joins the previous file's label
        groups += [[len(kinds) + i for i in g] for g in label_groups(st['kinds'])]
        kinds += st['kinds']
        stats['files'] += 1
        for k in ('labels', 'invoices', 'other', 'pages'):
            stats[k] += st[k]
    now = time.time()
    with lock:
        store = load(STORE, {})
        for r in allrec:
            if r['awb']:
                r['added'], r['logged'] = now, True  # logged: its prints are recorded in PRINTS
                store[r['awb']] = r
        store = {k: v for k, v in store.items() if now - v.get('added', now) < KEEP_DAYS * 86400}
        STORE.write_text(json.dumps(store, ensure_ascii=False))
    for p in [*OUT.glob('*.pdf'), *OUT.glob('*.json')]:
        if now - p.stat().st_mtime > 7 * 86400:
            p.unlink()
    # Unique per conversion and never overwritten, so a PDF and its page-kinds sidecar
    # always belong together (two conversions in the same second used to collide).
    name = time.strftime('labels-4x6-%Y%m%d-%H%M%S-', time.localtime(now)) + os.urandom(3).hex() + '.pdf'
    (OUT / name).with_suffix('.json').write_text(json.dumps({'kinds': kinds, 'groups': groups,
                                                            'awbs': [r['awb'] for r in allrec],
                                                            'orders': [r['order'] for r in allrec]}))
    (OUT / name).write_bytes(merged.tobytes(garbage=3, deflate=True))
    missing = sorted({it['sku'] for r in allrec for it in r['items'] if not image_for(it['sku'])})
    return {'pdf': 'out/' + name, 'stats': stats, 'missing_images': missing,
            'no_awb': stats['labels'] - sum(1 for r in allrec if r['awb']),
            'records': [{'awb': r['awb'], 'order': r['order'], 'channel': r['channel'], 'ship_date': r.get('ship_date', ''),
                         'invoices': sum(kinds[i] == 'invoice' for i in g),
                         'items': [f"{it['qty']}× {it['variant'] or it['sku']}" for it in r['items']]}
                        for r, g in zip(allrec, groups)]}


def label_groups(kinds):
    """Page indices per label, in label order (= record order): the label page and the
    invoice page(s) that follow it. Unrecognised pages belong to no label."""
    groups = []
    for i, k in enumerate(kinds):
        if k == 'label':
            groups.append([i])
        elif k == 'invoice' and groups:
            groups[-1].append(i)
    return groups


def out_file(name, pattern='labels-4x6-*.pdf'):
    """A generated PDF in OUT, looked up by name among the files actually there
    (the request never becomes part of a path), else 404."""
    found = {p.name: p for p in OUT.glob(pattern)}.get(Path(name).name)
    if found is None:
        raise HTTPException(404, 'PDF not found (older than 7 days?)')
    return found


@app.post('/api/print')
def api_print(pdf: str = Form(...), invoices: bool = Form(True), labels: str = Form(''),
              print_labels: bool = Form(True)):
    """Send a converted 4x6 PDF (out/labels-*.pdf) to the thermal printer on the Pi.
    invoices=false skips the invoices; print_labels=false skips the labels (and unrecognised
    pages), i.e. invoices only. labels="0,2" limits printing to those orders (0-based, as
    listed by /api/convert)."""
    import printer
    if not (invoices or print_labels):
        raise HTTPException(400, 'Nothing to print: choose labels, invoices or both')
    p = out_file(pdf)
    pages = None
    meta = load(p.with_suffix('.json'), {})
    kinds = meta.get('kinds')
    wanted = lambda i: invoices if kinds[i] == 'invoice' else print_labels
    if labels.strip():
        groups = meta.get('groups')
        if kinds is None or groups is None:  # no per-file grouping saved: don't guess
            raise HTTPException(409, 'This PDF was made before selective printing existed; convert it again')
        try:
            sel = {int(x) for x in labels.split(',') if x.strip()}
        except ValueError:
            raise HTTPException(400, 'labels must be numbers like 0,2')
        if not sel or not sel <= set(range(len(groups))):
            raise HTTPException(400, f'labels must be between 0 and {len(groups) - 1}')
        pages = {i for n in sel for i in groups[n] if wanted(i)}
    elif not (invoices and print_labels):
        if kinds is None:
            raise HTTPException(409, 'This PDF was made before label-only printing existed; convert it again')
        pages = {i for i in range(len(kinds)) if wanted(i)}
    if pages is not None and not pages:
        raise HTTPException(400, 'Nothing to print: no invoices for these orders'
                            if not print_labels else 'Nothing to print')
    bold_pages = {i for i, k in enumerate(kinds or []) if k == 'invoice'}
    data, pages = printer.to_tspl(p.read_bytes(), pages, bold_pages)
    try:
        job = printer.send(data, job_name=p.name)
    except Exception as e:
        raise HTTPException(502, f'Printer: {e}')
    awbs, ords = meta.get('awbs') or [], meta.get('orders') or []
    if labels.strip():
        awbs, ords = ([x[n] for n in sorted(sel) if n < len(x)] for x in (awbs, ords))
    what = 'both' if invoices and print_labels else 'labels' if print_labels else 'invoices'
    with lock, PRINTS.open('a') as f:
        f.write(json.dumps({'ts': int(time.time() * 1000), 'pdf': p.name, 'what': what,
                            'awbs': [a for a in awbs if a], 'orders': [o for o in ords if o]}) + '\n')
    return {'job': job, 'pages': pages}


@app.get('/api/printer')
def api_printer():
    """Printer state for the converter page, from the USB bridge. ready=None when the printer
    is not behind the bridge (ipp:// or file:// PRINTER_URI): nothing is known before printing."""
    import printer
    try:
        st = printer.status()
    except RuntimeError as e:
        return {'ready': False, 'printing': False, 'message': str(e)}
    return st or {'ready': None, 'printing': False, 'message': ''}


@app.get('/out/{name}')
def out_pdf(name: str):
    p = out_file(name, '*.pdf')
    return FileResponse(p, media_type='application/pdf', filename=p.name,
                        content_disposition_type='inline')


@app.get('/img/{name}')
def img(name: str):
    p = IMG / Path(name).name
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, headers={'Cache-Control': 'max-age=3600'})


@app.post('/api/image')
async def api_image(sku: str = Form(...), file: UploadFile = File(...)):
    """Set the product photo for a SKU (taken from the phone in the scanner)."""
    from PIL import Image, ImageOps
    import io
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(await file.read()))).convert('RGB')
    im.thumbnail((800, 800))
    im.save(IMG / (safe(sku) + '.jpg'), quality=85)
    return {'ok': True, 'image': 'img/' + safe(sku) + '.jpg'}


@app.post('/api/scan')
async def api_scan(body: dict):
    """Log one Pack Check scan (or a list, for the localStorage backfill)."""
    items = body.get('items') if isinstance(body.get('items'), list) else [body]
    keep = ('awb', 'order', 'code', 'channel', 'sku', 'status', 'ts')
    with lock:
        seen = {(r.get('awb') or r.get('code'), r.get('ts')) for r in read_scans()}
        new = []
        for it in items:
            r = {k: it.get(k) for k in keep if it.get(k) not in (None, '')}
            if not r.get('ts'):
                r['ts'] = int(time.time() * 1000)
            key = (r.get('awb') or r.get('code'), r['ts'])
            if key in seen:
                continue
            seen.add(key)
            new.append(r)
        if new:
            with SCANS.open('a') as f:
                f.writelines(json.dumps(r) + '\n' for r in new)
    return {'ok': True, 'added': len(new)}


def read_scans():
    out = []
    try:
        for line in SCANS.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    except FileNotFoundError:
        pass
    return out


@app.get('/api/scans')
def api_scans(since: int = 0):
    """Scans with ts (ms) >= since, oldest first."""
    return sorted((r for r in read_scans() if r.get('ts', 0) >= since), key=lambda r: r.get('ts', 0))


def read_jsonl(p):
    out = []
    try:
        for line in p.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    except FileNotFoundError:
        pass
    return out


@app.get('/api/status')
def api_status(q: str):
    """Everything known about the orders matching q (order id, part of one, or an AWB):
    3D print plates, label uploaded / printed, packed (scanned), marketplace status, dispatch."""
    q = re.sub(r'\s', '', q).upper()
    if len(q) < 4:
        raise HTTPException(400, 'Type at least 4 characters of the order ID or AWB')
    store, orders = load(STORE, {}), enrich_orders()
    hit = lambda oid: oid and (oid.upper() == q or (len(q) >= 5 and q in oid.upper()))
    ids = [o for o in orders if hit(o)]
    for awb, r in store.items():
        o = r.get('order') or ''
        if (awb == q or (len(q) >= 8 and awb.endswith(q)) or hit(o)) and (o or awb) not in ids:
            ids.append(o or awb)
    scans, prints = read_scans(), read_jsonl(PRINTS)
    res = []
    for oid in ids[:10]:
        e = orders.get(oid, {})
        since = shipment_start(e)
        labels = [r for a, r in store.items() if (r.get('order') == oid or a == oid) and r.get('added', 0) >= since]
        awbs = {r['awb'] for r in labels if r.get('awb')}
        sc = [x for x in scans if x.get('ts', 0) / 1000 >= since
              and (x.get('awb') in awbs or (x.get('order') and x.get('order') == oid))]
        packed = [x['ts'] for x in sc if x.get('status') in ('packed', 'dup')]
        pr = [x['ts'] for x in prints if awbs & set(x.get('awbs') or [])
              and x.get('what') != 'invoices' and x['ts'] / 1000 >= since]
        items = [{'sku': it['sku'], 'qty': it.get('qty'), 'variant': it.get('variant', ''), 'title': it.get('title', ''),
                  'image': image_for(it['sku'])} for r in labels[:1] for it in r.get('items', [])]
        if not items:
            items = [{**it, 'variant': '', 'image': image_for(it['sku'] or '')} for it in e.get('order_items', []) if it.get('sku')]
        ship_date = next((r.get('ship_date') for r in labels if r.get('ship_date')), '')
        res.append({'order': oid, 'channel': e.get('channel') or (labels[0].get('channel') if labels else ''),
                    'items': items, 'cod': e.get('cod', labels[0].get('cod') if labels else None),
                    'cancelled': bool(e.get('cancelled')), 'mkt': e.get('mkt', ''), 'created': e.get('created', ''),
                    'shipby': e.get('shipby', ''), 'pickup': ship_date, 'dispatch': ship_date or e.get('shipby', ''),
                    'dispatched': bool(e.get('dispatched')), 'delivered': bool(e.get('delivered')),
                    'print': e.get('print', []), 'ready_stock': bool(e.get('ready_stock')),
                    'label': {'awb': ', '.join(sorted(awbs)), 'uploaded': max((r.get('added', 0) for r in labels), default=0) * 1000 or None,
                              'printed': max(pr) if pr else None, 'print_log': bool(PRINTS.exists())},
                    'packed': max(packed) if packed else None,
                    'cancel_scanned': any(x.get('status') == 'cancelled' for x in sc)})
    return {'updated': (load(ENRICH, {}).get('updated') or 0) * 1000 or None, 'results': res}


@app.get('/api/unprinted')
def api_unprinted():
    """Open orders whose shipping label has not been printed yet, earliest dispatch first.
    label='upload': its PDF has not been uploaded here; 'print': uploaded, not sent to the printer
    ('pdf' + 'idx' are what /api/print needs, '' when the PDF is gone).
    A Flipkart order is left out until 'label_from' (unix time): Flipkart gives no label before that."""
    store, orders = load(STORE, {}), enrich_orders()
    prints = read_jsonl(PRINTS)
    log_start = min((x.get('ts', 0) for x in prints), default=0) / 1000
    printed = {a for x in prints if x.get('what') != 'invoices' for a in x.get('awbs') or []}
    printed_order = {}  # by order id too: a label whose AWB could not be read is only known by its invoice
    for x in prints:
        if x.get('what') != 'invoices':
            for o in x.get('orders') or []:
                printed_order[o] = max(x.get('ts', 0), printed_order.get(o, 0))
    packed_awb, packed_order = set(), {}
    for x in read_scans():
        if x.get('status') in ('packed', 'dup'):
            packed_awb.add(x.get('awb'))
            packed_order[x.get('order')] = max(x.get('ts', 0), packed_order.get(x.get('order'), 0))
    by_order = {}
    for awb, r in store.items():
        by_order.setdefault(r.get('order'), []).append({**r, 'awb': awb})
    old = time.strftime('%Y-%m-%d', time.gmtime(time.time() - 7 * 86400))
    res = []
    for oid, e in orders.items():
        mkt = e.get('mkt') or ''
        if (not mkt or mkt.startswith('Pending') or e.get('cancelled') or e.get('dispatched') or e.get('delivered')
                or (e.get('shipby') or '9999') < old):
            continue
        since = shipment_start(e)
        labels = [r for r in by_order.get(oid, []) if r.get('added', 0) >= since]
        awbs = {r['awb'] for r in labels}
        if awbs & printed or awbs & packed_awb or max(packed_order.get(oid, 0), printed_order.get(oid, 0)) / 1000 > since:
            continue
        r = max(labels, key=lambda r: r.get('added', 0), default=None)
        if not r and (e.get('label_from') or 0) > time.time():
            continue
        if r and not r.get('logged') and r.get('added', 0) < log_start:  # uploaded before prints were logged: unknown, so not listed
            continue
        pdf, idx = label_pdf(r['awb']) if r else ('', None)
        items = (r or {}).get('items') or e.get('order_items') or []
        ship_date = (r or {}).get('ship_date') or ''
        pr = e.get('print') or []
        todo = [x for x in pr if x.get('status') in ('planned', 'printing')]
        res.append({'order': oid, 'channel': e.get('channel', ''), 'cod': bool(e.get('cod')),
                    'dispatch': ship_date or e.get('shipby', ''), 'reopened': bool(e.get('reopened')),
                    'items': [{'sku': i.get('sku') or '', 'qty': i.get('qty'), 'title': i.get('variant') or i.get('title') or '',
                               'image': image_for(i.get('sku') or '')} for i in items],
                    'label': 'print' if r else 'upload', 'awb': r['awb'] if r else '', 'pdf': pdf, 'idx': idx,
                    'ready': not todo and bool(e.get('ready_stock') or any(x.get('status') == 'done' for x in pr)),
                    'printing': any(x['status'] == 'printing' for x in todo),
                    'plates_left': len(todo), 'last_plate': f"{todo[-1].get('day', '')}, {todo[-1].get('time', '')}" if todo else ''})
    res.sort(key=lambda o: (o['dispatch'] or '9999', o['order']))
    return JSONResponse({'updated': (load(ENRICH, {}).get('updated') or 0) * 1000 or None, 'orders': res},
                        headers={'Cache-Control': 'no-store'})


def label_pdf(awb):
    """(pdf name, label index) of the newest converted PDF that holds this AWB's label, for /api/print."""
    for side in sorted(OUT.glob('labels-4x6-*.json'), key=lambda p: p.stat().st_mtime, reverse=True):
        meta = load(side, {})
        awbs = meta.get('awbs') or []
        if awb in awbs and meta.get('groups') and side.with_suffix('.pdf').exists():
            return side.with_suffix('.pdf').name, awbs.index(awb)
    return '', None


app.mount('/', StaticFiles(directory=STATIC), name='static')
